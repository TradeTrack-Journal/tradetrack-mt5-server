"""Bounded, standard-user lossless housekeeping; never deletes terminal data."""
import argparse
import ctypes
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import time

from app.collector.storage_compression import candidates, compress_verified
from app.collector.windows_inventory import WindowsTerminal


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', required=True)
    p.add_argument('--store', required=True)
    p.add_argument('--max-seconds', type=int, default=180)
    p.add_argument('--max-files', type=int, default=128)
    p.add_argument('--apply', action='store_true')
    args = p.parse_args()
    root, store = Path(args.root).absolute(), Path(args.store).absolute()
    if root != Path(r'C:\TradeTrack\worker') or store != root / 'cold-storage':
        raise ValueError('UNEXPECTED_STORAGE_ROOT')
    store.mkdir(exist_ok=True)
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    k.SetPriorityClass(k.GetCurrentProcess(), 0x100000)  # Background CPU and I/O.
    with WindowsTerminal().inventory_lock(str(store) + '-compression'):
        result = dict(applied=args.apply, examined=0, compressed=0, skippedBusy=0,
                      failures=0, savedBytes=0, budgetReached=False, freeBefore=shutil.disk_usage(root).free)
        start = time.monotonic()
        for path in candidates(root, time.time()):
            if time.monotonic() - start >= args.max_seconds or result['examined'] >= args.max_files:
                result['budgetReached'] = True
                break
            result['examined'] += 1
            if not args.apply:
                continue
            try:
                record = compress_verified(path, root)
                if record:
                    with (store / 'manifest.jsonl').open('a', encoding='utf-8') as f:
                        f.write(json.dumps(dict(record, at=datetime.now(timezone.utc).isoformat())) + '\n')
                    result['compressed'] += 1
                    result['savedBytes'] += record['beforeBytes'] - record['afterBytes']
                    if result['compressed'] % 20 == 0:
                        print(json.dumps(result), flush=True)
            except OSError as exc:
                if getattr(exc, 'winerror', None) in (5, 32, 33):
                    result['skippedBusy'] += 1
                else:
                    result['failures'] += 1
                    result['lastError'] = type(exc).__name__
            except ValueError:
                # Integrity failures stop this pass; do not silently continue.
                raise
        result.update(at=datetime.now(timezone.utc).isoformat(), freeAfter=shutil.disk_usage(root).free)
        result['diskNeedsAttention'] = result['freeAfter'] < 10 * 1024**3
        temp = store / 'status.pending.json'
        temp.write_text(json.dumps(result, indent=2), encoding='utf-8')
        temp.replace(store / 'status.json')
        print(json.dumps(result), flush=True)
        if result['failures']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
