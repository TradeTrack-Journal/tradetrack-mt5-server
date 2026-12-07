"""Fail-closed read adapter. Imported inside a disposable child, never the agent."""

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import re
import time

from .contracts import DataError, EPOCH, HistoryWindow
from .history import plan_recent_history, plan_history_before, scan_empty_history
from .normalization import normalize_account, normalize_deals, normalize_positions
from .clock_observation import sample as clock_sample, record as record_clock
from .windows_inventory import InventoryError, WindowsTerminal, validate_data_path
from .terminal_build import VERIFIED_BUILDS


class CollectionError(Exception):
    def __init__(self, code, *, operation=None, native_code=None):
        super().__init__(code)
        self.diagnostics = {}
        if operation in ('initialize', 'login'):
            self.diagnostics['nativeOperation'] = operation
        if type(native_code) is int and -100000 <= native_code <= 100000:
            self.diagnostics['nativeErrorCode'] = native_code


def connection_error(native, diagnostics=None):
    """Only numeric documented codes leave the native boundary; never error text."""
    try:
        error = native.last_error()
        code = error[0] if isinstance(error, tuple) and error and type(error[0]) is int else None
    except Exception:
        code = None
    if diagnostics is not None and type(code) is int and -100000 <= code <= 100000:
        diagnostics['nativeErrorCode'] = code
    if code == -6:
        return 'AUTH_FAILED'
    if code in (-10000, -10001, -10002, -10003, -10005):
        return 'TERMINAL_IPC_UNAVAILABLE'
    # Unknown login failures may be credentials/broker restrictions. Retry only boundedly.
    return 'CONNECTION_FAILED'


def journal_baseline(data_path):
    paths = list((Path(data_path) / "logs").glob("*.log"))
    if len(paths) > 512:
        raise CollectionError("JOURNAL_UNAVAILABLE")
    return {p.name: (p.stat().st_ino, p.stat().st_size) for p in paths}


def fresh_journal_records(data_path, baseline):
    """Bounded appended journal evidence; never returned across the native boundary."""
    for path in sorted((Path(data_path) / "logs").glob("*.log")):
        stat = path.stat()
        inode, offset = baseline.get(path.name, (stat.st_ino, 0))
        if inode != stat.st_ino or stat.st_size < offset or stat.st_size - offset > 1024 * 1024:
            raise CollectionError("JOURNAL_UNAVAILABLE")
        if stat.st_size == offset:
            continue
        with path.open("rb") as stream:
            stream.seek(offset)
            fresh = stream.read(1024 * 1024 + 1)
        if len(fresh) > 1024 * 1024:
            raise CollectionError("JOURNAL_UNAVAILABLE")
        # MT5 may still be appending a UTF-16 character or a log record.
        # Never classify a partial '(Service is not avail...' as a rejection.
        if len(fresh) % 2:
            continue
        for line in fresh.decode("utf-16-le").split('\n')[:-1]:
            yield path.stem, line.rstrip('\r')


def fresh_journal_lines(data_path, baseline):
    for _, line in fresh_journal_records(data_path, baseline):
        yield line


def investor_session_evidence(data_path, baseline, login, server, started_at):
    """Positive, current-login evidence; never infer investor access from trade_allowed.

    Buffered old records, different accounts/servers and superseded sessions cannot
    authorize reads. Native identity/access/process guards still run for every read.
    Timestamps are compared only within the VPS's local clock, never broker time.
    """
    if not isinstance(baseline, dict):
        return False
    authorized = verified = False
    prefix = f"'{login}': "
    try:
        for day, line in fresh_journal_records(data_path, baseline):
            fields = line.split('\t')
            if len(fields) != 5 or fields[3] != 'Network':
                continue
            try:
                stamp = datetime.strptime(day + ' ' + fields[2], '%Y%m%d %H:%M:%S.%f')
            except ValueError:
                continue
            if stamp < started_at:
                continue
            message = fields[4].strip()
            if re.match(r"'\d+': authorized on ", message):
                authorized = message.startswith(prefix + f'authorized on {server} through ')
                verified = False
            elif re.match(r"'\d+': (?:disconnected from |authorization on |trading has been enabled)", message):
                authorized = verified = False
            elif authorized and message == prefix + 'trading has been disabled - investor mode':
                verified = True
    except (OSError, UnicodeError, CollectionError):
        return False
    return authorized and verified


def investor_evidence(data_path, baseline, login):
    """Only fresh appended English journal messages; old/cached evidence is rejected."""
    expected = f"'{login}': trading has been disabled - investor mode"
    return any(line.split("\t")[-1].strip() == expected for line in fresh_journal_lines(data_path, baseline))


