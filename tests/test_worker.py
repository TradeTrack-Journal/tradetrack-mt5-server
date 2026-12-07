from contextlib import nullcontext
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.collector.gateway import collect, CollectionError, investor_evidence, journal_baseline
from app.collector.worker import run_child, SlotWorker
from app.collector.windows_inventory import read_only_caption_matches
from app.collector.normalization import normalize_account
from app.collector.contracts import DataError


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.request = {"slot": {"executablePath": str(Path('terminal64.exe').resolve()), "dataPath": str(Path('.').resolve())},
                        "processId": 12, "processIdentity": "12:34",
                        "credentials": {"login": "12345", "serverName": "Example-Demo", "investorPassword": "test-only"}}
        self.native = MagicMock()
        self.native.initialize.return_value = self.native.login.return_value = True
        self.native.account_info.return_value = SimpleNamespace(login=12345, server='Example-Demo', trade_allowed=False, balance=100084.45, equity=100090.12, currency='USD')
        self.native.terminal_info.return_value = SimpleNamespace(path=str(Path('.').resolve()), data_path=str(Path('.').resolve()), connected=True, tradeapi_disabled=True, build=6182)
        self.native.history_deals_get.return_value = ()
        self.native.history_deals_total.return_value = 0
        self.native.positions_get.return_value = ()
        self.windows = MagicMock()
        self.windows.process_identity.return_value = '12:34'
        self.windows.read_only_session.return_value = True
        for name in ('validate_data_path', 'journal_baseline', 'investor_evidence', 'time.sleep'):
            p = patch('app.collector.gateway.' + name, return_value=True)
            p.start()
            self.addCleanup(p.stop)

    def test_success_empty_keeps_completeness_unverified(self):
        result = collect(self.request, self.native, self.windows)
        self.assertFalse(result['historyCompletenessVerified'])
        self.assertTrue(result['rangeCountVerified'])
        self.assertTrue(result['olderHistoryEmpty'])
        self.assertEqual(result['deals'], [])
        self.assertEqual(result['account'], {'balance': '100084.45', 'equity': '100090.12', 'currency': 'USD'})
        self.native.shutdown.assert_called_once()
        self.native.order_send.assert_not_called()
        self.assertNotIn('investorPassword', self.request['credentials'])

    def test_older_scan_is_negotiated_and_preserves_wire_window_and_access_guards(self):
        self.request['credentials']['scanOlderHistory'] = True
        with patch('app.collector.gateway.scan_empty_history', return_value=[]) as scan:
            result = collect(self.request, self.native, self.windows)
        scan.assert_called_once()
        self.assertEqual(scan.call_args.args[1], result['windowStartMs'])
        self.assertEqual(result['emptyHistoryWindows'], [])
        self.assertLessEqual(result['windowEndMs'] - result['windowStartMs'], 31 * 86400000)
        self.native.order_send.assert_not_called()

    def test_equal_count_different_tickets_must_settle(self):
        from app.collector.contracts import RawDeal
        from dataclasses import replace
        d = RawDeal(ticket='1', order='1', position_id='1', time_msc=1700000000000,
                    type=0, entry=0, magic='0', reason=0, symbol='EURUSD',
                    volume='1', price='1', profit='0', commission='0', swap='0', fee='0')
        other = replace(d, ticket='2')
        self.native.history_deals_get.return_value = (object(),)
        self.native.history_deals_total.return_value = 1
        with patch('app.collector.gateway.normalize_deals', side_effect=[[d], [other], [other]]):
            result = collect(self.request, self.native, self.windows)
        self.assertEqual(result['deals'][0]['ticket'], '2')
        self.assertTrue(result['rangeStableVerified'])
        self.assertEqual(self.native.history_deals_get.call_count, 3)

    def test_equal_count_changing_profit_is_rejected_with_bounded_reads(self):
        from app.collector.contracts import RawDeal
        from dataclasses import replace
        d = RawDeal(ticket='1', order='1', position_id='1', time_msc=1700000000000,
                    type=0, entry=0, magic='0', reason=0, symbol='EURUSD',
                    volume='1', price='1', profit='0', commission='0', swap='0', fee='0')
        self.native.history_deals_get.return_value = (object(),)
        self.native.history_deals_total.return_value = 1
        with patch('app.collector.gateway.normalize_deals', side_effect=[[replace(d, profit=str(n))] for n in range(4)]):
            with self.assertRaisesRegex(CollectionError, 'HISTORY_UNAVAILABLE'):
                collect(self.request, self.native, self.windows)
        self.assertEqual(self.native.history_deals_get.call_count, 4)
        self.native.shutdown.assert_called_once()
        self.native.order_send.assert_not_called()

    def test_count_change_does_not_advance_history(self):
        self.native.history_deals_total.side_effect = [0, 1]
        with self.assertRaisesRegex(CollectionError, 'HISTORY_UNAVAILABLE'):
            collect(self.request, self.native, self.windows)

    def test_verified_6190_is_not_reported_as_6182(self):
        self.native.terminal_info.return_value.build = 6190
        result = collect(self.request, self.native, self.windows)
        self.assertEqual(result['terminalBuild'], 6190)
        self.assertEqual(self.windows.read_only_session.call_args.args[-1], 6190)

    def test_build_change_during_collection_discards_result(self):
        initial = self.native.terminal_info.return_value
        changed = SimpleNamespace(**{**vars(initial), 'build': 6190})
        self.native.terminal_info.side_effect = [initial, changed]
        with self.assertRaisesRegex(CollectionError, 'IDENTITY_DRIFT'):
            collect(self.request, self.native, self.windows)

    def test_backfill_window_keeps_requested_upper_cursor(self):
        self.request['credentials']['historyBeforeMs'] = 1700000000000
        result = collect(self.request, self.native, self.windows)
        self.assertEqual(result['windowEndMs'], 1700000000000)
        self.assertEqual(result['backfillBeforeMs'], 1700000000000)
        self.assertLess(result['windowStartMs'], result['windowEndMs'])

    def test_dense_backfill_is_bounded(self):
        self.request['credentials']['historyBeforeMs'] = 1700000000000
        self.native.history_deals_total.return_value = 5001
        with self.assertRaisesRegex(CollectionError, 'BATCH_TOO_LARGE'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_dense_recent_window_preserves_floor_for_durable_paging(self):
        self.request['credentials']['adaptiveRecentHistory'] = True
        self.native.history_deals_total.side_effect = lambda start, end: (
            5001 if start.year > 1970 and (end - start).total_seconds() > 10 * 86400 else 0
        )
        result = collect(self.request, self.native, self.windows)
        self.assertLess(result['recentWindowFloorMs'], result['windowStartMs'])
        self.assertEqual(result['windowEndMs'] - result['recentWindowFloorMs'], 31 * 86400000)
        self.assertLessEqual(result['windowEndMs'] - result['windowStartMs'], 10 * 86400000)
        self.assertNotIn('backfillBeforeMs', result)

    def test_recent_page_resumes_exact_upper_boundary(self):
        self.request['credentials'].update(adaptiveRecentHistory=True,
            recentBeforeMs=1700000000000, recentWindowFloorMs=1699990000000)
        result = collect(self.request, self.native, self.windows)
        self.assertEqual(result['recentBeforeMs'], result['windowEndMs'])
        self.assertEqual(result['windowEndMs'], 1700000000000)
        self.assertEqual(result['windowStartMs'], result['recentWindowFloorMs'])

    def test_recent_pagination_requires_negotiated_capability(self):
        self.request['credentials'].update(recentBeforeMs=1700000000000,
            recentWindowFloorMs=1699990000000)
        with self.assertRaisesRegex(CollectionError, 'INVALID_NATIVE_DATA'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_read_permission_is_required_even_with_investor_journal(self):
        self.native.account_info.return_value.trade_allowed = True
        with self.assertRaisesRegex(CollectionError, 'TRADING_ENABLED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_consented_trading_password_reads_without_trading(self):
        self.native.account_info.return_value.trade_allowed = True
        self.windows.read_only_session.return_value = False
        self.request['credentials']['allowTradingPassword'] = True
        result = collect(self.request, self.native, self.windows)
        self.assertFalse(result['investorVerified'])
        self.assertEqual(result['investorVerificationMethod'], 'trading_password_consent')
        self.native.order_send.assert_not_called()
        self.native.order_check.assert_not_called()

    def test_consent_allows_unverified_caption_without_claiming_investor_mode(self):
        self.windows.read_only_session.return_value = False
        self.request['credentials']['allowTradingPassword'] = True
        result = collect(self.request, self.native, self.windows)
        self.assertFalse(result['investorVerified'])
        self.assertEqual(result['investorVerificationMethod'], 'trading_password_consent')
        self.assertTrue(result['pythonTradingDisabled'])

    def test_consent_requires_boolean_true(self):
        self.native.account_info.return_value.trade_allowed = True
        self.request['credentials']['allowTradingPassword'] = 'true'
        with self.assertRaisesRegex(CollectionError, 'TRADING_ENABLED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_consent_does_not_allow_python_trading(self):
        self.native.account_info.return_value.trade_allowed = True
        self.native.terminal_info.return_value.tradeapi_disabled = False
        self.request['credentials']['allowTradingPassword'] = True
        with self.assertRaisesRegex(CollectionError, 'PYTHON_TRADING_ENABLED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_consent_does_not_allow_server_mismatch(self):
        self.native.account_info.return_value.trade_allowed = True
        self.native.account_info.return_value.server = 'Wrong'
        self.request['credentials']['allowTradingPassword'] = True
        with self.assertRaisesRegex(CollectionError, 'IDENTITY_DRIFT'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_python_trading_must_be_disabled(self):
        self.native.terminal_info.return_value.tradeapi_disabled = False
        with self.assertRaisesRegex(CollectionError, 'PYTHON_TRADING_ENABLED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_login_false_never_reads_cached_data(self):
        self.native.login.return_value = False
        with patch('app.collector.gateway.time.monotonic', side_effect=[0, 61]), self.assertRaisesRegex(CollectionError, 'CONNECTION_FAILED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_native_auth_code_without_journal_evidence_remains_bounded_and_reads_no_data(self):
        self.native.login.return_value = False
        self.native.last_error.return_value = (-6, 'synthetic secret broker text')
        with patch('app.collector.gateway.time.monotonic', side_effect=[0, 61]), self.assertRaisesRegex(CollectionError, '^CONNECTION_FAILED$'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()
        self.assertNotIn('investorPassword', self.request['credentials'])

    def test_transport_login_failure_still_blocks_all_data_reads(self):
        self.native.login.return_value = False
        with patch('app.collector.gateway.login_failure', return_value='NETWORK_UNAVAILABLE'):
            with self.assertRaisesRegex(CollectionError, '^NETWORK_UNAVAILABLE$'):
                collect(self.request, self.native, self.windows)
        self.native.account_info.assert_not_called()
        self.native.history_deals_get.assert_not_called()
        self.native.positions_get.assert_not_called()
        self.native.shutdown.assert_called_once()

    def test_ipc_timeout_requires_terminal_recovery(self):
        self.native.initialize.return_value = False
        self.native.last_error.return_value = (-10005, 'synthetic secret broker text')
        with self.assertRaisesRegex(CollectionError, '^TERMINAL_IPC_UNAVAILABLE$') as failure:
            collect(self.request, self.native, self.windows)
        self.assertEqual(failure.exception.diagnostics, {'nativeOperation': 'initialize', 'nativeErrorCode': -10005})
        self.assertNotIn('synthetic secret', str(failure.exception.diagnostics))
        self.native.login.assert_not_called()
        self.native.history_deals_get.assert_not_called()

    def test_disconnected_verified_identity_is_network_failure(self):
        self.native.terminal_info.return_value.connected = False
        with patch('app.collector.gateway.time.monotonic', side_effect=[0, 0, 6]), \
                self.assertRaisesRegex(CollectionError, '^NETWORK_UNAVAILABLE$'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_initial_flap_recovers_without_repeating_login(self):
        connected = self.native.terminal_info.return_value
        offline = SimpleNamespace(**{**vars(connected), 'connected': False})
        self.native.terminal_info.side_effect = [offline, offline] + [connected] * 10
        result = collect(self.request, self.native, self.windows)
        self.assertTrue(result['investorVerified'])
        self.native.login.assert_called_once()
        self.native.initialize.assert_called_once()
        self.assertNotIn('investorPassword', self.request['credentials'])

    def test_flap_after_final_history_discards_snapshot_and_rereads(self):
        connected = self.native.terminal_info.return_value
        offline = SimpleNamespace(**{**vars(connected), 'connected': False})
        # Initial gate, warmup, clock, final history gate (disconnect), recovery.
        self.native.terminal_info.side_effect = [connected] * 3 + [offline] + [connected] * 10
        self.native.history_deals_get.side_effect = [(), (), (), ()]
        with patch('app.collector.gateway.record_clock') as clock:
            result = collect(self.request, self.native, self.windows)
        self.assertTrue(result['rangeCountVerified'])
        self.assertEqual(self.native.history_deals_get.call_count, 4)
        self.assertEqual(self.native.history_deals_total.call_count, 8)
        self.native.positions_get.assert_called_once()
        clock.assert_called_once()  # Failed sample does not contaminate clock evidence.
        self.native.login.assert_called_once()

    def test_failed_history_during_disconnect_is_reread(self):
        connected = self.native.terminal_info.return_value
        offline = SimpleNamespace(**{**vars(connected), 'connected': False})
        self.native.terminal_info.side_effect = [connected, offline] + [connected] * 10
        self.native.history_deals_get.side_effect = [None, (), ()]
        self.assertEqual(collect(self.request, self.native, self.windows)['deals'], [])
        self.assertEqual(self.native.history_deals_get.call_count, 3)

    def test_reconnect_cannot_accept_changed_identity_or_permissions(self):
        connected = self.native.terminal_info.return_value
        offline = SimpleNamespace(**{**vars(connected), 'connected': False})
        for change, code in [({'login': 999}, 'IDENTITY_DRIFT'),
                             ({'server': 'Other'}, 'IDENTITY_DRIFT'),
                             ({'trade_allowed': True}, 'TRADING_ENABLED')]:
            with self.subTest(change=change):
                self.request['credentials']['investorPassword'] = 'test-only'
                original = self.native.account_info.return_value
                self.native.account_info.side_effect = [original, SimpleNamespace(**{**vars(original), **change})]
                self.native.terminal_info.side_effect = [offline, connected]
                with self.assertRaisesRegex(CollectionError, code):
                    collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_repeated_flapping_has_an_attempt_limit(self):
        connected = self.native.terminal_info.return_value
        offline = SimpleNamespace(**{**vars(connected), 'connected': False})
        self.native.terminal_info.side_effect = [offline, connected, offline, connected, offline]
        with self.assertRaisesRegex(CollectionError, '^NETWORK_UNAVAILABLE$'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()
        self.native.login.assert_called_once()

    def test_pid_reuse_prevents_initialize(self):
        self.windows.process_identity.return_value = '12:99'
        with self.assertRaisesRegex(CollectionError, 'TERMINAL_CHANGED'):
            collect(self.request, self.native, self.windows)
        self.native.initialize.assert_not_called()

    def test_different_server_and_paths_are_rejected(self):
        self.native.account_info.return_value.server = 'Other-Demo'
        with self.assertRaisesRegex(CollectionError, 'IDENTITY_DRIFT'):
            collect(self.request, self.native, self.windows)

    def test_none_history_and_positions_are_errors(self):
        self.native.history_deals_get.return_value = None
        with self.assertRaisesRegex(CollectionError, 'HISTORY_UNAVAILABLE'):
            collect(self.request, self.native, self.windows)
        self.request['credentials']['investorPassword'] = 'test-only'
        self.native.history_deals_get.return_value = ()
        self.native.positions_get.return_value = None
        with self.assertRaisesRegex(CollectionError, 'POSITIONS_UNAVAILABLE'):
            collect(self.request, self.native, self.windows)

    def test_unknown_investor_mode_fails_closed(self):
        self.windows.read_only_session.return_value = False
        with patch('app.collector.gateway.time.monotonic', side_effect=[0, 66]):
            with self.assertRaisesRegex(CollectionError, 'INVESTOR_UNVERIFIED'):
                collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()

    def test_initial_caption_can_settle_before_any_history_read(self):
        attempts = []
        def evidence(*args):
            attempts.append(True)
            if len(attempts) == 1:
                self.native.history_deals_get.assert_not_called()
                return False
            return True
        self.windows.read_only_session.side_effect = evidence
        self.assertTrue(collect(self.request, self.native, self.windows)['investorVerified'])

    def test_slow_caption_keeps_history_gated_past_two_seconds(self):
        attempts = []
        def evidence(*args):
            attempts.append(True)
            if len(attempts) < 3:
                self.native.history_deals_get.assert_not_called()
                return False
            return True
        self.windows.read_only_session.side_effect = evidence
        with patch('app.collector.gateway.time.monotonic', side_effect=[0, 3, 7]), patch('app.collector.gateway.time.sleep'):
            self.assertTrue(collect(self.request, self.native, self.windows)['investorVerified'])

    def test_caption_wait_does_not_tolerate_trading_permission_change(self):
        self.windows.read_only_session.return_value = False
        initial = self.native.account_info.return_value
        changed = SimpleNamespace(**{**vars(initial), 'trade_allowed': True})
        self.native.account_info.side_effect = [initial, changed]
        with self.assertRaisesRegex(CollectionError, 'TRADING_ENABLED'):
            collect(self.request, self.native, self.windows)
        self.native.history_deals_get.assert_not_called()


class WorkerTests(unittest.TestCase):
    def test_quarantined_failure_keeps_cause_and_native_code_after_fail_ack(self):
        from datetime import datetime, timedelta, timezone
        from app.collector.node_agent import AgentError
        from app.collector.diagnostics import error_fields
        for code in ('TERMINAL_IPC_UNAVAILABLE', 'CHILD_TIMEOUT', 'CHILD_FAILED', 'IDENTITY_DRIFT', 'TERMINAL_CHANGED'):
            with self.subTest(code=code):
                worker = object.__new__(SlotWorker)
                worker.slot = {'id': 'demo-01', 'executablePath': 'terminal64.exe', 'dataPath': '.'}
                worker.inspected_at = time.monotonic()
                worker.restart_identity = None
                worker.catalog_hash = 'catalog'
                worker.inventory = MagicMock()
                worker.inventory.sessions = {'demo-01': {'processIdentity': '12:34', 'generation': 'generation'}}
                worker.windows = MagicMock()
                worker.windows.inventory_lock.return_value = nullcontext()
                worker.windows.find_process.return_value = (12, '12:34')
                worker.client = MagicMock()
                job = {'id': 'job', 'generation': 'generation', 'leaseToken': 'lease', 'fence': '1',
                       'leaseUntil': (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat()}
                worker.client.call.side_effect = [{'job': job}, {'investorPassword': 'SECRET'}, {}]
                failure = {'errorCode': code, 'nativeOperation': 'initialize', 'nativeErrorCode': -10005,
                           'nativeMessage': 'SECRET'}
                with patch('app.collector.worker.catalogue_fingerprint', return_value='catalog'), \
                        patch('app.collector.worker.run_child', return_value=failure), \
                        self.assertRaises(AgentError) as caught:
                    worker.once(allow_ui=False)
                self.assertEqual(str(caught.exception), code)
                self.assertEqual(worker.restart_identity, '12:34')
                self.assertEqual(error_fields(caught.exception), {'operation': 'initialize', 'nativeErrorCode': -10005})
                self.assertNotIn('SECRET', str(vars(caught.exception)))
                self.assertTrue(worker.client.call.call_args.args[0].endswith('/fail'))
                self.assertEqual(worker.client.call.call_args.args[1]['errorCode'], code)
                self.assertFalse(any(c.args[0].endswith('/complete') for c in worker.client.call.call_args_list))

    def test_catalog_rewrite_requires_inventory_before_any_claim(self):
        worker = object.__new__(SlotWorker)
        worker.slot = {'id': 'catalog-test', 'executablePath': 'terminal64.exe', 'dataPath': '.'}
        worker.inspected_at = time.monotonic()
        worker.catalog_hash = 'old-catalog'
        worker.inventory = MagicMock()
        worker.inventory.sessions = {'catalog-test': {'processIdentity': '12:34'}}
        worker.windows = MagicMock()
        worker.windows.inventory_lock.return_value = nullcontext()
        worker.windows.find_process.return_value = (12, '12:34')
        worker.client = MagicMock()
        with patch('app.collector.worker.catalogue_fingerprint', return_value='new-catalog'):
            result = worker.once(allow_ui=False)
        self.assertEqual(result['state'], 'maintenance_required')
        self.assertEqual(result['reason'], 'CATALOGUE_CHANGED')
        self.assertEqual(worker.inspected_at, 0)
        worker.client.call.assert_not_called()

    def test_process_change_still_blocks_claim_as_failure(self):
        worker = object.__new__(SlotWorker)
        worker.slot = {'id': 'process-test', 'executablePath': 'terminal64.exe', 'dataPath': '.'}
        worker.inspected_at = time.monotonic()
        worker.inventory = MagicMock()
        worker.inventory.sessions = {'process-test': {'processIdentity': '12:34'}}
        worker.windows = MagicMock()
        worker.windows.inventory_lock.return_value = nullcontext()
        worker.windows.find_process.return_value = (13, '13:56')
        worker.client = MagicMock()
        with self.assertRaisesRegex(Exception, 'TERMINAL_CHANGED'):
            worker.once(allow_ui=False)
        worker.client.call.assert_not_called()

    def test_collection_thread_requests_main_thread_maintenance_without_ui(self):
        worker = object.__new__(SlotWorker)
        worker.restart_identity = None
        worker.slot = {'id': 'demo-test'}
        worker.inspected_at = 0
        worker.prepare_inventory = MagicMock(side_effect=AssertionError('UI must stay on main thread'))
        self.assertEqual(worker.once(allow_ui=False), {'slotId': 'demo-test', 'state': 'maintenance_required'})
        worker.prepare_inventory.assert_not_called()

    def test_account_balance_zero_and_negative_are_preserved(self):
        value = normalize_account({'balance': 0, 'equity': -2.75, 'currency': 'USD'})
        self.assertEqual((value.balance, value.equity), ('0', '-2.75'))

    def test_invalid_account_snapshot_never_becomes_zero_balance(self):
        for field, invalid in [('balance', None), ('balance', float('nan')), ('equity', float('inf')), ('currency', ''), ('currency', 'USD\n')]:
            row = {'balance': 100, 'equity': 100, 'currency': 'USD', field: invalid}
            with self.assertRaises(DataError):
                normalize_account(row)
    def test_caption_requires_account_server_mode_build_and_supported_language(self):
        good = '12345 - Example-Demo: Demo Account - Read Only - Hedge - Example Ltd.'
        self.assertTrue(read_only_caption_matches(good, '12345', 'Example-Demo', 6182))
        self.assertTrue(read_only_caption_matches(good, '12345', 'Example-Demo', 6190))
        self.assertTrue(read_only_caption_matches(good, '12345', 'Example-Demo', 6193))
        self.assertTrue(read_only_caption_matches(good.replace('Hedge', 'Netting'), '12345', 'Example-Demo', 6182))
        for title, login, server, build in [
            (good, '99999', 'Example-Demo', 6182), (good, '12345', 'Other', 6182),
            (good, '12345', 'Example-Demo', 6183),
            (good, '12345', 'Example-Demo', 6191),
            (good.replace('Read Only - ', ''), '12345', 'Example-Demo', 6193),
            (good, '99999', 'Example-Demo', 6193),
            (good, '12345', 'Other', 6193),
            (good.replace('Hedge', 'Netting'), '12345', 'Example-Demo', 6193),
            (good.replace('Hedge', 'Netting'), '12345', 'Example-Demo', 6190),
            (good, '12345', 'Example-Demo', '6190'),
            (good.replace('Read Only - ', ''), '12345', 'Example-Demo', 6190),
            (good.replace('Demo Account', 'Real Account'), '12345', 'Example-Demo', 6190),
            (good.replace('Read Only', 'Тільки читання'), '12345', 'Example-Demo', 6190),
            (good, '99999', 'Example-Demo', 6190),
            (good, '12345', 'Other', 6190),
            (good.replace('Read Only - ', ''), '12345', 'Example-Demo', 6182),
            ('12345 - Example-Demo: Demo Account - Hedge - Read Only - Example Ltd.', '12345', 'Example-Demo', 6182),
            (good.replace('Read Only', 'Тільки читання'), '12345', 'Example-Demo', 6182),
        ]:
            self.assertFalse(read_only_caption_matches(title, login, server, build))

    def test_only_fresh_journal_proves_investor(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / 'logs'
            log.mkdir()
            path = log / '20260910.log'
            line = "EN\t0\t17:00:00.000\tNetwork\t'12345': trading has been disabled - investor mode\r\n"
            path.write_text(line, encoding='utf-16')
            baseline = journal_baseline(root)
            self.assertFalse(investor_evidence(root, baseline, '12345'))
            with path.open('ab') as stream:
                stream.write(line.encode('utf-16-le'))
            self.assertTrue(investor_evidence(root, baseline, '12345'))
            self.assertFalse(investor_evidence(root, baseline, '99999'))

    def test_closed_terminal_is_reported_without_claim(self):
        worker = object.__new__(SlotWorker)
        worker.restart_identity = None
        worker.offline_restart_after = time.monotonic() + 60
        worker.slot = {'id': 'closed'}
        worker.inventory = MagicMock()
        worker.inventory.remote_slots = {'closed': {'quarantineIdentity': None}}
        worker.inventory.report_slot.return_value = {'status': 'OFFLINE', 'errorCode': None}
        worker.inspected_at = 0
        worker.client = MagicMock()
        self.assertEqual(worker.once()['state'], 'offline')
        worker.client.call.assert_not_called()

    def test_real_hung_child_is_killed_without_secret_output(self):
        actual = subprocess.Popen
        launched = []
        def launch(*args, **kwargs):
            process = actual([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            launched.append(process)
            return process
        payload = {'credentials': {'investorPassword': 'never-print-this'}}
        with patch('app.collector.worker.subprocess.Popen', side_effect=launch):
            result = run_child(payload, MagicMock(), timeout=0.2)
        self.assertEqual(result, {'errorCode': 'CHILD_TIMEOUT'})
        self.assertIsNotNone(launched[0].poll())
        self.assertNotIn('investorPassword', payload['credentials'])

    def test_blocked_http_heartbeat_cannot_block_child_watchdog(self):
        actual = subprocess.Popen
        launched = []
        def launch(*args, **kwargs):
            process = actual([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            launched.append(process)
            return process
        started = time.monotonic()
        with patch('app.collector.worker.subprocess.Popen', side_effect=launch):
            result = run_child({'credentials': {'investorPassword': 'test-only'}}, lambda: time.sleep(1), timeout=0.25, heartbeat_interval=0.01)
        self.assertEqual(result['errorCode'], 'CHILD_TIMEOUT')
        self.assertIsNotNone(launched[0].poll())
        self.assertLess(time.monotonic() - started, 0.9)


if __name__ == '__main__':
    unittest.main()
