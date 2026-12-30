"""Cross-platform exclusive file locks (POSIX flock / Windows LockFileEx)."""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_IO_PENDING = 997

    class _OverlappedOffset(ctypes.Structure):
        _fields_ = [("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD)]

    class _OverlappedUnion(ctypes.Union):
        _fields_ = [("Offsets", _OverlappedOffset), ("Pointer", ctypes.c_void_p)]

    class _OVERLAPPED(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("u", _OverlappedUnion),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL
else:
    import fcntl


def lock_fd(fd: int, *, blocking: bool = True, shared: bool = False) -> None:
    """Acquire an exclusive (or shared) lock on an open file descriptor."""
    if sys.platform == "win32":
        handle = msvcrt.get_osfhandle(fd)
        flags = 0 if shared else _LOCKFILE_EXCLUSIVE_LOCK
        if not blocking:
            flags |= _LOCKFILE_FAIL_IMMEDIATELY
        overlapped = _OVERLAPPED()
        ok = _kernel32.LockFileEx(
            wintypes.HANDLE(handle),
            flags,
            0,
            1,
            0,
            ctypes.byref(overlapped),
        )
        if not ok:
            err = ctypes.get_last_error()
            if err in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
                raise BlockingIOError(err, "Resource temporarily unavailable")
            raise ctypes.WinError(err)
        return
    flags = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB)
    fcntl.flock(fd, flags)


def unlock_fd(fd: int) -> None:
    """Release an exclusive lock on an open file descriptor."""
    if sys.platform == "win32":
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _OVERLAPPED()
        _kernel32.UnlockFileEx(
            wintypes.HANDLE(handle),
            0,
            1,
            0,
            ctypes.byref(overlapped),
        )
        return
    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def locked_fd(fd: int, *, blocking: bool = True, shared: bool = False):
    """Context manager acquiring and releasing a lock on `fd`."""
    lock_fd(fd, blocking=blocking, shared=shared)
    try:
        yield fd
    finally:
        try:
            unlock_fd(fd)
        except OSError:
            pass


def open_exclusive_lock_file(path: Path, *, blocking: bool = True) -> int:
    """Open or create a private regular lock file without following symlinks and lock it."""
    from backend.core import fs_security

    flags = os.O_CREAT | os.O_RDWR
    if fs_security.IS_WINDOWS:
        # CREATE_NEW applies the private DACL before the name becomes visible.
        # Never change an existing file's ACL or release its name while locked.
        try:
            fd = fs_security.open_regular_nofollow(path, flags | os.O_EXCL, write_dac=True, share_delete=False)
        except FileExistsError:
            fd = fs_security.open_regular_nofollow(path, os.O_RDWR, share_delete=False)
            created = False
        else:
            created = True
    else:
        fd = fs_security.open_regular_nofollow(path, flags)
        created = False
    try:
        if created:
            fs_security.protect_private_fd(fd)
        fs_security.verify_private_path(path, fd=fd, secret=True, is_dir=False)
        lock_fd(fd, blocking=blocking)
    except BaseException:
        os.close(fd)
        raise
    return fd
