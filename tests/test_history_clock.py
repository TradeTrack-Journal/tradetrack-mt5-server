from datetime import datetime, timedelta
from decimal import Decimal
import unittest
from unittest.mock import MagicMock, patch

from app.collector.contracts import UTC, DataError, HistoryWindow
from app.collector.history import plan_recent_history, scan_empty_history
from app.collector.normalization import normalize_deals
from test_collector_data import deal


class HistoryClockTests(unittest.TestCase):
    def test_broker_wall_clock_ahead_does_not_hide_already_closed_deals(self):
        # Anonymized regression: native time labels 17:33 vs observation 15:06 UTC.
        observed = datetime(2026, 9, 10, 15, 6, 31, tzinfo=UTC)
        closed_ms = HistoryWindow(
            datetime(2026, 9, 10, 17, 33, 3, tzinfo=UTC),
            datetime(2026, 9, 10, 17, 34, 0, tzinfo=UTC),
        ).start_ms
        records = [deal(ticket=101, entry=1, time_msc=closed_ms, profit=42.87),
                   deal(ticket=102, entry=1, time_msc=closed_ms + 19000, profit=41.58)]
        old_window = HistoryWindow(observed - timedelta(days=30), observed)
        self.assertEqual(normalize_deals(records, old_window), ())
        plan = plan_recent_history(observed)
        result = normalize_deals(records, plan.native_window)
        self.assertEqual(len(result), 2)
        self.assertEqual(sum(Decimal(d.profit) for d in result), Decimal("84.45"))
        self.assertEqual(result[0].time_msc, closed_ms)
        self.assertEqual(plan.timestamp_basis, "broker_reported_unresolved")
        self.assertFalse(plan.utc_cursor_advance_allowed)

    def test_margin_includes_negative_server_offset_at_recent_lower_boundary(self):
        observed = datetime(2026, 9, 10, 15, tzinfo=UTC)
        plan = plan_recent_history(observed)
        near_start = observed - timedelta(days=29, hours=12)
        native_ms = HistoryWindow(near_start, near_start + timedelta(seconds=1)).start_ms
        self.assertEqual(len(normalize_deals([deal(time_msc=native_ms)], plan.native_window)), 1)
        self.assertEqual(plan.native_window.end - plan.native_window.start, timedelta(days=31))

    def test_observation_timezone_does_not_change_native_query(self):
        local = datetime.fromisoformat("2026-09-10T17:06:31.123+02:00")
        utc = datetime.fromisoformat("2026-09-10T15:06:31.123+00:00")
        self.assertEqual(plan_recent_history(local), plan_recent_history(utc))

    def test_invalid_observation_is_rejected(self):
        for value in (None, datetime(2026, 1, 1), datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)):
            with self.subTest(value=value), self.assertRaises(DataError):
                plan_recent_history(value)


class EmptyHistoryScanTests(unittest.TestCase):
    def setUp(self):
        self.native = MagicMock()
        self.native.history_deals_total.return_value = 0
        self.native.history_deals_get.return_value = ()
        self.identity = MagicMock()
        self.before = int(datetime(2026, 9, 29, tzinfo=UTC).timestamp() * 1000)
        sleeper = patch('app.collector.history.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_long_empty_gap_is_bounded_and_each_window_is_selected_twice(self):
        windows = scan_empty_history(self.native, self.before, self.identity)
        self.assertEqual(len(windows), 64)
        self.assertGreater(windows[-1]['startMs'], 0)
        self.assertEqual(self.native.history_deals_get.call_count, 128)
        calls = self.native.history_deals_get.call_args_list
        self.assertEqual(calls[:64], calls[64:])
        for i, window in enumerate(windows):
            self.assertEqual(window['endMs'], self.before if i == 0 else windows[i - 1]['startMs'])
            self.assertLessEqual(window['endMs'] - window['startMs'], 31 * 86400000)
        self.sleep.assert_called_once_with(1)

    def test_false_zero_count_cannot_skip_a_month_containing_old_positions(self):
        # Incident: broad history count was zero although the statement has September trades.
        self.native.history_deals_get.return_value = (object(),)
        self.assertEqual(scan_empty_history(self.native, self.before, self.identity), [])
        self.native.history_deals_get.assert_called_once()

    def test_negotiated_larger_batch_covers_decades_without_repeated_logins(self):
        windows = scan_empty_history(self.native, self.before, self.identity, max_windows=1024)
        self.assertEqual(windows[-1]['startMs'], 0)
        self.assertGreater(len(windows), 600)
        self.assertLessEqual(len(windows), 1024)
        for invalid in (0, 1025, True, '1024'):
            with self.subTest(invalid=invalid), self.assertRaises(DataError):
                scan_empty_history(self.native, self.before, self.identity, max_windows=invalid)

    def test_delayed_history_in_second_pass_stops_at_the_last_verified_boundary(self):
        self.native.history_deals_get.side_effect = [()] * 64 + [(), (object(),)]
        windows = scan_empty_history(self.native, self.before, self.identity)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]['endMs'], self.before)

    def test_reaches_epoch_without_count_shortcut_and_resumes_contiguously(self):
        before = self.before
        total = 0
        while before:
            windows = scan_empty_history(self.native, before, self.identity)
            self.assertEqual(windows[0]['endMs'], before)
            before = windows[-1]['startMs']
            total += len(windows)
        self.assertGreater(total, 600)

    def test_native_error_and_identity_changes_never_certify_coverage(self):
        self.native.history_deals_get.return_value = None
        with self.assertRaisesRegex(DataError, 'HISTORY_UNAVAILABLE'):
            scan_empty_history(self.native, self.before, self.identity)
        self.identity.side_effect = RuntimeError('identity drift')
        with self.assertRaisesRegex(RuntimeError, 'identity drift'):
            scan_empty_history(self.native, self.before, self.identity)

    def test_dense_month_stops_before_loading_its_deals(self):
        self.native.history_deals_total.return_value = 500000
        self.assertEqual(scan_empty_history(self.native, self.before, self.identity), [])
        self.native.history_deals_get.assert_not_called()

    def test_deadline_leaves_unverified_windows_for_the_next_job(self):
        with patch('app.collector.history.time.monotonic', side_effect=[0, 0, 5, 9]):
            self.assertEqual(scan_empty_history(self.native, self.before, self.identity), [])


if __name__ == "__main__":
    unittest.main()
