"""Remember a published restart hint for the current worker attempt, not a grant."""

import sqlite3
from contextlib import closing, suppress

STATUS = "restart_suggested"


def record(path, tid, attempt):
    if type(attempt) is not int or not 0 < attempt < 2**63:
        return
    # A hint is advisory even when its closeout bookkeeping is unavailable.
    # Update one existing metadata key, consumed at finish; no history to prune.
    database = path.parent / "agent.sqlite3"
    with suppress(sqlite3.Error), closing(
        sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.25)
    ) as db, db:
        db.execute(
            """UPDATE subtasks SET runner_meta=json_set(coalesce(runner_meta, '{}'),
                   '$.restart_suggested_attempt', attempt)
               WHERE id=? AND attempt=? AND status='running'""",
            (tid, attempt),
        )
