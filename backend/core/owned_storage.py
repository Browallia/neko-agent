"""Owner inbox and task receipts. Run inside storage.init's existing transaction."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS owned_calls(
    owner TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    response TEXT NOT NULL, created_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(owner,request_id)
);
CREATE TABLE IF NOT EXISTS owned_sessions(
    owner TEXT PRIMARY KEY, epoch INTEGER NOT NULL DEFAULT 0,
    latest INTEGER NOT NULL DEFAULT 0, processed INTEGER NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0, stop_seq INTEGER NOT NULL DEFAULT 0,
    live INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS owned_inputs(
    owner TEXT NOT NULL, request_id TEXT NOT NULL, source TEXT NOT NULL,
    fingerprint TEXT NOT NULL, bytes INTEGER NOT NULL, authority TEXT NOT NULL,
    instruction TEXT, chain_id TEXT NOT NULL, state TEXT NOT NULL,
    seq INTEGER, message_id TEXT, execution_id TEXT, reason TEXT,
    PRIMARY KEY(owner,request_id), UNIQUE(owner,seq), UNIQUE(owner,message_id)
);
CREATE INDEX IF NOT EXISTS owned_input_queue ON owned_inputs(owner,state,source,seq);
CREATE INDEX IF NOT EXISTS owned_input_run ON owned_inputs(owner,execution_id);
CREATE UNIQUE INDEX IF NOT EXISTS owned_decision ON owned_inputs(owner,authority) WHERE source='decision';
CREATE TABLE IF NOT EXISTS owned_event_keys(
    owner TEXT NOT NULL, event_key TEXT NOT NULL, request_id TEXT NOT NULL,
    PRIMARY KEY(owner,event_key)
);
CREATE TABLE IF NOT EXISTS owned_executions(
    execution_id TEXT PRIMARY KEY, owner TEXT NOT NULL, epoch INTEGER NOT NULL,
    request_id TEXT NOT NULL, source TEXT NOT NULL, chain_id TEXT NOT NULL,
    state TEXT NOT NULL, read_only INTEGER NOT NULL, provisional INTEGER NOT NULL, cleanup TEXT,
    UNIQUE(owner,epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS owned_current ON owned_executions(owner)
    WHERE state IN ('ready','running','returned');
CREATE INDEX IF NOT EXISTS owned_cleanup ON owned_executions(owner,cleanup) WHERE cleanup IS NOT NULL;
CREATE TABLE IF NOT EXISTS owned_operations(
    operation_id TEXT PRIMARY KEY, owner TEXT NOT NULL, chain_id TEXT NOT NULL,
    execution_id TEXT NOT NULL, action TEXT NOT NULL, unit TEXT NOT NULL,
    fingerprint TEXT NOT NULL, state TEXT NOT NULL, result TEXT, task_id INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner,chain_id,action,unit)
);
CREATE INDEX IF NOT EXISTS owned_ops_recent ON owned_operations(owner,created_at DESC);
CREATE INDEX IF NOT EXISTS owned_ops_state ON owned_operations(owner,state);
CREATE INDEX IF NOT EXISTS owned_ops_unit ON owned_operations(owner,action,unit);
CREATE INDEX IF NOT EXISTS owned_tasks_status ON subtasks(owner,status,id);
CREATE TABLE IF NOT EXISTS owned_outbox(
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, delivery_id TEXT NOT NULL UNIQUE,
    task_ids TEXT NOT NULL CHECK(json_valid(task_ids)),
    instruction TEXT, trigger_mode TEXT, status TEXT NOT NULL DEFAULT 'pending',
    payload TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS owned_by_owner ON owned_outbox(owner,status,id);
CREATE INDEX IF NOT EXISTS owned_due ON owned_outbox(next_at,id)
    WHERE status IN ('ready','queued','running');
CREATE INDEX IF NOT EXISTS owned_op_execution ON owned_operations(owner,execution_id);
CREATE INDEX IF NOT EXISTS owned_input_chain ON owned_inputs(owner,chain_id,state);
"""


def migrate(db):
    if "reply_execution" not in {r[1] for r in db.execute("PRAGMA table_info(owned_outbox)")}:
        db.execute("ALTER TABLE owned_outbox ADD COLUMN reply_execution TEXT")
    # Early v4 previews had no timestamp. Keep request keys even after
    # discarding old responses, so retries cannot repeat a side effect.
    if "created_at" not in {r[1] for r in db.execute("PRAGMA table_info(owned_calls)")}:
        db.execute("ALTER TABLE owned_calls ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
    db.execute("UPDATE owned_calls SET created_at=strftime('%s','now') WHERE created_at=0")
    # Preserve authority, including confirmations and dispatch instructions
    # needed by held, in-flight and not-yet-delivered task results.
    db.execute("""UPDATE owned_calls AS c SET response=''
                  WHERE response!='' AND created_at<strftime('%s','now','-30 days')
                    AND request_id NOT GLOB 'event:*' AND request_id NOT GLOB 'input:*'
                    AND request_id NOT GLOB 'confirm:*'
                    AND NOT EXISTS (SELECT 1 FROM subtasks t
                                    WHERE t.owner=c.owner AND t.dispatch_key=c.request_id)
                    AND NOT EXISTS (SELECT 1 FROM owned_operations op
                                    WHERE op.owner=c.owner AND op.operation_id=c.request_id)""")
    db.execute("""DELETE FROM owned_outbox
                WHERE status IN ('done','failed','archived','expired','absorbed','cancelled')
                  AND julianday(updated_at)<julianday('now','-30 days')""")
    # Keep small request/decision/event keys and committed reply identities for replay.
    # The plugin owns the transcript. Its copy must not be touched here.
    db.execute("""UPDATE owned_inputs AS i SET instruction=NULL, authority=json_remove(authority,'$.payload')
                  WHERE state IN ('done','stopped','revoked')
                    AND (instruction IS NOT NULL OR json_type(authority,'$.payload') IS NOT NULL)
                    AND EXISTS (SELECT 1 FROM owned_calls c WHERE c.owner=i.owner
                                AND c.request_id='input:'||i.request_id
                                AND c.created_at < unixepoch('now','-30 days'))""")
    # An interrupted assignment can still replay a successful operation. Compact only
    # closed chains, retaining the same non-repeatable marker as a reviewed result.
    db.execute("""UPDATE owned_operations AS op SET result='{"reviewed":true}'
                  WHERE state='done' AND created_at < unixepoch('now','-30 days')
                    AND result IS NOT NULL AND result!='{"reviewed":true}'
                    AND NOT EXISTS (SELECT 1 FROM owned_inputs i
                                    WHERE i.owner=op.owner AND i.chain_id=op.chain_id
                                      AND i.state IN ('prepared','queued','buffered','running'))""")
    # Orphaned execution attempts can accumulate on repeated interruptions.
    db.execute("""DELETE FROM owned_executions AS e
                  WHERE state='interrupted' AND cleanup IS NULL
                    AND EXISTS (SELECT 1 FROM owned_calls c WHERE c.owner=e.owner
                                AND c.request_id='input:'||e.request_id
                                AND c.created_at < unixepoch('now','-30 days'))
                    AND NOT EXISTS (SELECT 1 FROM owned_inputs i
                                    WHERE i.owner=e.owner AND i.execution_id=e.execution_id)
                    AND NOT EXISTS (SELECT 1 FROM owned_operations op
                                    WHERE op.owner=e.owner AND op.execution_id=e.execution_id)""")
