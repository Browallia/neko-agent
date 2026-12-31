"""Cross-platform process-group / Windows Job Object lifecycle and process identity."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259
    _CREATE_SUSPENDED = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _THREAD_QUERY_LIMITED_INFORMATION = 0x0800
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    _JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    _JobObjectBasicProcessIdList = 3
    _JobObjectBasicUIRestrictions = 4
    _JobObjectExtendedLimitInformation = 9
    _TH32CS_SNAPPROCESS = 0x00000002
    _TH32CS_SNAPTHREAD = 0x00000004
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD,
    ]
    _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32First.restype = wintypes.BOOL
    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32Next.restype = wintypes.BOOL
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
    _kernel32.GetProcessIdOfThread.restype = wintypes.DWORD
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD


def subprocess_isolation_kwargs(*, detached: bool = False, suspended: bool = False) -> dict[str, Any]:
    """Return platform-appropriate subprocess kwargs for process-group isolation."""
    if IS_WINDOWS:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if suspended:
            flags |= _CREATE_SUSPENDED
        if detached:
            flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def resume_process(pid: int, *, can_resume: Callable[[], bool] | None = None) -> bool:
    """Find the suspended primary thread (Popen closed its handle) and check liveness just before resume."""
    if not IS_WINDOWS:
        raise NotImplementedError
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if snapshot == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        threads = []
        entry = _THREADENTRY32(ctypes.sizeof(_THREADENTRY32))
        more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                threads.append(entry.th32ThreadID)
            more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        if len(threads) != 1:
            raise OSError("Cannot identify suspended primary thread")
    finally:
        _kernel32.CloseHandle(snapshot)
    thread = _kernel32.OpenThread(
        _THREAD_SUSPEND_RESUME | _THREAD_QUERY_LIMITED_INFORMATION, False, threads[0],
    )
    if not thread:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if _kernel32.GetProcessIdOfThread(thread) != pid:
            raise OSError("Cannot identify suspended primary thread")
        if can_resume is not None and not can_resume():
            return False
        if _kernel32.ResumeThread(thread) != 1:
            raise OSError("Cannot resume suspended primary thread")
        return True
    finally:
        _kernel32.CloseHandle(thread)


def windows_rss_kib(pids: set[int]) -> int:
    """Return the total working set for live processes, in the same units as /proc."""
    total = 0
    for pid in pids:
        proc = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not proc:
            error = ctypes.get_last_error()
            if error == 87:  # Exited since the job snapshot.
                continue
            raise ctypes.WinError(error)
        try:
            info = _PROCESS_MEMORY_COUNTERS(ctypes.sizeof(_PROCESS_MEMORY_COUNTERS))
            if not _kernel32.K32GetProcessMemoryInfo(proc, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            total += info.WorkingSetSize
        finally:
            _kernel32.CloseHandle(proc)
    return total // 1024


class ProcessJob:
    """Windows Job Object binding a child process tree for atomic termination; no-op on POSIX."""

    def __init__(
        self, *, memory_limit_bytes: int | None = None,
        active_process_limit: int | None = None, ui_restricted: bool = False,
    ) -> None:
        self._handle: int | None = None
        self._assigned_pids: set[int] = set()
        if IS_WINDOWS:
            handle = _kernel32.CreateJobObjectW(None, None)
            if handle:
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                basic = info.BasicLimitInformation
                basic.LimitFlags = (_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                                    | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION)
                if memory_limit_bytes is not None:
                    basic.LimitFlags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
                    info.JobMemoryLimit = memory_limit_bytes
                if active_process_limit is not None:
                    basic.LimitFlags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                    basic.ActiveProcessLimit = active_process_limit
                limits_set = _kernel32.SetInformationJobObject(
                    handle, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info),
                )
                # Handles, clipboard (read/write), system parameters, atoms, desktop and exit.
                ui = wintypes.DWORD(0xFF & ~0x10)  # Do not impose DISPLAYSETTINGS.
                if limits_set and (not ui_restricted or _kernel32.SetInformationJobObject(
                    handle, _JobObjectBasicUIRestrictions, ctypes.byref(ui), ctypes.sizeof(ui),
                )):
                    self._handle = handle
                else:
                    _kernel32.CloseHandle(handle)

    @property
    def active(self) -> bool:
        return bool(IS_WINDOWS and self._handle)

    def contains(self, pid: int) -> bool:
        return bool(IS_WINDOWS and self._handle and pid > 0 and pid in self._assigned_pids)

    def assign(self, pid: int) -> bool:
        if not IS_WINDOWS or not self._handle or pid <= 0:
            return False
        proc = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not proc:
            return False
        try:
            ok = bool(_kernel32.AssignProcessToJobObject(self._handle, proc))
            if ok:
                self._assigned_pids.add(pid)
            return ok
        finally:
            _kernel32.CloseHandle(proc)

    def start_suspended(self, pid: int, *, can_resume: Callable[[], bool] | None = None) -> bool:
        """Bind before executing child code. The caller must reap on error or a vetoed resume."""
        if not self.assign(pid):
            raise OSError("Cannot assign suspended process to Windows job")
        return resume_process(pid, can_resume=can_resume)

    def process_ids(self) -> set[int]:
        """Include descendants such as the interpreter started by a venv launcher."""
        if not self.active:
            return set()
        capacity = 16
        while capacity <= 65536:
            # JOBOBJECT_BASIC_PROCESS_ID_LIST: two DWORDs, then ULONG_PTR[].
            buf = ctypes.create_string_buffer(8 + capacity * ctypes.sizeof(ctypes.c_size_t))
            if _kernel32.QueryInformationJobObject(
                self._handle, _JobObjectBasicProcessIdList, buf, ctypes.sizeof(buf), None,
            ):
                count = wintypes.DWORD.from_buffer(buf, 4).value
                return set((ctypes.c_size_t * count).from_buffer(buf, 8))
            error = ctypes.get_last_error()
            if error != 234:  # ERROR_MORE_DATA
                raise ctypes.WinError(error)
            capacity *= 2
        raise OSError("Windows job process list exceeds limit")

    def terminate(self, exit_code: int = 1) -> bool:
        if IS_WINDOWS and self._handle:
            return bool(_kernel32.TerminateJobObject(self._handle, exit_code))
        return False

    def close(self) -> None:
        self._assigned_pids.clear()
        if IS_WINDOWS and self._handle:
            handle = self._handle
            self._handle = None
            _kernel32.CloseHandle(handle)


def _win32_terminate_pid(pid: int) -> None:
    proc = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
    if proc:
        try:
            _kernel32.TerminateProcess(proc, 1)
        finally:
            _kernel32.CloseHandle(proc)


def _win32_snapshot_parents() -> dict[int, int]:
    """Snapshot current Win32 process parent-PID relationships."""
    if not IS_WINDOWS:
        return {}
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return {}
    parents: dict[int, int] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return parents


def _win32_creation_time(pid: int) -> int | None:
    ident = process_identity(pid)
    if not ident or ":" not in ident:
        return None
    try:
        return int(ident.split(":", 1)[1])
    except ValueError:
        return None


def _win32_terminate_tree(root_pid: int) -> None:
    """Terminate `root_pid` and any verified descendants bottom-up (fallback when Job is unavailable)."""
    root_ct = _win32_creation_time(root_pid)
    parents = _win32_snapshot_parents()
    children_map: dict[int, list[int]] = {}
    for child, parent in parents.items():
        if child != parent:
            children_map.setdefault(parent, []).append(child)
    order: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen or cur <= 0:
            continue
        seen.add(cur)
        order.append(cur)
        for ch in children_map.get(cur, ()):
            if ch not in seen:
                stack.append(ch)
    for target in reversed(order):
        if target == root_pid:
            if root_ct is not None:
                force_kill_verified_pid(target, f"{target}:{root_ct}")
            else:
                _win32_terminate_pid(target)
        else:
            child_ct = _win32_creation_time(target)
            if child_ct is not None and (root_ct is None or child_ct >= root_ct):
                force_kill_verified_pid(target, f"{target}:{child_ct}")


def terminate_process_tree(
    pid: int,
    *,
    job: ProcessJob | None = None,
    force: bool = False,
) -> None:
    """Signal or kill a child process and its descendants."""
    if pid <= 0:
        return
    if not IS_WINDOWS:
        sig = signal.SIGKILL if force else signal.SIGTERM
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)
        return
    contained = job is not None and job.contains(pid)
    if contained and force:
        if not job.terminate(1):
            _win32_terminate_tree(pid)
        return
    if not force:
        # Try gentle CTRL_BREAK_EVENT first for CREATE_NEW_PROCESS_GROUP children.
        with suppress(OSError, ProcessLookupError):
            os.kill(pid, signal.CTRL_BREAK_EVENT)
            return
    if contained and job.terminate(1):
        return
    _win32_terminate_tree(pid)


def process_alive(pid: int) -> bool:
    """Return True if process `pid` currently exists and has not exited."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


