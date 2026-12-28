"""Structured local runtime traces. Store identifiers and numeric metrics only."""

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from statistics import median

logger = logging.getLogger(__name__)

_trace = ContextVar("chat_trace", default=None)


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_event_counts(
        day TEXT NOT NULL, event TEXT NOT NULL, count INTEGER NOT NULL,
        PRIMARY KEY (day, event))""")
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_traces(
        id INTEGER PRIMARY KEY, turn_id INTEGER, subtask_id INTEGER,
        provider TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        total_ms INTEGER NOT NULL, ttft_ms INTEGER, input_tokens INTEGER, output_tokens INTEGER,
        cached_input_tokens INTEGER, tool_calls INTEGER NOT NULL, tool_errors INTEGER NOT NULL,
        tool_ms INTEGER NOT NULL, outcome TEXT NOT NULL,
        first_step_cache_ratio REAL, app_tool_rounds INTEGER NOT NULL DEFAULT 0,
        sanitizer_hit INTEGER NOT NULL DEFAULT 0, native_session_resumed INTEGER NOT NULL DEFAULT 0
    )""")
    cols = {r["name"] for r in db.execute("PRAGMA table_info(runtime_traces)")}
    for name, definition in {
        "context_tokens": "INTEGER",
        "costs_json": "TEXT",
        "local_ready_ms": "INTEGER",
        "resident_reused": "INTEGER NOT NULL DEFAULT 0",
        "session_epoch": "INTEGER",
        "first_step_cache_ratio": "REAL",
        "app_tool_rounds": "INTEGER NOT NULL DEFAULT 0",
        "sanitizer_hit": "INTEGER NOT NULL DEFAULT 0",
        "native_session_resumed": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in cols:
            db.execute(f"ALTER TABLE runtime_traces ADD COLUMN {name} {definition}")
    db.execute("CREATE INDEX IF NOT EXISTS runtime_traces_date ON runtime_traces(created_at)")
    db.execute("""CREATE INDEX IF NOT EXISTS runtime_traces_main
                  ON runtime_traces(provider, id DESC) WHERE subtask_id IS NULL""")


class Trace:
    def __init__(self):
        self.started = time.monotonic()
        self.ttft = None
        self.tool_calls = 0
        self.tool_errors = 0
        self.tool_ms = 0
        self.usage = {}
        self.costs = []
        self.first_step_cache_ratio = None
        self.app_tool_rounds = 0
        self.sanitizer_hit = 0
        self.native_session_resumed = 0
        self.local_ready_ms = None
        self.resident_reused = 0

    def delta(self):
        if self.ttft is None:
            self.ttft = int((time.monotonic() - self.started) * 1000)

    def add_usage(self, meta):
        if not isinstance(meta, dict):
            return
        for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
            value = meta.get(key)
            if type(value) is int and value >= 0:
                self.usage[key] = self.usage.get(key, 0) + value
        for cost in reversed(self.costs):
            if cost["kind"] == "prompt":
                for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
                    value = meta.get(key)
                    if type(value) is int and value >= 0:
                        cost[key] = cost.get(key, 0) + value
                break
        depth = meta.get("context_tokens")
        if type(depth) is int and depth >= 0:
            self.usage["context_tokens"] = depth
        if self.first_step_cache_ratio is None:
            fs_in = meta.get("first_step_input_tokens")
            fs_cached = meta.get("first_step_cached_input_tokens")
            if type(fs_in) is int and fs_in > 0 and type(fs_cached) is int and fs_cached >= 0:
                self.first_step_cache_ratio = round(min(1.0, fs_cached / fs_in), 4)
            else:
                in_tok = meta.get("input_tokens")
                cached_tok = meta.get("cached_input_tokens")
                if type(in_tok) is int and in_tok > 0 and type(cached_tok) is int and cached_tok >= 0:
                    self.first_step_cache_ratio = round(min(1.0, cached_tok / in_tok), 4)

    def record_harness(
        self,
        *,
        app_tool_rounds: int = 0,
        sanitizer_hit: bool = False,
        native_session_resumed: bool = False,
    ):
        if app_tool_rounds > 0:
            self.app_tool_rounds += app_tool_rounds
        if sanitizer_hit:
            self.sanitizer_hit = 1
        if native_session_resumed:
            self.native_session_resumed = 1

    def tool(self, started, ok, name="unknown", duration_ms=None):
        self.tool_calls += 1
        self.tool_errors += int(not ok)
        ms = duration_ms if type(duration_ms) is int and duration_ms >= 0 else int((time.monotonic() - started) * 1000)
        self.tool_ms += ms
        from backend.agent.tool_schemas import BUILTIN_TOOL_NAMES

        self.costs.append(dict(kind="tool", name=name if name in BUILTIN_TOOL_NAMES else "external",
                               duration_ms=ms, error=int(not ok)))

    def save(self, db, provider, model, outcome, *, turn_id=None, subtask_id=None, session_epoch=None):
        ensure_schema(db)
        db.execute("""INSERT INTO runtime_traces(
            turn_id,subtask_id,provider,model,total_ms,ttft_ms,input_tokens,
            output_tokens,cached_input_tokens,tool_calls,tool_errors,tool_ms,outcome,
            first_step_cache_ratio,app_tool_rounds,sanitizer_hit,native_session_resumed,context_tokens,session_epoch,
            local_ready_ms,resident_reused,costs_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                turn_id, subtask_id, provider, model or "default",
                int((time.monotonic() - self.started) * 1000), self.ttft,
                self.usage.get("input_tokens"), self.usage.get("output_tokens"),
                self.usage.get("cached_input_tokens"), self.tool_calls,
                self.tool_errors, self.tool_ms, outcome,
                self.first_step_cache_ratio, self.app_tool_rounds,
                self.sanitizer_hit, self.native_session_resumed, self.usage.get("context_tokens"), session_epoch,
                self.local_ready_ms, self.resident_reused, json.dumps(self.costs),
        ))


@contextmanager
def track(trace):
    token = _trace.set(trace)
    try:
        yield
    finally:
        _trace.reset(token)


def usage(meta):
    if trace := _trace.get():
        trace.add_usage(meta)


def tool(started, ok, name="unknown", duration_ms=None):
    if trace := _trace.get():
        trace.tool(started, ok, name, duration_ms)


def prompt(messages, tools):
    if trace := _trace.get():
        trace.costs.append(
            dict(
                kind="prompt",
                name="followup" if trace.costs else "initial",
                message_chars=sum(
                    len(m["content"])
                    for m in messages
                    if isinstance(m.get("content"), str)
                ),
                schema_chars=len(json.dumps(tools, ensure_ascii=False)) if tools else 0,
            )
        )


def cost_summary(db):
    """Main-chat cost distributions; missing provider usage is not zero usage."""
    ensure_schema(db)
    groups = {}
    for row in db.execute("""SELECT provider, model, input_tokens, ttft_ms, total_ms, costs_json
            FROM runtime_traces WHERE subtask_id IS NULL AND created_at >= datetime('now','-30 days')
            ORDER BY id DESC LIMIT 5000"""):
        turn = dict(
            kind="turn",
            name="main",
            **{k: row[k] for k in ("input_tokens", "ttft_ms", "total_ms")},
        )
        for item in [turn, *json.loads(row["costs_json"] or "[]")]:
            key = row["provider"], row["model"], item.pop("kind"), item.pop("name")
            group = groups.setdefault(key, {})
            for metric, value in item.items():
                if value is not None:
                    group.setdefault(metric, []).append(value)
    return [
        dict(
            provider=p,
            model=m,
            kind=k,
            name=n,
            metrics={
                metric: dict(samples=len(values), total=sum(values), p50=median(values))
                for metric, values in group.items()
            },
        )
        for (p, m, k, n), group in groups.items()
    ]


def record_harness(
    *,
    app_tool_rounds: int = 0,
    sanitizer_hit: bool = False,
    native_session_resumed: bool = False,
):
    if trace := _trace.get():
        trace.record_harness(
            app_tool_rounds=app_tool_rounds,
            sanitizer_hit=sanitizer_hit,
            native_session_resumed=native_session_resumed,
        )


def record_runtime_ready(milliseconds, mode):
    if trace := _trace.get():
        trace.local_ready_ms = milliseconds
        trace.resident_reused = mode


def record_event(event, db=None):
    """Count fixed-name lifecycle events, including those in MCP subprocesses."""
    try:
        if db is None:
            from backend.core.storage import database

            with database() as conn:
                conn.execute("PRAGMA busy_timeout=500")
                record_event(event, conn)
            return
        db.execute("""INSERT INTO runtime_event_counts VALUES(date('now'), ?, 1)
            ON CONFLICT(day,event) DO UPDATE SET count=count+1""", (event,))
    except (sqlite3.Error, OSError):
        logger.warning("Could not count runtime event %s", event)


def event_summary(db):
    ensure_schema(db)
    return dict(db.execute("""SELECT event, sum(count) FROM runtime_event_counts
        WHERE day >= date('now', '-29 days') GROUP BY event ORDER BY event"""))


def summary(db):
    ensure_schema(db)
    # A single read snapshot covers the provider totals and main-chat metrics.
    return [dict(row) for row in db.execute("""WITH recent AS (
          SELECT * FROM runtime_traces WHERE created_at >= datetime('now','-30 days')
        ), depths AS (
          SELECT provider, context_tokens,
                 row_number() OVER (PARTITION BY provider ORDER BY context_tokens) AS pos,
                 count(*) OVER (PARTITION BY provider) AS n
          FROM recent WHERE subtask_id IS NULL AND context_tokens IS NOT NULL
        ), percentiles AS (
          SELECT provider,
                 max(CASE WHEN pos=(n+1)/2 THEN context_tokens END) AS p50,
                 max(CASE WHEN pos=(95*n+99)/100 THEN context_tokens END) AS p95
          FROM depths GROUP BY provider
        ), totals AS (
          SELECT provider, count(*) AS runs, sum(outcome!='ok') AS failed,
                 cast(avg(ttft_ms) AS INTEGER) AS ttft_ms,
                 sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
                 sum(cached_input_tokens) AS cached_input_tokens,
                 sum(CASE WHEN cached_input_tokens IS NOT NULL THEN input_tokens END) AS cache_observed_input_tokens,
                 round(avg(first_step_cache_ratio), 4) AS avg_first_step_cache_ratio,
                 sum(app_tool_rounds) AS app_tool_rounds, sum(sanitizer_hit) AS sanitizer_hits,
                 sum(native_session_resumed) AS native_session_resumes,
                 sum(tool_calls) AS tool_calls, sum(tool_errors) AS tool_errors,
                 cast(avg(CASE WHEN subtask_id IS NULL THEN max(0, input_tokens-cached_input_tokens) END)
                      AS INTEGER) AS main_avg_uncached_input_tokens
          FROM recent GROUP BY provider
        ) SELECT totals.*, p50 AS main_context_p50, p95 AS main_context_p95
          FROM totals LEFT JOIN percentiles USING (provider) ORDER BY provider""")]


def tokens_from_usage(usage):
    values = [usage[key] for key in ("input_tokens", "output_tokens") if key in usage]
    return sum(values) if values else None
