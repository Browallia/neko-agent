"""Reap the service process group (or Windows Job Object) when the host closes stdin."""

import os
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress


def _win32_main(argv):
    import ctypes
    from ctypes import wintypes

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JobObjectExtendedLimitInformation = 9

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    host_closed = threading.Event()

    def _watch_stdin():
        try:
            while sys.stdin.buffer.read(1):
                pass
        except OSError:
            pass
        finally:
            host_closed.set()

    threading.Thread(target=_watch_stdin, daemon=True).start()

    job = kernel32.CreateJobObjectW(None, None)
    if job:
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        )
    try:
        if host_closed.is_set():
            return 0
        try:
            child = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            return 127
        assigned = False
        if job:
            proc = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, child.pid)
            if proc:
                try:
                    assigned = bool(kernel32.AssignProcessToJobObject(job, proc))
                finally:
                    kernel32.CloseHandle(proc)
        try:
            while child.poll() is None and not host_closed.is_set():
                time.sleep(0.05)
        finally:
            if child.poll() is None:
                with suppress(OSError):
                    os.kill(child.pid, signal.CTRL_BREAK_EVENT)
                try:
                    child.wait(timeout=0.8)
                except subprocess.TimeoutExpired:
                    if job and assigned:
                        kernel32.TerminateJobObject(job, 1)
                    if child.poll() is None:
                        with suppress(OSError):
                            child.kill()
            if job and assigned:
                kernel32.TerminateJobObject(job, 1)
            if child.poll() is None:
                with suppress(OSError):
                    child.kill()
            code = child.wait()
        return code if code >= 0 else 128 - code
    finally:
        if job:
            kernel32.CloseHandle(job)


def signal_group(pid, sig):
    with suppress(ProcessLookupError):
        os.killpg(pid, sig)


def main(argv):
    if sys.platform == "win32":
        return _win32_main(argv)
    # The child must never inherit the host-liveness pipe.
    if select.select([0], [], [], 0)[0]:
        return 0
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, process_group=0)
    except OSError:
        return 127
    try:
        while child.poll() is None:
            if select.select([0], [], [], 0.1)[0]:
                break
    finally:
        signal_group(child.pid, signal.SIGTERM)
        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline:
            child.poll()
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                # Darwin may report EPERM while the group is exiting. Retry
                # the probe, without suppressing errors on real signals.
                if sys.platform != "darwin":
                    raise
            time.sleep(0.05)
        else:
            signal_group(child.pid, signal.SIGKILL)
        code = child.wait()
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