def process_identity(pid: int) -> str | None:
    """Return a stable process start-time token to guard against PID reuse."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not IS_WINDOWS:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
            stdout=subprocess.PIPE,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout.strip()
        fields = result.split(maxsplit=1)
        return fields[1] if len(fields) == 2 and not fields[0].startswith("Z") else None
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        code = wintypes.DWORD(0)
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        ts = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return f"{pid}:{ts}"
    finally:
        _kernel32.CloseHandle(handle)


def force_kill_verified_pid(pid: int, expected_identity: str) -> bool:
    """Force-terminate `pid` only if its Win32 creation time still matches `expected_identity`."""
    if not IS_WINDOWS:
        return False
    handle = _kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE, False, pid
    )
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return True
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return False
        ts = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        if f"{pid}:{ts}" != expected_identity:
            return False
        return bool(_kernel32.TerminateProcess(handle, 1))
    finally:
        _kernel32.CloseHandle(handle)


def is_same_or_descendant(pid: int, ancestor_pid: int) -> bool:
    """Return True if `pid == ancestor_pid` or (on Windows) `pid` is a child/descendant of `ancestor_pid`.

    Windows `.venv\\Scripts\\python.exe` is a launcher stub that spawns the base Python
    interpreter as a child process, so `server.json["pid"]` can be a direct child of
    the `Popen` stub PID.
    """
    if pid == ancestor_pid:
        return True
    if not IS_WINDOWS or pid <= 0 or ancestor_pid <= 0:
        return False
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return False
    parents: dict[int, int] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    cur = pid
    seen: set[int] = set()
    while cur and cur not in seen:
        seen.add(cur)
        parent = parents.get(cur, 0)
        if parent == ancestor_pid:
            return True
        cur = parent
    return False


def parent_process_name() -> str:
    """Return the executable basename of the parent process, or empty string if unavailable."""
    ppid = os.getppid()
    if not IS_WINDOWS:
        try:
            parent = subprocess.run(
                ["ps", "-o", "comm=", "-p", str(ppid)],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        except FileNotFoundError:
            return ""
        return Path(parent).name
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return ""
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                if entry.th32ProcessID == ppid:
                    return Path(entry.szExeFile).name.lower()
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
        return ""
    finally:
        _kernel32.CloseHandle(snap)
