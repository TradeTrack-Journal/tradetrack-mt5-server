"""Lossless NTFS compression of cold quote caches and closed journals only.

No deletion, hard-linking, account bases/trades, configuration, executables or
active files. Hold an exclusive handle and verify SHA-256 before/after.
"""
import ctypes
from ctypes import wintypes as w
import hashlib
import os
from pathlib import Path
import re
import stat
import time


def allowed_path(path, root):
    path, root = Path(path).absolute(), Path(root).absolute()
    if not path.is_relative_to(root):
        return False
    parts = path.relative_to(root).parts
    if len(parts) == 2 and parts[0] == 'production':
        return bool(re.fullmatch(r'(?:worker-\d{4}-\d{2}-\d{2}\.jsonl|\d{8}-\d{6}(?:\.watchdog)?\.(?:stdout|stderr)\.log)', parts[1]))
    if len(parts) < 4 or parts[0] != 'slots' or not re.fullmatch(r'demo-(?:0[1-9]|10)', parts[1]):
        return False
    if len(parts) == 4 and parts[2] == 'logs':
        return bool(re.fullmatch(r'\d{8}\.log', parts[3]))
    return (len(parts) == 7 and parts[2] == 'bases' and parts[4] == 'history'
            and bool(re.fullmatch(r'\d{4}\.hcc', parts[6])))


def check_path(path, root):
    if not allowed_path(path, root):
        raise ValueError('STORAGE_PATH_NOT_ALLOWED')
    for part in (path, *path.parents):
        if part.lstat().st_file_attributes & 0x400:
            raise ValueError('STORAGE_REPARSE_POINT')
        if part == root:
            break


def candidates(root, now, minimum_age=48 * 3600):
    # Bounded directory patterns: never recursively traverse account trade data.
    patterns = ('production/worker-*.jsonl', 'production/*.stdout.log',
                'production/*.stderr.log', 'slots/demo-*/logs/*.log',
                'slots/demo-*/bases/*/history/*/*.hcc')
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            if not allowed_path(path, root):
                continue
            try:
                check_path(path, root)
                s = path.stat()
            except (OSError, ValueError):
                continue
            if (stat.S_ISREG(s.st_mode) and s.st_nlink == 1
                    and 256 * 1024 <= s.st_size <= 64 * 1024 * 1024
                    and now - s.st_mtime >= minimum_age
                    and not s.st_file_attributes & (0x800 | 0x4000)):
                yield path


def compress_verified(path, root, minimum_age=48 * 3600, now=None):
    import msvcrt
    path, root = Path(path).absolute(), Path(root).absolute()
    check_path(path, root)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, ctypes.c_void_p, w.DWORD,
                                      ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    kernel.DeviceIoControl.restype = w.BOOL
    kernel.GetCompressedFileSizeW.argtypes = [w.LPCWSTR, ctypes.POINTER(w.DWORD)]
    kernel.GetCompressedFileSizeW.restype = w.DWORD

    def allocated():
        high = w.DWORD()
        ctypes.set_last_error(0)
        low = kernel.GetCompressedFileSizeW(str(path), ctypes.byref(high))
        if low == 0xffffffff and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        return (high.value << 32) | low

    # Sharing=0 skips files opened by MT5, and prevents opening during verification.
    handle = kernel.CreateFileW(str(path), 0xc0000000, 0, None, 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(fd, 'r+b') as stream:
        before = os.fstat(stream.fileno())
        actual = path.stat()
        if ((before.st_dev, before.st_ino) != (actual.st_dev, actual.st_ino)
                or actual.st_nlink != 1 or not stat.S_ISREG(before.st_mode)
                or actual.st_file_attributes & (0x400 | 0x800 | 0x4000)
                or not 256 * 1024 <= before.st_size <= 64 * 1024 * 1024
                or (time.time() if now is None else now) - before.st_mtime < minimum_age):
            return None
        first = hashlib.file_digest(stream, 'sha256').hexdigest()
        size_before = allocated()
        mode, returned = w.WORD(1), w.DWORD()
        if not kernel.DeviceIoControl(handle, 0x9c040, ctypes.byref(mode), 2,
                                      None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        stream.seek(0)
        second = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
        if first != second or before.st_size != after.st_size:
            raise ValueError('STORAGE_CONTENT_VERIFICATION_FAILED')
        return {'path': str(path.relative_to(root)), 'sha256': first, 'size': before.st_size,
                'beforeBytes': size_before, 'afterBytes': allocated()}
