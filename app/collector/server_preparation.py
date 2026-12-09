"""Between-job server preparation; slot replacement is fenced and offline only."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import time

from .server_builder import ServerBuilder, validate_builder
from .windows_inventory import WindowsTerminal, InventoryError, catalogue_fingerprint


def update_running(executable):
    root = Path(os.environ.get('APPDATA', '')) / 'MetaQuotes' / 'Terminal'
    native = WindowsTerminal()
    for origin in root.glob('*/origin.txt'):
        try:
            if origin.parent.is_symlink() or origin.parent.is_junction():
                raise InventoryError('UPDATE_PATH_UNSAFE')
            raw = origin.read_bytes()
            text = raw.decode('utf-16') if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else raw.decode('utf-8-sig')
            if Path(text.strip()).resolve() != Path(executable).resolve().parent:
                continue
            updater = origin.parent / 'liveupdate' / 'terminal64.exe'
            pid, identity = native.find_process(str(updater))
            if pid is not None:
                from .update_recovery import recover_stalled_update
                try:
                    with native.inventory_lock(str(executable)):
                        if recover_stalled_update(native, executable, updater, pid, identity):
                            continue
                except OSError:
                    return True  # Unreadable/changing update files do not permit a second launch.
                return True
            if updater.exists():
                # Process enumeration can miss an elevated updater, and a newly
                # handed-off updater may not yet be visible. Its executable is
                # evidence of an unfinished update, never permission to relaunch.
                from .update_recovery import observe_blocked_update, recover_orphaned_update
                with native.inventory_lock(str(executable)):
                    if recover_orphaned_update(native, executable, updater):
                        continue
                observe_blocked_update(executable, updater, 'UPDATE_PROCESS_UNVERIFIED')
                return True
        except (OSError, UnicodeError):
            return True  # An unreadable/locked package is never permission to relaunch.
        except InventoryError as error:
            if str(error) == 'AMBIGUOUS_TERMINAL_PROCESS':
                return True
            raise
    return False


def start_terminal(executable):
    native = WindowsTerminal()
    with native.inventory_lock(str(executable)):
        if native.find_process(str(executable))[0] is not None:
            return True
        if update_running(executable):
            return False
        return _launch_terminal(executable)


def _launch_terminal(executable):
    marker = Path(executable).parent / '.terminal-launch.json'
    now = time.time()
    try:
        if marker.exists():
            previous = json.loads(marker.read_text(encoding='utf-8'))['at']
            if now - previous < 60:
                return False
        temporary = marker.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump({'at': now}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    except (OSError, ValueError, KeyError, TypeError):
        raise InventoryError('RECOVERY_BUDGET_UNAVAILABLE') from None
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    child_env = {key: value for key, value in os.environ.items() if key.upper() != 'MT5_AGENT_TOKEN'}
    subprocess.Popen([str(executable), '/portable'], cwd=str(Path(executable).parent), startupinfo=startup,
                     env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True)
    return True


def stop_fenced_terminal(native, executable, identity, client, slot_id):
    """Stop only an API-fenced managed process without MT5's LiveUpdate handoff.

    Caller owns the slot mutex. A graceful WM_CLOSE runs the pending updater,
    which can wait indefinitely for UAC credentials on unattended machines.
    The server fence proves no collection may run; credentials remain in the
    disposable collector, and the next process must pass fresh inventory.
    """
    from .restart_budget import reserve_restart
    from .update_recovery import terminate_verified, defer_staged_updates
    remote = client.call('/config')
    fenced = next((s for s in remote.get('slots', []) if s.get('id') == slot_id), {})
    if not identity or fenced.get('quarantineIdentity') != identity:
        raise InventoryError('TERMINAL_CHANGED')
    pid, current = native.find_process(str(executable))
    if not pid:
        defer_staged_updates(native, executable)
        return
    if current != identity:
        raise InventoryError('TERMINAL_CHANGED')
    reserve_restart(executable, identity)
    terminate_verified(native, executable, pid, identity)
    defer_staged_updates(native, executable)


def staged_update_exists(executable):
    root = Path(os.environ.get('APPDATA', '')) / 'MetaQuotes' / 'Terminal'
    for origin in root.glob('*/origin.txt'):
        try:
            raw = origin.read_bytes()
            value = raw.decode('utf-16') if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else raw.decode('utf-8-sig')
            if Path(value.strip()).resolve() == Path(executable).resolve().parent:
                folder = origin.parent / 'liveupdate'
                if folder.exists() and any(p.is_file() for p in folder.iterdir()):
                    return True
        except (OSError, UnicodeError):
            return True
    return False


def close_terminal(native, executable):
    pid, identity = native.find_process(str(executable))
    if not pid:
        return
    if staged_update_exists(executable):
        raise InventoryError('UPDATE_MAINTENANCE_REQUIRED')
    from .restart_budget import reserve_restart
    reserve_restart(executable, identity)
    mains = [h for h in native.windows(pid) if native.class_name(h) == 'MetaQuotes::MetaTrader::5.00']
    dialogs = [h for h in native.windows(pid) if native.class_name(h) == '#32770' and native.u.IsWindowVisible(h)]
    if len(mains) == 1 and len(dialogs) == 1:
        native.defer_live_update(pid, str(executable), identity, mains[0], dialogs[0])
    if len(mains) != 1 or any(native.class_name(h) == '#32770' and native.u.IsWindowVisible(h) for h in native.windows(pid)):
        raise InventoryError('TERMINAL_UI_BUSY')
    if native.process_identity(pid, str(executable)) != identity:
        raise InventoryError('TERMINAL_CHANGED')
    native.u.PostMessageW(mains[0], 0x10, 0, 0)
    deadline = time.monotonic() + 10
    while native.find_process(str(executable))[0] and time.monotonic() < deadline:
        time.sleep(0.1)
    if native.find_process(str(executable))[0]:
        raise InventoryError('TERMINAL_STOP_TIMEOUT')


class ServerPreparation:
    def __init__(self, builder):
        paths = builder if isinstance(builder, (list, tuple)) else [builder]
        self.builders = [validate_builder(path, 'validation', 'validation') for path in paths]
        self.builder = self.builders[0]
        self.native = ServerBuilder()
        self.retry_at = {}

    def once(self, workers):
        from .catalogue_sync import synchronize_once, verified_snapshot, install_catalogue
        workers = [worker for worker in workers if verified_snapshot(worker)]
        if not workers:
            return None
        synchronized = synchronize_once(workers)
        if synchronized:
            return synchronized
        requests = workers[0].client.call('/config').get('preparationRequests', [])
        builders = getattr(self, 'builders', [self.builder])
        for request in requests[:100]:
            server, company = request.get('serverName'), request.get('company')
            validate_builder(self.builder, company, server)
            missing = [w for w in workers if server not in w.inventory.last_snapshots[w.slot['id']]['serverNames']]
            for builder in builders:
                build = self.native.terminal_build(str(builder))
                compatible = [w for w in missing if w.windows.terminal_build(w.slot['executablePath']) == build]
                key = (server, str(builder))
                if not compatible or time.monotonic() < self.retry_at.get(key, 0):
                    continue
                if not self.native.find_process(str(builder))[0]:
                    start_terminal(builder)
                    return {'state': 'BUILDER_STARTING', 'serverName': server, 'terminalBuild': build}
                try:
                    result = self.native.search(str(builder), company, server)
                    if result['state'] != 'PRESENT' and company != server:
                        result = self.native.search(str(builder), server, server)
                except InventoryError as exc:
                    if str(exc) == 'DISCOVERY_UI_BUSY_0_0':
                        return {'state': 'BUILDER_STARTING', 'serverName': server, 'terminalBuild': build}
                    raise
                if result['state'] != 'PRESENT':
                    # Another build/search may still find it. The API expires only
                    # genuinely unobserved, never-collected requests after 15 min.
                    self.retry_at[key] = time.monotonic() + 300
                    return {'state': result['state'], 'serverName': server, 'terminalBuild': build}
                with self.native.inventory_lock(str(builder)):
                    pid, identity = self.native.find_process(str(builder))
                    before = catalogue_fingerprint(builder.parent)
                    names = set(self.native.visible_servers(pid, str(builder), identity, managed_login=True, dialog_timeout=10))
                    if server not in names or not 0 < len(names) <= 2000:
                        raise InventoryError('BUILDER_CATALOG_INCOMPLETE')
                    data = (builder.parent / 'config' / 'servers.dat').read_bytes()
                    if (sha256(data).hexdigest() != before or catalogue_fingerprint(builder.parent) != before or
                            self.native.process_identity(pid, str(builder)) != identity):
                        raise InventoryError('CATALOGUE_CHANGED')
                eligible = [w for w in compatible if set(w.inventory.last_snapshots[w.slot['id']]['serverNames']).issubset(names)]
                if not eligible:
                    raise InventoryError('BUILDER_CATALOG_INCOMPLETE')
                # Exactly one idle, same-build slot. The common installer owns
                # fencing, restart limits, backups and offline-only replacement.
                installed = install_catalogue(eligible[0], data, names, build)
                return dict(installed, serverName=server, terminalBuild=build)
        return None
