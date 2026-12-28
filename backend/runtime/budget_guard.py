"""Durable limits for unattended work and user-controlled budget pauses."""

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException

_LEGACY_PRESETS = {
    "strict": (100_000, 10, 150, 500_000, 40, 60_000, 10),
    "balanced": (300_000, 30, 500, 1_500_000, 120, 150_000, 20),
    "relaxed": (800_000, 60, 1_000, 5_000_000, 300, 300_000, 40),
}
PRESETS = {
    "strict": (2_000_000, 20, 200, 10_000_000, 100, 500_000, 15),
    "balanced": (8_000_000, 50, 500, 40_000_000, 300, 1_500_000, 30),
    "relaxed": (25_000_000, 150, 1_000, 120_000_000, 800, 5_000_000, 60),
}
LIMIT_KEYS = (
    "pipeline_tokens", "pipeline_runs", "task_steps", "daily_tokens", "daily_runs",
    "dreaming_tokens", "dreaming_calls",
)
DEFAULT_SETTINGS = {
    "budget_enabled": "true",
    "budget_preset": "balanced",
    "budget_dreaming_cloud_fallback": "false",
    **{f"budget_{key}": str(value) for key, value in zip(LIMIT_KEYS, PRESETS["balanced"], strict=True)},
}
LIMIT_NOTICE = "已达到 Token 消耗保护上限"
PAUSE_NOTICE = "夜间整理已达到 Token 消耗保护上限，部分深度分析已跳过。"


