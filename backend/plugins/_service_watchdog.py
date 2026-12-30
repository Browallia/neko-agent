"""Reap the service process group (or Windows Job Object) when the host closes stdin."""

import os
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path


def _win32_main(argv):
    import _winapi
    import msvcrt

    # The watchdog runs with -I in the plugin's data directory. Import only
    # from the trusted host installation, never from the child working tree.
    if __name__ == "__main__":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from backend.core import process_control

    if sys.stdin is None:
        return 0
    stdin_fd = sys.stdin.fileno()
    state_lock = threading.Lock()
    host_closed = threading.Event()

    def _host_open():
        if host_closed.is_set():
            return False
        try:
            _winapi.PeekNamedPipe(msvcrt.get_osfhandle(stdin_fd), 0)
        except OSError:  # Broken, disconnected or otherwise unverifiable pipe.
            host_closed.set()
            return False
        return True

    if not _host_open():
        return 0
    try:
        child = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL,
            **process_control.subprocess_isolation_kwargs(suspended=True),
        )
    except OSError:
        return 127
    job = process_control.ProcessJob()

    def _watch_stdin():
        try:
            while os.read(stdin_fd, 1):
                pass
        except OSError:
            pass
        with state_lock:
            host_closed.set()
            job.terminate()

    try:
        with state_lock:
            if not job.start_suspended(child.pid, can_resume=_host_open):
                return 0
        # A pending synchronous ReadFile can block PeekNamedPipe on this handle.
        # Start the blocking reader only after the final pre-resume probe.
        threading.Thread(target=_watch_stdin, daemon=True).start()
        while child.poll() is None and not host_closed.wait(0.05):
            pass
    except OSError:
        return 127
    finally:
        with state_lock:
            try:
                process_control.terminate_process_tree(child.pid, job=job, force=True)
            finally:
                job.close()
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1.5)
    return child.returncode if child.returncode is not None else 127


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
