"""Boot and request gates shared between an update worker and server_runner."""

import time
from pathlib import Path

from backend.ops import server_runtime as runtime

TRANSACTION = "update_transaction.json"


def transaction(path):
    try:
        return runtime.read_json(path / TRANSACTION)
    except FileNotFoundError:
        return {}


def wait_to_boot(path, root):
    deadline = time.monotonic() + 120
    while transaction(path).get("boot_blocked"):
        if time.monotonic() >= deadline:
            raise RuntimeError("update cutover requires recovery; run updater status")
        time.sleep(0.2)
    state = transaction(path)
    if state.get("withhold") and state.get("deploy_mode") == "release_slot":
        active = Path(state["root"]).parent.parent / "current"
        if active.resolve() != root:
            raise RuntimeError("restart was launched from a stale Release slot")


def withheld(path):
    return bool(transaction(path).get("withhold"))