def login_failure(native, data_path, baseline, login, server, *, settle_seconds=60, diagnostics=None, detach=False):
    # Capture immediately: later native calls could overwrite the failure code.
    code = connection_error(native, diagnostics)
    if detach:
        # Release the failed IPC session before waiting for its journal to settle.
        # Preserve last_error above: shutdown may replace it. No login is retried here.
        native.shutdown()
    if code not in ('AUTH_FAILED', 'CONNECTION_FAILED'):
        return code
    # Both -6 and generic failures are ambiguous. Broker transport evidence must
    # not be ignored just because the native library returned another code.
    # IPC failures retain their separate quarantine/restart recovery above.
    # Missing evidence permits only the API's bounded retries.
    if baseline is None:
        return 'CONNECTION_FAILED'
    # MT5 also uses -6 during access-point/server switching. Require exact,
    # fresh transport evidence, or an explicit service-unavailable response.
    # This merely requests a later retry: identity and access gates stay intact.
    # Production MT5 buffered a rejection for 21 seconds after its journal timestamp.
    # Journal writes can lag the failed native call. Wait boundedly for the
    # original snapshot's evidence; never retry login or read account history here.
    deadline = time.monotonic() + settle_seconds
    while True:
        sync_failed = common_error = service_unavailable = False
        try:
            for line in fresh_journal_lines(data_path, baseline):
                fields = line.split('\t')
                if len(fields) < 5:
                    continue
                source, message = fields[-2], fields[-1].strip()
                sync_failed |= source == server and message == f"'{login}': error sending synchronization command"
                common_message = f"'{login}': authorization on {server} failed (Common error)"
                unavailable_message = f"'{login}': authorization on {server} failed (Service is not available)"
                if (source == 'Network' and
                        message.startswith(f"'{login}': authorization on {server} failed (") and message.endswith(')') and
                        message not in (common_message, unavailable_message)):
                    # A generic native return must not hide an explicit broker rejection.
                    # Unknown/localized reasons remain ambiguous; never infer suspension.
                    if message == f"'{login}': authorization on {server} failed (Invalid account)":
                        return 'AUTH_FAILED'
                    return 'CONNECTION_FAILED'
                common_error |= source == 'Network' and message == common_message
                service_unavailable |= source == 'Network' and message == unavailable_message
        except CollectionError:
            return 'CONNECTION_FAILED'  # Rotated/oversized evidence is unusable.
        except (OSError, UnicodeError):
            # A sharing violation or partial write may settle within this wait.
            sync_failed = common_error = service_unavailable = False
        if service_unavailable:
            return 'BROKER_SERVICE_UNAVAILABLE'
        if sync_failed and common_error:
            return 'NETWORK_UNAVAILABLE'
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 'CONNECTION_FAILED'
        time.sleep(min(0.25, remaining))


def read_with_recovery(read, identity, *, budget_seconds=5, max_attempts=3):
    """Retry a complete snapshot only after a verified reconnect, within one lease.

    Never log in again here. Discard every partial read. Identity/access failures
    propagate immediately, even during reconnect. The parent child deadline is
    still authoritative if a native call itself blocks.
    """
    deadline = None
    for attempt in range(max_attempts):
        try:
            return read()
        except (CollectionError, DataError) as error:
            code = error.code if isinstance(error, DataError) else str(error)
            if code in ('HISTORY_UNAVAILABLE', 'POSITIONS_UNAVAILABLE'):
                try:
                    identity()
                except CollectionError as check:
                    if str(check) != 'NETWORK_UNAVAILABLE':
                        raise
                else:
                    raise error  # No confirmed disconnect: preserve the original failure.
            elif code != 'NETWORK_UNAVAILABLE':
                raise
            if deadline is None:
                deadline = time.monotonic() + budget_seconds
            if attempt + 1 >= max_attempts:
                raise CollectionError('NETWORK_UNAVAILABLE') from None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CollectionError('NETWORK_UNAVAILABLE') from None
                time.sleep(min(0.25, remaining))
                try:
                    identity()
                    break
                except CollectionError as check:
                    if str(check) != 'NETWORK_UNAVAILABLE':
                        raise


