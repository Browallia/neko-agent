"""Reap the service process group when the host closes the only pipe writer."""

import os
import select
import signal
import subprocess
import sys
import time
from contextlib import suppress


def signal_group(pid, sig):
    with suppress(ProcessLookupError):
        os.killpg(pid, sig)


def main(argv):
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