def ensure_schema(db):
    for statement in (
        """CREATE TABLE IF NOT EXISTS budget_ledger(
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, scope TEXT NOT NULL,
            pipeline_key TEXT, execution_key TEXT, provider TEXT NOT NULL,
            tier TEXT NOT NULL, tokens INTEGER NOT NULL DEFAULT 0,
            estimated INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0,
            calls INTEGER NOT NULL DEFAULT 0, steps INTEGER NOT NULL DEFAULT 0,
            effective_tokens INTEGER, cached_tokens INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS budget_ledger_day ON budget_ledger(day)",
        "CREATE INDEX IF NOT EXISTS budget_ledger_pipeline ON budget_ledger(pipeline_key)",
        "CREATE INDEX IF NOT EXISTS budget_ledger_execution ON budget_ledger(execution_key)",
        """CREATE TABLE IF NOT EXISTS budget_pauses(
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, scope_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open', revision INTEGER NOT NULL DEFAULT 0,
            message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            reason TEXT NOT NULL, resolution TEXT, resolved_at TEXT
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS budget_open_pause
           ON budget_pauses(scope,scope_key) WHERE status='open'""",
        """CREATE TABLE IF NOT EXISTS budget_paused_work(
            kind TEXT NOT NULL, work_id INTEGER NOT NULL, pause_id INTEGER NOT NULL REFERENCES budget_pauses(id),
            PRIMARY KEY(kind,work_id)
        )""",
        """CREATE TABLE IF NOT EXISTS budget_grants(
            pause_id INTEGER PRIMARY KEY REFERENCES budget_pauses(id), scope TEXT NOT NULL,
            scope_key TEXT NOT NULL, tokens INTEGER NOT NULL, runs INTEGER NOT NULL, steps INTEGER NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS budget_dreaming_runs(
            id TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS budget_pipeline_aliases(
            pipeline_key TEXT PRIMARY KEY, canonical TEXT NOT NULL
        )""",
    ):
        db.execute(statement)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(budget_ledger)")}
    if "effective_tokens" not in columns:
        db.execute("ALTER TABLE budget_ledger ADD COLUMN effective_tokens INTEGER")
    if "cached_tokens" not in columns:
        db.execute("ALTER TABLE budget_ledger ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
    _migrate_limits(db)


def _migrate_limits(db):
    saved = dict(db.execute("SELECT key,value FROM settings WHERE key GLOB 'budget_*'"))
    if saved.get("budget_limits_version") == "2":
        return
    patch = {"budget_limits_version": "2"}
    if saved.get("budget_preset") == "custom":
        for index, key in enumerate(LIMIT_KEYS):
            if not key.endswith("_tokens"):
                continue
            setting = f"budget_{key}"
            for name, old_limits in _LEGACY_PRESETS.items():
                if saved.get(setting) == str(old_limits[index]):
                    patch[setting] = str(PRESETS[name][index])
                    break
    else:
        patch.update({f"budget_{key}": str(value) for key, value in configured_limits(saved).items()})
    db.executemany(
        "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        patch.items(),
    )


def _now():
    return datetime.now().astimezone()


def local_day():
    return _now().date().isoformat()


def settings(db, *, enabled=True):
    from backend.core.storage import get_settings

    saved = get_settings(db)
    if enabled and (os.getenv("NEKO_BUDGET_GUARD_DISABLED") == "1" or saved["budget_enabled"] != "true"):
        return None
    return configured_limits(saved)


def configured_limits(saved):
    preset = saved.get("budget_preset", "balanced")
    values = PRESETS.get(preset, PRESETS["balanced"])
    if preset == "custom":
        values = tuple(int(saved[f"budget_{key}"]) for key in LIMIT_KEYS)
    return dict(zip(LIMIT_KEYS, values, strict=True))


def classify_billing_tier(provider, model, *, adapter=None):
    from backend.runtime import aux_llm, codex_deepseek, provider_registry

    if provider == "local":
        return "local_free"
    if provider == "codex" and model in codex_deepseek.MODELS:
        return "metered_api"
    if provider in ("codex", "claude", "copilot", "agy", "dsh") or provider_registry.registry.is_profile(provider):
        return "cli_subscription"
    if isinstance(adapter, provider_registry.ManagedAdapter):
        adapter = adapter.inner
    local = (aux_llm._local_adapter(adapter, model) is not None if adapter is not None
             else aux_llm.route_is_local((provider, model)))
    return "local_free" if local else "metered_api"


def estimate(*texts):
    return sum((len(text.encode()) + 2) // 3 for text in texts if isinstance(text, str))


def _valid_tokens(value):
    return type(value) is int and value >= 0


def _usage_parts(usage):
    usage = usage or {}
    incoming = usage.get("input_tokens")
    outgoing = usage.get("output_tokens")
    cached = usage.get("cached_input_tokens")
    if not (_valid_tokens(incoming) and _valid_tokens(outgoing)):
        return None, None
    return incoming + outgoing, min(incoming, cached) if _valid_tokens(cached) else None


def effective_tokens(usage=None, reported=None):
    """Fold normalized cache reads to 10%, falling back to a reported total."""
    gross, cached = _usage_parts(usage)
    if cached is None:
        return reported if _valid_tokens(reported) else gross
    return gross - cached + (cached + 9) // 10


def fmt_tokens(tokens):
    for unit, divisor in (("亿", 100_000_000), ("万", 10_000)):
        if tokens >= divisor:
            value = f"{tokens / divisor:,.2f}".rstrip("0").rstrip(".")
            return f"{value} {unit}"
    return f"{tokens:,}"


def _accounted_usage(tier, reported, estimated, usage):
    effective = effective_tokens(usage, reported)
    if effective is None:
        tokens = 0 if tier == "cli_subscription" else estimated
        return tokens, int(tokens > 0), tokens, 0
    gross, cached = _usage_parts(usage)
    return reported if _valid_tokens(reported) else gross, 0, effective, cached or 0


def record(db, scope, provider, tier, *, pipeline=None, execution=None, runs=0,
           calls=0, steps=0, reported=None, estimated=0, usage=None):
    tokens = _accounted_usage(tier, reported, estimated, usage)
    return db.execute(
        """INSERT INTO budget_ledger(day,scope,pipeline_key,execution_key,provider,tier,tokens,estimated,
                                    effective_tokens,cached_tokens,runs,calls,steps)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (local_day(), scope, canonical_pipeline(db, pipeline), execution, provider, tier, *tokens, runs, calls, steps),
    ).lastrowid


def reconcile(db, entry, tier, reported, estimated, *, usage=None):
    tokens = _accounted_usage(tier, reported, estimated, usage)
    db.execute("UPDATE budget_ledger SET tokens=?,estimated=?,effective_tokens=?,cached_tokens=? WHERE id=?",
               (*tokens, entry))


def canonical_pipeline(db, pipeline):
    while pipeline:
        alias = db.execute(
            "SELECT canonical FROM budget_pipeline_aliases WHERE pipeline_key=?", (pipeline,),
        ).fetchone()
        if alias is None:
            break
        pipeline = alias["canonical"]
    return pipeline


def related_pipelines(db, pipeline):
    pipeline = canonical_pipeline(db, pipeline)
    return [pipeline, *(row["pipeline_key"] for row in db.execute(
        "SELECT pipeline_key FROM budget_pipeline_aliases WHERE canonical=?", (pipeline,),
    ))]


def pipeline_for_task(db, task):
    if task["pipeline_key"]:
        return canonical_pipeline(db, task["pipeline_key"])
    # Pre-upgrade tasks have no stored lineage. Resolve the oldest reachable ancestor.
    from backend.runtime.subtasks import _parse_depends_on

    rows = {task["id"]: task}
    pending = _parse_depends_on(task["depends_on_json"])
    while pending:
        tid = pending.pop()
        if tid in rows:
            continue
        row = db.execute("SELECT * FROM subtasks WHERE id=? AND owner=? AND local_analysis=0",
                         (tid, task["owner"])).fetchone()
        if row is not None:
            rows[tid] = row
            pending.extend(_parse_depends_on(row["depends_on_json"]))
    root = rows[min(rows)]
    plan = db.execute("SELECT root_message_id FROM continuation_plans WHERE message_id=?",
                      (root["message_id"],)).fetchone()
    return canonical_pipeline(db, root["pipeline_key"] or (
        f"chain:{plan['root_message_id']}" if plan else f"subtask:{root['id']}"
    ))


def join_continuation(db, root, tasks):
    key = canonical_pipeline(db, f"chain:{root}")
    for task in tasks:
        prior = pipeline_for_task(db, task)
        if prior != key:
            db.execute("UPDATE budget_pipeline_aliases SET canonical=? WHERE canonical=?", (key, prior))
            db.execute("INSERT INTO budget_pipeline_aliases VALUES (?,?)", (prior, key))
    return key


@dataclass(frozen=True)
class LimitHit:
    scope: str
    key: str
    reason: str
    used: int
    limit: int
    pipeline: str | None = None
    steps: int = 0


def _usage(db, where, bindings, *, daily=False):
    # Keep paid Dreaming tokens in the daily spend cap. Its calls have their own quota.
    runs = "CASE WHEN scope!='dreaming' AND tier!='local_free' THEN runs END" if daily else "runs"
    metered_calls = "tier='metered_api' AND scope!='dreaming'" if daily else "tier='metered_api'"
    tokens = "coalesce(effective_tokens, CASE WHEN tier='metered_api' THEN tokens ELSE 0 END)"
    return db.execute(
        f"""SELECT coalesce(sum(CASE WHEN tier!='local_free' THEN {tokens} END),0) AS tokens,
                   coalesce(sum(CASE WHEN tier!='local_free' AND estimated=0 THEN {tokens} END),0) AS reported,
                   coalesce(sum({runs}),0) AS runs,
                   coalesce(sum(CASE WHEN {metered_calls} THEN calls END),0) AS api_calls,
                   coalesce(sum(calls),0) AS calls
            FROM budget_ledger WHERE {where}""",
        bindings,
    ).fetchone()


def _grants(db, scope, keys):
    rows = db.execute(
        """SELECT coalesce(sum(tokens),0),coalesce(sum(runs),0),coalesce(sum(steps),0)
           FROM budget_grants WHERE scope=? AND scope_key IN (SELECT value FROM json_each(?))""",
        (scope, json.dumps(keys)),
    ).fetchone()
    return tuple(rows)


def _limit_hit(db, tier, scope, key, keys, usage, limits, *, action, pipeline=None):
    token_delta, run_delta, _ = _grants(db, scope, keys)
    tokens = limits[f"{scope}_tokens"] + token_delta
    count_key = "calls" if scope == "dreaming" else "runs"
    runs = limits[f"{scope}_{count_key}"] + run_delta
    if tier != "local_free":
        ceiling = tokens if usage["reported"] else tokens * 5 // 4
        if usage["tokens"] >= ceiling:
            return LimitHit(scope, key, "tokens", usage["tokens"], ceiling, pipeline)
    if tier == "metered_api" and action in ("run", "call") and usage["api_calls"] >= runs:
        return LimitHit(scope, key, "calls", usage["api_calls"], runs, pipeline)
    if scope == "dreaming" and usage["calls"] >= runs:
        return LimitHit(scope, key, "calls", usage["calls"], runs, pipeline)
    starting_work = action == "run" or (action == "call" and scope == "daily" and pipeline is None)
    if starting_work and usage["runs"] >= runs and (scope != "daily" or tier != "local_free"):
        return LimitHit(scope, key, "runs", usage["runs"], runs, pipeline)
    return None


def task_steps(db, task):
    return db.execute(
        """SELECT count(*) FROM subtask_steps WHERE subtask_id=? AND attempt=?
           AND kind NOT IN ('watchdog','message','model_fallback')
           AND coalesce(status,'done') NOT IN ('running','pending')""",
        (task["id"], task["attempt"]),
    ).fetchone()[0]


def check(db, tier, *, pipeline=None, dreaming=None, action="run", task=None, emergency=False):
    limits = settings(db)
    if limits is None:
        return None
    if pipeline:
        keys = related_pipelines(db, pipeline)
        pipeline = keys[0]
        usage = _usage(db, "pipeline_key IN (SELECT value FROM json_each(?))", (json.dumps(keys),))
        hit = _limit_hit(db, tier, "pipeline", pipeline, keys, usage, limits, action=action, pipeline=pipeline)
        if hit and not emergency:
            return hit
        steps = task_steps(db, task) if task is not None and action != "run" else 0
        if steps:
            grants = _grants(db, "pipeline", keys)[2]
            threshold = (limits["task_steps"] + grants) * (3 if emergency else 2) // 2
            if steps >= threshold:
                return LimitHit("pipeline", pipeline, "steps", steps, threshold, pipeline, steps)
    if dreaming:
        hit = _limit_hit(db, tier, "dreaming", dreaming, [dreaming], _usage(
            db, "scope='dreaming' AND execution_key=?", (dreaming,),
        ), limits, action=action)
        if hit:
            return hit
    day = local_day()
    return _limit_hit(db, tier, "daily", day, [day], _usage(
        db, "day=? AND scope!='main'", (day,), daily=True,
    ), limits, action=action, pipeline=pipeline)


class BudgetExceeded(Exception):
    def __init__(self, hit, checkpoint=None):
        self.hit = hit
        self.checkpoint = checkpoint
        super().__init__(LIMIT_NOTICE)


@dataclass
class DreamingBudget:
    key: str
    allow_cloud_fallback: bool
    paused: bool = False
    local_unavailable: bool = False
    cloud_limit_hit: bool = False
    hit: LimitHit | None = None


dreaming_budget = ContextVar("dreaming_budget", default=None)


@contextmanager
def dreaming_run():
    from backend.core.storage import database

    with database() as db:
        active = settings(db) is not None
        saved = db.execute("SELECT value FROM settings WHERE key='budget_dreaming_cloud_fallback'").fetchone()
    budget = DreamingBudget(uuid4().hex, bool(saved and saved["value"] == "true")) if active else None
    token = dreaming_budget.set(budget)
    try:
        yield budget
    finally:
        dreaming_budget.reset(token)
        if budget and budget.hit:
            with database() as db:
                db.execute("INSERT INTO budget_dreaming_runs VALUES(?,'paused_budget',?)",
                           (budget.key, budget.hit.reason))


def _publish_pause(db, hit, kind, work_id):
    from backend.agent.decisions import normalize_decision
    from backend.core import decision_state, storage
    from backend.runtime import subtasks

    stamp = _now().isoformat(timespec="seconds")
    pause = db.execute(
        """INSERT INTO budget_pauses(scope,scope_key,reason) VALUES(?,?,?)
           ON CONFLICT(scope,scope_key) WHERE status='open' DO UPDATE SET revision=revision+1,reason=excluded.reason
           RETURNING *""", (hit.scope, hit.key, hit.reason),
    ).fetchone()
    db.execute("INSERT OR REPLACE INTO budget_paused_work VALUES(?,?,?)", (kind, work_id, pause["id"]))
    ids = {"subtask": [], "plan": []}
    for row in db.execute("SELECT kind,work_id FROM budget_paused_work WHERE pause_id=? ORDER BY work_id",
                          (pause["id"],)):
        ids[row["kind"]].append(row["work_id"])
    daily = hit.scope == "daily"
    title = "今日后台任务已暂停" if daily else "当前任务链已暂停"
    limits = settings(db, enabled=False)
    delta = {"tokens": limits[f"{hit.scope}_tokens"], "runs": limits[f"{hit.scope}_runs"],
             "steps": limits["task_steps"] if hit.scope == "pipeline" else 0}
    subject = "今日全部后台任务" if daily else "当前任务链（含关联子任务与自动续跑）"
    cap = "每日上限" if daily else "单条任务上限"
    if hit.reason == "tokens":
        summary = (f"{subject}累计已消耗约 {fmt_tokens(hit.used)} Token（已折减缓存上下文），"
                   f"达到{cap} {fmt_tokens(hit.limit)} Token。")
    elif hit.reason == "steps":
        summary = f"当前子任务单次已执行 {hit.used:,} 步，达到防卡死步数上限 {hit.limit:,} 步。"
    else:
        unit = "运行" if hit.reason == "runs" else "调用模型"
        summary = f"{subject}累计已{unit} {hit.used:,} 次，达到{cap} {hit.limit:,} 次"
        summary += "（并非当前单个任务消耗）。" if daily else "。"
    summary += "主聊天不受影响，已有进度和文件已保留。" if daily else "已有进度和文件已保留。"
    extra_tokens = fmt_tokens(delta["tokens"])
    grant_label = "今日追加额度继续" if daily else "为本条任务追加额度继续"
    grant_description = (
        f"为今天追加 {extra_tokens} Token 和 {delta['runs']} 次运行额度，从暂停处继续。" if daily else
        f"为当前任务链追加 {extra_tokens} Token、{delta['runs']} 次运行和 {delta['steps']} 步额度，从暂停处继续。"
    )
    if hit.pipeline:
        completed = db.execute(
            """SELECT id,title FROM subtasks WHERE status='done' AND owner='main' AND local_analysis=0
               AND pipeline_key IN (SELECT value FROM json_each(?)) ORDER BY id DESC LIMIT 5""",
            (json.dumps(related_pipelines(db, hit.pipeline)),),
        ).fetchall()
        if completed:
            summary += "\n\n已完成：" + "、".join(
                subtasks.safe_detail(row["title"]) or f"任务 #{row['id']}" for row in completed
            )
    card, _ = normalize_decision({
        "title": title, "question": "要继续处理这些后台任务吗？",
        "allow_delegate": False, "allow_custom": False,
        "options": [
            {"id": "grant_once", "label": grant_label, "description": grant_description,
             "recommended": True},
            {"id": "stop", "label": "先停下，汇总已有成果",
             "description": "取消后续步骤，保留已改的文件和已完成的报告。"},
        ],
    })
    card["budget_pause"] = {
        "pause_id": pause["id"], "revision": pause["revision"], "scope": hit.scope,
        "pipeline_key": hit.pipeline, "reason": hit.reason, "used": hit.used,
        "limit": hit.limit, "grant_delta": delta, "paused_subtask_ids": ids["subtask"],
        "paused_plan_ids": ids["plan"],
    }
    mid = pause["message_id"]
    if mid is None:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,decision,created_at,archived,context_kind)
               VALUES(NULL,'',?,?,?,0,'system_notice')""", (summary, json.dumps(card, ensure_ascii=False), stamp),
        ).lastrowid
        db.execute("UPDATE budget_pauses SET message_id=? WHERE id=?", (mid, pause["id"]))
        db.notify_domain("decision.required", {"message_id": mid, "title": title, "summary": summary})
    else:
        previous = db.execute("SELECT decision FROM messages WHERE id=?", (mid,)).fetchone()
        if previous and previous["decision"]:
            prior_card = json.loads(previous["decision"])
            card["card_id"] = prior_card.get("card_id") or f"legacy_{mid}"
            card["state_version"] = decision_state.decision_version(prior_card) + 1
        db.execute("UPDATE messages SET reply=?,decision=? WHERE id=?",
                   (summary, json.dumps(card, ensure_ascii=False), mid))
    db.notify("message", mid)
    db.notify_decision(mid)
    storage.sync_message_fts(db, mid)
    return mid


def pause_task(db, task, hit, *, retry_context=None):
    from backend.runtime import owned_tasks, subtasks

    row = db.execute(
        """UPDATE subtasks SET status='paused_budget',progress=?,
           retry_context=coalesce(?,retry_context) WHERE id=? AND attempt=? AND status=? RETURNING *""",
        (LIMIT_NOTICE + "，等待你确认", json.dumps(retry_context, ensure_ascii=False) if retry_context is not None else None,
         task["id"], task["attempt"], task["status"]),
    ).fetchone()
    if row is not None:
        db.execute(
            """UPDATE subtask_messages SET status='pending'
               WHERE subtask_id=? AND role='user' AND status='processing'""", (row["id"],),
        )
        if row["local_analysis"]:
            row = db.execute(
                """UPDATE subtasks SET status='failed',progress=NULL,error=?,
                   finished_at=? WHERE id=? RETURNING *""", (LIMIT_NOTICE, subtasks.now(), row["id"]),
            ).fetchone()
        elif row["owner"] != "main":
            owned_tasks.on_result(db, row)
        else:
            _publish_pause(db, hit, "subtask", row["id"])
        subtasks.event(db, row)


def pause_plan(db, plan, hit, *, context=None, progress=None):
    changed = db.execute(
        """UPDATE continuation_plans SET status='paused_budget',updated_at=?,
           dependency_context=coalesce(?,dependency_context),
           no_progress_streak=coalesce(?,no_progress_streak),progress_snapshot=coalesce(?,progress_snapshot)
           WHERE id=? AND status=?""",
        (_now().isoformat(timespec="seconds"), context, *(progress or (None, None)), plan["id"], plan["status"]),
    )
    if changed.rowcount:
        _publish_pause(db, hit, "plan", plan["id"])


def resolve_budget_pause(db, mid, card, choice):
    """Resolve exactly once in the caller's BEGIN IMMEDIATE transaction."""
    from backend.core import storage
    from backend.runtime import continuations, subtasks

    if choice not in ("grant_once", "stop"):
        raise HTTPException(400, "请选择继续或停下")
    metadata = card["budget_pause"]
    stamp = _now().isoformat(timespec="seconds")
    pause = db.execute(
        """UPDATE budget_pauses SET status='resolved',resolution=?,resolved_at=?
           WHERE id=? AND message_id=? AND revision=? AND status='open' RETURNING *""",
        (choice, stamp, metadata["pause_id"], mid, metadata["revision"]),
    ).fetchone()
    if pause is None:
        raise HTTPException(409, "这张确认卡已更新或处理，请刷新后查看")
    work = db.execute("SELECT * FROM budget_paused_work WHERE pause_id=?", (pause["id"],)).fetchall()
    task_ids = [row["work_id"] for row in work if row["kind"] == "subtask"]
    plan_ids = [row["work_id"] for row in work if row["kind"] == "plan"]
    deps = set()
    receipt = "已追加本次额度，暂停的后台任务将接着运行。"
    if choice == "grant_once" and (pause["scope"] != "daily" or pause["scope_key"] == local_day()):
        delta = metadata["grant_delta"]
        db.execute("INSERT INTO budget_grants VALUES(?,?,?,?,?,?)",
                   (pause["id"], pause["scope"], pause["scope_key"], delta["tokens"], delta["runs"], delta["steps"]))
    elif choice == "stop":
        receipt = "已停下后续步骤。已经完成的工作、文件和报告都已保留。"
        # Cancel queued descendants as well, including tasks configured to run after a failed dependency.
        queued = db.execute("SELECT * FROM subtasks WHERE status='queued' AND owner='main' AND local_analysis=0").fetchall()
        stopped = set(task_ids)
        if pause["scope"] == "pipeline":
            stopped.update(row["id"] for row in queued
                           if pipeline_for_task(db, row) == canonical_pipeline(db, pause["scope_key"]))
        expanded = True
        while expanded:
            related = {row["id"] for row in queued
                       if stopped.intersection(subtasks._parse_depends_on(row["depends_on_json"]))}
            expanded = bool(related - stopped)
            stopped.update(related)
        task_ids = sorted(stopped)
        plan_ids.extend(row["id"] for row in db.execute(
            "SELECT * FROM continuation_plans WHERE status IN ('pending','triggered') AND completed_at IS NULL",
        ) if stopped.intersection(continuations.plan_task_ids(row)) or (
            pause["scope"] == "pipeline" and
            canonical_pipeline(db, f"chain:{row['root_message_id']}") == canonical_pipeline(db, pause["scope_key"])
        ))
    for plan_id in set(plan_ids):
        plan = db.execute("SELECT * FROM continuation_plans WHERE id=?", (plan_id,)).fetchone()
        if plan is None or plan["completed_at"] is not None:
            continue
        if choice == "grant_once":
            # A pause at evaluation has not consumed a hop. A pause just before
            # delivery has already been triggered.
            db.execute(
                """UPDATE continuation_plans SET status='triggered',updated_at=?,
                   hop_count=hop_count+(triggered_at IS NULL),triggered_at=coalesce(triggered_at,?)
                   WHERE id=? AND status='paused_budget'""", (stamp, stamp, plan_id),
            )
        else:
            db.execute(
                """UPDATE continuation_plans SET status='cancelled',updated_at=?,completed_at=?
                   WHERE id=? AND status IN ('paused_budget','pending','triggered')""", (stamp, stamp, plan_id),
            )
            deps.update(continuations.plan_task_ids(plan))
    for tid in task_ids:
        if choice == "grant_once":
            row = db.execute(
                """UPDATE subtasks SET status='queued',progress=NULL,
                   attempt=attempt+(started_at IS NOT NULL),started_at=NULL,finished_at=NULL WHERE id=?
                   AND status='paused_budget' RETURNING *""", (tid,),
            ).fetchone()
        else:
            row = db.execute(
                """UPDATE subtasks SET status='cancelled',progress=NULL,finished_at=?,error='用户已停止后台任务'
                   WHERE id=? AND status IN ('paused_budget','queued') RETURNING *""", (stamp, tid),
            ).fetchone()
            if row:
                deps.update(subtasks._parse_depends_on(row["depends_on_json"]))
                if row["delivery_mode"] == "inline":
                    subtasks.publish(db, row, "已停止这项后台任务。已有进度和文件已保留。")
                db.execute(
                    """UPDATE subtask_messages SET status='failed',completed_at=?
                       WHERE subtask_id=? AND role='user' AND status IN ('pending','processing')""", (stamp, tid),
                )
        if row:
            subtasks.event(db, row)
    if deps:
        rows = subtasks.dependency_delivery_rows(db, sorted(deps))
        summary = subtasks.dependency_digest(rows, include_error=False)
        if summary:
            receipt += "\n\n" + summary
        subtasks.release_deferred_callbacks(db, sorted(deps))
    card["resolution"].setdefault("summary", receipt.split("\n\n", 1)[0])
    db.execute("DELETE FROM budget_paused_work WHERE pause_id=?", (pause["id"],))
    db.execute("UPDATE messages SET decision=?,reply=reply || ? WHERE id=?",
               (json.dumps(card, ensure_ascii=False), "\n\n" + receipt, mid))
    storage.sync_message_fts(db, mid)
    db.notify("message", mid)
    db.notify_decision(mid)
    return storage.fetch_turn(db, mid)

def reserve_api_call(scope, provider, model, messages, *, pipeline, execution, task=None, adapter=None,
                     checkpoint=None):
    from backend.core.storage import database

    tier = classify_billing_tier(provider, model, adapter=adapter)
    prompt_estimate = estimate(*(json.dumps(message, ensure_ascii=False) for message in messages))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        hit = check(db, tier, pipeline=pipeline, action="call", task=task)
        if hit:
            raise BudgetExceeded(hit, messages if checkpoint is None else checkpoint)
        return record(db, scope, provider, tier, pipeline=pipeline, execution=execution,
                      calls=1, estimated=prompt_estimate), tier, prompt_estimate


def settle_call(reservation, reported, text, *, usage=None):
    from backend.core.storage import database

    entry, tier, prompt_estimate = reservation
    with database() as db:
        reconcile(db, entry, tier, reported, prompt_estimate + estimate(text), usage=usage)

def record_continuation_cli(db, turn, provider, model, usage):
    tier = classify_billing_tier(provider, model)
    if tier != "cli_subscription":
        return
    reported = [usage[key] for key in ("input_tokens", "output_tokens") if key in usage]
    record(db, "continuation", provider, tier, pipeline=turn["_budget_pipeline"],
           execution=turn["_budget_execution"], reported=sum(reported) if reported else None, usage=usage)