def collect(request, native=None, windows=None):
    if native is None:
        import MetaTrader5 as native
    windows = windows or WindowsTerminal()
    slot, credentials = request["slot"], request["credentials"]
    executable, data_path = slot["executablePath"], slot["dataPath"]
    login, server = credentials["login"], credentials["serverName"]
    if not isinstance(login, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", login):
        raise CollectionError("INVALID_NATIVE_DATA")
    validate_data_path(executable, data_path)
    verified_build = None
    trading_mode = None
    access_method = None
    consented = credentials.get("allowTradingPassword") is True

    def identity():
        nonlocal verified_build, trading_mode, access_method
        if windows.process_identity(request["processId"], executable) != request["processIdentity"]:
            raise CollectionError("TERMINAL_CHANGED")
        account, terminal = native.account_info(), native.terminal_info()
        if (account is None or terminal is None or account.login != int(login) or account.server != server or
                Path(terminal.path).resolve() != Path(executable).parent.resolve() or Path(terminal.data_path).resolve() != Path(data_path).resolve()):
            raise CollectionError("IDENTITY_DRIFT")
        if not terminal.connected:
            raise CollectionError("NETWORK_UNAVAILABLE")
        if account.trade_allowed and not consented:
            raise CollectionError("TRADING_ENABLED")
        if trading_mode is not None and trading_mode != bool(account.trade_allowed):
            raise CollectionError("IDENTITY_DRIFT")
        trading_mode = bool(account.trade_allowed)
        if not terminal.tradeapi_disabled:
            raise CollectionError("PYTHON_TRADING_ENABLED")
        if not trading_mode and not consented:
            if windows.read_only_session(request["processId"], executable, request["processIdentity"], login, server, terminal.build):
                access_method = 'terminal_title_read_only'
            elif (type(terminal.build) is int and terminal.build in VERIFIED_BUILDS and
                  investor_session_evidence(data_path, baseline, login, server, login_started_at)):
                if windows.process_identity(request['processId'], executable) != request['processIdentity']:
                    raise CollectionError('TERMINAL_CHANGED')
                access_method = 'terminal_journal_read_only'
            else:
                raise CollectionError("INVESTOR_UNVERIFIED")
        if verified_build is not None and verified_build != terminal.build:
            raise CollectionError("IDENTITY_DRIFT")
        verified_build = terminal.build
        return account

    try:
        if windows.process_identity(request["processId"], executable) != request["processIdentity"]:
            raise CollectionError("TERMINAL_CHANGED")
        # Native API has no attach-only switch. Identity before/after fences its launch race.
        try:
            baseline = journal_baseline(data_path)
        except (OSError, CollectionError):
            baseline = None
        login_started_at = datetime.now()
        if not native.initialize(executable, login=int(login), password=credentials["investorPassword"], server=server,
                                 portable=Path(data_path).resolve() == Path(executable).parent.resolve(), timeout=20000):
            details = {}
            code = login_failure(native, data_path, baseline, login, server, diagnostics=details, detach=True)
            raise CollectionError(code, operation='initialize', native_code=details.get('nativeErrorCode'))
        if not native.login(int(login), password=credentials["investorPassword"], server=server, timeout=20000):
            details = {}
            code = login_failure(native, data_path, baseline, login, server, diagnostics=details, detach=True)
            raise CollectionError(code, operation='login', native_code=details.get('nativeErrorCode'))
        credentials.pop("investorPassword", None)
        def read_snapshot():
            # Native login can complete before the Windows caption is repainted.
            # Only the initial caption may settle; every retry rechecks account,
            # paths, process identity and both trading restrictions. Reads stay gated.
            # Busy terminals can repaint later than the successful native login.
            # Keep every identity/access check active and read no history while waiting.
            # MT5 buffers its journal: production evidence arrived 50-52s late.
            # Wait only when positive caption evidence is absent, within the
            # parent's 125s hard deadline. Never infer access from trade_allowed.
            caption_deadline = time.monotonic() + 65
            while True:
                try:
                    identity()
                    break
                except CollectionError as error:
                    if str(error) != "INVESTOR_UNVERIFIED" or time.monotonic() >= caption_deadline:
                        raise
                    time.sleep(0.25)
            plan = plan_recent_history(datetime.now(timezone.utc))
            before_ms = credentials.get("historyBeforeMs")
            window = plan_history_before(before_ms) if before_ms is not None else plan.native_window
            count_verified = callable(getattr(native, "history_deals_total", None))
            adaptive_recent = credentials.get("adaptiveRecentHistory") is True and count_verified and before_ms is None
            recent_before = credentials.get("recentBeforeMs")
            if recent_before is not None:
                floor = credentials.get("recentWindowFloorMs")
                if not adaptive_recent or type(floor) is not int or type(recent_before) is not int:
                    raise CollectionError("INVALID_NATIVE_DATA")
                window = HistoryWindow(datetime.fromtimestamp(floor / 1000, timezone.utc),
                                       datetime.fromtimestamp(recent_before / 1000, timezone.utc))
            recent_floor = window.start_ms

            def count(bounds):
                value = native.history_deals_total(*bounds)
                if type(value) is not int or value < 0:
                    raise CollectionError("HISTORY_UNAVAILABLE")
                return value

            if count_verified and (before_ms is not None or adaptive_recent):
                # Shrink dense historical windows; retain the fixed upper cursor so nothing is skipped.
                for _ in range(32):
                    if count(window.mt5_bounds()) <= 4000:
                        break
                    if window.end_ms - window.start_ms <= 1000:
                        raise CollectionError("BATCH_TOO_LARGE")
                    midpoint_ms = (window.start_ms + window.end_ms) // 2000 * 1000
                    window = HistoryWindow(datetime.fromtimestamp(midpoint_ms / 1000, timezone.utc), window.end)
                else:
                    raise CollectionError("BATCH_TOO_LARGE")
            # A warm-up read does not prove completeness; store only the final successful sample.
            first = native.history_deals_get(*window.mt5_bounds())
            if first is None:
                raise CollectionError("HISTORY_UNAVAILABLE")
            initial_deals = normalize_deals(first, window, max_records=5000)
            clock_symbols = {deal.symbol for deal in initial_deals if deal.symbol}
            clock_first = clock_sample(native, clock_symbols)
            identity()
            time.sleep(1)
            clock_second = clock_sample(native, clock_symbols)
            identity()
            expected = count(window.mt5_bounds()) if count_verified else None
            final = native.history_deals_get(*window.mt5_bounds())
            deals = normalize_deals(final, window, max_records=5000)
            if count_verified and (len(final) != expected or count(window.mt5_bounds()) != expected):
                raise CollectionError("HISTORY_UNAVAILABLE")
            # Equal counts can hide a changing set of tickets or broker corrections.
            # Settle this fixed window, retaining only the final identical sample.
            # A stable sample is NOT proof that all broker history has arrived.
            for settling in range(3):
                if {d.ticket: d for d in initial_deals} == {d.ticket: d for d in deals}:
                    break
                if settling == 2:
                    raise CollectionError("HISTORY_UNAVAILABLE")
                initial_deals = deals
                identity()
                time.sleep(1)
                final = native.history_deals_get(*window.mt5_bounds())
                deals = normalize_deals(final, window, max_records=5000)
                if count_verified and len(final) != count(window.mt5_bounds()):
                    raise CollectionError("HISTORY_UNAVAILABLE")
            older_empty = False
            if count_verified:
                # Conservative inclusive native endpoint: a boundary deal can delay completion, never skip it.
                older_bounds = (EPOCH, window.start.replace(microsecond=0))
                older_empty = count(older_bounds) == 0 and count(older_bounds) == 0
            empty_windows = None
            if count_verified and credentials.get('scanOlderHistory') is True:
                empty_windows = scan_empty_history(native, window.start_ms, identity,
                                                   max_windows=credentials.get('emptyHistoryWindowLimit', 64))
            identity()
            positions = normalize_positions(native.positions_get(), max_records=5000)
            account_info = identity()
            account = normalize_account({"balance": account_info.balance, "equity": account_info.equity, "currency": account_info.currency})
            if len(deals) + len(positions) > 5000:
                raise CollectionError("BATCH_TOO_LARGE")
            record_clock(server, clock_first, clock_second)
            return {"schemaVersion": 1, "login": login, "serverName": server,
                    "observedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "timestampBasis": "broker_reported_unresolved", "historyCompletenessVerified": False,
                    "investorVerified": not consented and not trading_mode, "pythonTradingDisabled": True,
                    "investorVerificationMethod": "trading_password_consent" if consented else access_method, "terminalBuild": verified_build,
                    "account": asdict(account),
                    "windowStartMs": window.start_ms, "windowEndMs": window.end_ms,
                    **({"rangeCountVerified": True, "rangeStableVerified": True, "olderHistoryEmpty": older_empty} if count_verified else {}),
                    **({'emptyHistoryWindows': empty_windows} if empty_windows is not None else {}),
                    **({"backfillBeforeMs": before_ms} if before_ms is not None else {}),
                    **({"recentWindowFloorMs": recent_floor} if adaptive_recent else {}),
                    **({"recentBeforeMs": recent_before} if recent_before is not None else {}),
                    "deals": [asdict(item) for item in deals], "positions": [asdict(item) for item in positions]}

        return read_with_recovery(read_snapshot, identity)
    except DataError as exc:
        code = exc.code if exc.code in ("HISTORY_UNAVAILABLE", "POSITIONS_UNAVAILABLE", "BATCH_TOO_LARGE") else "INVALID_NATIVE_DATA"
        raise CollectionError(code) from None
    except InventoryError:
        raise CollectionError("TERMINAL_CHANGED") from None
    except (OSError, UnicodeError):
        raise CollectionError("JOURNAL_UNAVAILABLE") from None
    finally:
        credentials.pop("investorPassword", None)
        native.shutdown()  # Disconnect IPC only; never terminate a user's terminal.
