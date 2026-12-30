import asyncio
import json
import logging
import sqlite3
import threading
import time
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from backend.core import (
    config,
    delivery_gate,
    events,
    i18n,
    storage,
    storage_maintenance,
    todos,
)
from backend.core.storage import database, propose_memory
from backend.knowledge import (
    dreaming,
    dreaming_health,
    dreaming_schedule,
    job_runs,
    loose_ends,
    organizer,
    topic_backfill,
    topics,
    watches,
    wiki,
    wiki_archive,
    wiki_engine,
)
from backend.runtime import aux_llm, budget_guard, tool_output

logger = logging.getLogger(__name__)
api = APIRouter(prefix="/api")


class Health(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    date: Date = Field(default_factory=Date.today)
    steps: int | None = Field(None, ge=0, le=1000000, strict=True)
    sleep_hours: float | None = Field(None, ge=0, le=24, strict=True)
    heart_rate: int | None = Field(None, gt=0, le=300, strict=True)


@api.post("/health/apple")
def ingest(body: Health):
    if body.steps is body.sleep_hours is body.heart_rate is None:
        raise HTTPException(422, "请至少提供一项健康指标")
    day = body.date.isoformat()
    with database() as db:
        db.execute(
            """INSERT INTO health(day,steps,sleep_hours,heart_rate) VALUES (?,?,?,?)
        ON CONFLICT(day) DO UPDATE SET steps=coalesce(excluded.steps,steps),
        sleep_hours=coalesce(excluded.sleep_hours,sleep_hours),
        heart_rate=coalesce(excluded.heart_rate,heart_rate)""",
            (day, body.steps, body.sleep_hours, body.heart_rate),
        )
        row = db.execute("SELECT * FROM health WHERE day=?", (day,)).fetchone()
        metrics = [
            ("steps", "步数", "步"),
            ("sleep_hours", "睡眠", "小时"),
            ("heart_rate", "心率", "次/分"),
        ]
        content = "Apple Health · " + "，".join(
            f"{label} {row[key]} {unit}"
            for key, label, unit in metrics
            if row[key] is not None
        )
        db.execute("UPDATE health SET content=? WHERE day=?", (content, day))
        propose_memory(db, "life")
        return {"date": day, "content": content}


ScheduleTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["morning", "dreaming", "weekly_briefing", "weekly_maintenance", "custom_watch"]
    at: ScheduleTime | None = None
    watch: watches.WatchSpec | None = None
    weekday: int | None = Field(default=None, ge=0, le=6, strict=True)

    @model_validator(mode="after")
    def normalize_weekday(self):
        if (self.kind == "custom_watch") != (self.watch is not None):
            raise ValueError("仅自定义盯梢必须提供 watch 配置")
        if self.at is None:
            if self.watch is None or self.watch.schedule_mode != "interval":
                raise ValueError("请提供定时任务的 at")
            self.at = "00:00"  # Parent compatibility; interval timing lives in watch_specs.
        if self.kind in ("weekly_briefing", "weekly_maintenance"):
            if self.weekday is None:
                self.weekday = 6 if self.kind == "weekly_maintenance" else 0
        elif self.weekday is not None:
            raise ValueError("仅周报任务支持设置 weekday")
        return self


class SchedulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at: ScheduleTime | None = None
    enabled: StrictBool | None = None
    watch: watches.WatchSpec | None = None
    weekday: int | None = Field(default=None, ge=0, le=6, strict=True)

    @model_validator(mode="after")
    def require_changes(self):
        changes = self.model_dump(exclude_none=True)
        if not changes or changes.keys() != self.model_fields_set:
            raise ValueError("请提供有效的 at、enabled、weekday 或 watch")
        return self


@api.get("/schedules")
def schedules():
    with database() as db:
        return [watches.show(db, row) if row["kind"] == "custom_watch" else row
                for row in db.execute("SELECT * FROM schedules ORDER BY at,id")]


@api.post("/schedules")
def create(body: Schedule):
    with database() as db:
        if body.watch is not None:
            db.execute("BEGIN IMMEDIATE")
            return watches.create(db, body.at, body.watch)
        try:
            row = db.execute(
                "INSERT INTO schedules(kind,at,weekday) VALUES (?,?,?) RETURNING *",
                (body.kind, body.at, body.weekday),
            ).fetchone()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "该时刻已有同类任务") from None
        if row["kind"] in ("morning", "weekly_briefing"):
            db.notify("briefing")
        return row


@api.patch("/schedules/{sid}")
def update_schedule(sid: int, body: SchedulePatch):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if not existing:
            raise HTTPException(404, i18n.ui_text(db, "schedule.missing"))
        if body.weekday is not None and existing["kind"] not in ("weekly_briefing", "weekly_maintenance"):
            raise HTTPException(422, "仅周报任务支持修改 weekday")
        if existing["kind"] == "custom_watch":
            return watches.update(db, existing, at=body.at, enabled=body.enabled, spec=body.watch)
        if body.watch is not None:
            raise HTTPException(422, "系统定时任务不支持 watch 配置")
        try:
            row = db.execute(
                """UPDATE schedules
                   SET at=coalesce(?,at),
                       enabled=coalesce(?,enabled),
                       weekday=coalesce(?,weekday)
                   WHERE id=? RETURNING *""",
                (body.at, body.enabled, body.weekday, sid),
            ).fetchone()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "该时刻已有同类任务") from None
        if row["kind"] == "dreaming" and (row["at"], row["enabled"]) != (existing["at"], existing["enabled"]):
            db.execute("DELETE FROM settings WHERE key GLOB ?", (f"{dreaming_schedule.RETRY_PREFIX}{sid}:*",))
        if row["kind"] in ("morning", "weekly_briefing"):
            db.notify("briefing")
        return row


@api.delete("/schedules/{sid}")
def delete_schedule(sid: int):
    with database() as db:
        row = db.execute(
            "DELETE FROM schedules WHERE id=? RETURNING kind", (sid,)
        ).fetchone()
        if not row:
            raise HTTPException(404, i18n.ui_text(db, "schedule.missing"))
        if row["kind"] == "dreaming":
            db.execute("DELETE FROM settings WHERE key GLOB ?", (f"{dreaming_schedule.RETRY_PREFIX}{sid}:*",))
        if row["kind"] in ("morning", "weekly_briefing", "custom_watch"):
            # Also refresh open schedule panels on other clients after deleting a watch.
            db.notify("briefing")
        return {"deleted": sid}


def excerpt(text):
    return " ".join(text.split())[:100]


def digest(db, now):
    lang = i18n.output_language(db)
    day = now.date().isoformat()
    since = (now.date() - timedelta(days=1)).isoformat()
    from backend.core import todos as _todos

    tasks = db.execute("""SELECT content, summary FROM tasks JOIN messages ON source_msg_id=id
                        WHERE status='todo' ORDER BY id DESC LIMIT 10""").fetchall()
    lines = [
        f"# {day} · {i18n.t('morning.digest', lang)}",
        "",
        "## " + i18n.t("morning.todos", lang),
    ]
    lines.extend([f"- {_todos.summarize_todo(r[0], r[1]) or excerpt(r[0])}" for r in tasks] or [i18n.t("morning.no_todos", lang)])
    for key, label in storage.labels(db, active=True).items():
        rows = db.execute(
            """SELECT content,reply,archived,id,created_at FROM memory_entries WHERE domain=?
                AND substr(created_at,1,10) BETWEEN ? AND ? ORDER BY created_at DESC,id DESC""",
            (key, since, day),
        ).fetchall()
        notes = list(
            dict.fromkeys(
                excerpt(r["content"])
                if r["id"]
                else f"{r['created_at']} {r['content']}"
                for r in rows
                if r["archived"]
            )
        )
        rows = [r for r in rows if r["id"]]
        if rows:
            lines.extend(
                ["", f"## {label} · " + i18n.t("morning.notes", lang, turns=len(rows), notes=len(notes))]
            )
            lines.extend("- " + note for note in notes[:5])
    return (
        "\n".join(lines)
        + "\n\n## " + i18n.t("morning.today", lang) + "\n"
        + "\n".join("- " + c["text"] for c in dreaming.cards(db, now.date(), now=now))
    )


def morning_events(db, day, digest_text):
    # Untimed reminders use a task/day key. Timed tasks stay in the digest and
    # receive a separate reminder from the due-time scheduler.
    from backend.core import todos as _todos

    tasks = db.execute("""SELECT source_msg_id AS task_id, content, summary, domain
        FROM tasks JOIN messages ON source_msg_id=id
        WHERE status='todo' AND due_at IS NULL ORDER BY id DESC LIMIT 10""").fetchall()
    todo_count = db.execute("SELECT count(*) FROM tasks WHERE status='todo'").fetchone()[0]
    echoes = db.execute("""SELECT id AS echo_id, decision_quote, due_date, space_slug
        FROM decision_echoes WHERE status='pending' AND due_date<=?
        ORDER BY due_date,id LIMIT 10""", (day,)).fetchall()
    return [
        *(("todo.due", {**dict(row), "content": excerpt(row["content"]),
                        "summary": _todos.summarize_todo(row["content"], row["summary"]),
                        "day": day, "due_at": None}) for row in tasks),
        *(("echo.due", {**dict(row), "decision_quote": excerpt(row["decision_quote"])})
          for row in echoes),
        ("briefing.morning", {"day": day, "todo_count": todo_count,
                              "due_echo_count": len(echoes), "digest": digest_text}),
    ]


def _dream(now, at, manual, *, plugin_facts=None, scheduled_start=None, watermarks=None):
    token = aux_llm.surface_failure.set(dreaming_schedule.failure_reason if not manual else None)
    try:
        with budget_guard.dreaming_run() as budget:
            return _dream_with_budget(now, at, manual, budget, plugin_facts, scheduled_start, watermarks)
    finally:
        aux_llm.surface_failure.reset(token)


def _dream_with_budget(now, at, manual, budget, plugin_facts=None, scheduled_start=None, watermarks=None):
    run = job_runs.current()

    def abort_for_scheduling(exc):
        return not manual and dreaming_schedule.failure_reason(exc) in ("retry", "terminal")

    def stage(name, fn, default=None):
        return run.stage(name, fn, default, budget=budget, fail_if=abort_for_scheduling)

    def organize():
        result = topics.backfill_topics(now, days=1, lane="daily", status_window=timedelta(days=1))
        topics.reconcile_open_topics(now=now, window=timedelta(days=1))
        options = config.read_toml_config().get("dreaming")
        if isinstance(options, dict) and options.get("space_discovery") is True:
            dreaming.discover_spaces(briefing_day, now=now)
        with database() as db:
            topics.close_finished_topics(db, now.isoformat(timespec="seconds"))
            state = dreaming.meta()
            if dreaming.learn(db, state):
                dreaming.save(state)
        return result

    with database() as db:
        briefing_day = now.date().isoformat() if manual else dreaming.briefing_day_for(scheduled_start or now, at, db)

    reclassified = stage("topics", organize, {}).get("reclassified", [])
    curation = stage("wiki", lambda: _curate(now, "recent"), {})
    if watermarks is not None:
        with database() as db:
            revision = wiki.revision(db)
        if revision == watermarks["wiki"] + bool(curation and curation.get("merged")):
            watermarks["wiki"] = revision
    conflicts, conflict_data = stage("memory", lambda: dreaming.review_preferences(now, incremental=True)) or ("", [])
    def build():
        with database() as db:
            return dreaming.build_dream_report(
                db, now, review_data={"pending_proposals": list(dreaming.pending_proposals(now=now).values())},
                reclassified=reclassified, verified_lint=[], conflicts_text=conflicts,
                local_only=bool((budget and budget.paused) or run.failures >= 3),
            )

    report = run.stage("report", build, required=True)
    lang = report.get("language", i18n.DEFAULT_LANGUAGE)
    if budget and (budget.paused or budget.cloud_limit_hit):
        report["brief_note"] = " ".join(filter(None, (report.get("brief_note"), "Nightly limit reached; some analysis was skipped." if lang == "en" else budget_guard.PAUSE_NOTICE)))
    elif budget and budget.local_unavailable and not budget.allow_cloud_fallback:
        report["brief_note"] = " ".join(filter(None, (
            report.get("brief_note"), "Local model unavailable; briefing based on existing data." if lang == "en" else "本机模型暂时不可用，已用现有资料生成简报。",
        )))
    summary = report["headline"]
    if reclassified:
        summary += " · " + i18n.t("dream.filed", lang, n=len(reclassified))
    return report, summary, briefing_day, conflict_data, []


def _curate(now, scope):
    token = dreaming.unattended_curation.set(True)
    try:
        with database() as db:
            return dreaming.curate_wiki(db, today=now, scope=scope)
    finally:
        dreaming.unattended_curation.reset(token)


def _weekly_wiki(now):
    audit = wiki_archive.maintain(now)
    curation = _curate(now, "weekly")
    if audit.get("archived") and curation and (curation.get("merged") or curation.get("pruned")):
        # Undo both mutations from the pre-archive snapshot, not just the merge.
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            key = dreaming_schedule.LAST_WIKI_CURATION_KEY
            archive = dreaming_schedule.get(db, key)
            if archive and archive["rollback_sha"] == audit["rollback_sha"]:
                dreaming_schedule.put(db, key, {**archive, "timestamp": max(archive["timestamp"], curation["timestamp"]),
                    "merged": curation["merged"], "pruned": curation["pruned"]})
    wiki_engine.WikiGitRepo().compact()


def _weekly_storage(now, chat_busy):
    try:
        storage_maintenance.maintain(now, rebuild_allowed=lambda db: not dreaming_schedule.busy(db, chat_busy))
    finally:
        dreaming_health.inspect_weekly(now)


def _weekly_maintenance(sid, now, manual, chat_busy):
    run = job_runs.current()
    day = now.date().isoformat()
    if not manual:
        # Claim before doing expensive work; never spin/replay W1-W3 after a W4 failure.
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if not job or not _due(job, now) or dreaming_schedule.busy(db, chat_busy):
                return
            day = dreaming.briefing_day_for(now, job["at"], db)
            db.execute("UPDATE schedules SET last_scheduled_day=? WHERE id=?", (now.date().isoformat(), sid))
    with budget_guard.dreaming_run() as budget:
        run.stage("skills", lambda: dreaming.discover_skills(day, now=now), budget=budget)
        run.stage("preferences", lambda: dreaming.review_preferences(now), budget=budget)
        run.stage("wiki_maintenance", lambda: _weekly_wiki(now))
        run.stage("storage_health", lambda: _weekly_storage(now, chat_busy), required=True, timeout=600)
    with database() as db:
        return dict(db.execute("""UPDATE schedules SET last_run=?,result=NULL,
            last_scheduled_day=CASE WHEN ? THEN last_scheduled_day ELSE ? END WHERE id=? RETURNING *""",
            (now.isoformat(), manual, now.date().isoformat(), sid)).fetchone())


def _due(job, now):
    if not job["enabled"] or job["kind"] == "custom_watch":
        return False
    if job["kind"] in ("weekly_briefing", "weekly_maintenance"):
        target_weekday = job["weekday"] if job["weekday"] is not None else 0
        if now.weekday() != target_weekday:
            return False
    return (
        job["at"] <= now.strftime("%H:%M")
        and job["last_scheduled_day"] != now.date().isoformat()
    )


def _publish_morning_message(db, now, scheduled_day=None, *, plugin_sections=None):
    section, live, stale = delivery_gate.watch_digest(db, scheduled_day or now.date().isoformat(), now=now)
    card = dreaming.morning_message(db, now, plugin_sections=plugin_sections, watch_digest=section)
    message_id = db.execute(
        """INSERT INTO messages(content,reply,created_at,archived,system_record,
                                morning_briefing,scheduled_briefing_day)
           VALUES ('','',?,0,1,?,?)""",
        (
            now.isoformat(timespec="seconds"),
            json.dumps(card, ensure_ascii=False),
            scheduled_day,
        ),
    ).lastrowid
    for card_section in card["sections"]:
        if card_section["kind"] == "loose_ends":
            loose_ends.record_shown(db, card_section["items"], now.date().isoformat())
    if scheduled_day is not None:
        delivery_gate.consume_digest(db, scheduled_day, message_id, now, live, stale)
    db.notify("message", message_id)
    return message_id


def _publish_weekly_message(db, now, *, week_key=None, plugin_sections):
    payload = dreaming.weekly_message(
        db, now, week_key=week_key, plugin_sections=plugin_sections
    )
    message_id = db.execute(
        """INSERT INTO messages(content,reply,created_at,archived,system_record,
                                morning_briefing,scheduled_briefing_day)
           VALUES ('','',?,0,1,?,NULL)""",
        (
            now.isoformat(timespec="seconds"),
            json.dumps(payload, ensure_ascii=False),
        ),
    ).lastrowid
    db.notify("message", message_id)
    return message_id, payload


def run(sid, manual=False, now=None, *, chat_busy=None):
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    slot = None
    with database() as db:
        probe = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if not probe:
            raise HTTPException(404, i18n.ui_text(db, "schedule.missing"))
        is_dream = probe["kind"] == "dreaming"
        is_weekly = probe["kind"] == "weekly_briefing"
        if not manual and is_dream:
            db.execute("BEGIN IMMEDIATE")
            dreaming_schedule.expire(db, now, schedule_id=sid)
            probe = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if not probe or not (slot := dreaming_schedule.due(db, probe, now)):
                return
            if dreaming_schedule.busy(db, chat_busy):
                dreaming_schedule.defer(db, probe, slot, now, "busy")
                return
        elif not manual and not _due(probe, now):
            return
        if not manual and probe["kind"] == "weekly_maintenance" and dreaming_schedule.busy(db, chat_busy):
            return  # Do not consume the slot; the next idle tick can claim it.
        if probe["kind"] == "custom_watch":
            raise HTTPException(422, "盯梢使用独立运行入口")

    maintenance = probe["kind"] == "weekly_maintenance"
    with events.activity("dreaming" if is_dream or maintenance else "briefing", start_work=not manual) as admitted:
        if not admitted:
            if manual:
                raise HTTPException(503, "服务正在更新")
            if slot:
                with database() as db:
                    dreaming_schedule.defer(db, probe, slot, now, "busy")
            return
        if is_dream or maintenance:
            if not _maintenance_lock.acquire(blocking=False):
                if manual:
                    raise HTTPException(409, "Dreaming 正在整理中，请稍候")
                return
            try:
                with job_runs.record(probe["kind"], sid):
                    if maintenance:
                        return _weekly_maintenance(sid, now, manual, chat_busy)
                    return _run(sid, manual, now, probe, is_dream, is_weekly, slot=slot, chat_busy=chat_busy)
            finally:
                _maintenance_lock.release()
        with job_runs.record(probe["kind"], sid):
            return _run(sid, manual, now, probe, is_dream, is_weekly, slot=slot, chat_busy=chat_busy)


def _refresh_card(mid, future):
    sections = future.result()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT morning_briefing FROM messages WHERE id=?", (mid,)).fetchone()
        if not row or not row[0]:
            return
        card = json.loads(row[0])
        card["sections"] = [s for s in card["sections"] if s["kind"] != "plugin_sections"]
        if sections:
            card["sections"].append({"kind": "plugin_sections", "items": sections})
        db.execute("UPDATE messages SET morning_briefing=? WHERE id=?", (json.dumps(card, ensure_ascii=False), mid))
        db.notify("message", mid)
        db.notify("briefing")


def _attach_refresh(mid, late):
    if mid and late:
        late[0].add_done_callback(lambda future: _dispatch(f"digest-{mid}", _refresh_card, mid, future))


def _run(sid, manual, now, probe, is_dream, is_weekly, *, slot=None, chat_busy=None):
    if is_dream and not dreaming.begin_run(
        sid,
        trigger="manual" if manual else "scheduled",
        started_at=now.isoformat(timespec="seconds"),
    ):
        if manual:
            raise HTTPException(409, "Dreaming 正在整理中，请稍候")
        return

    domain_events = []
    message_id = None
    plugin_sections = []
    late = []
    started = time.monotonic()
    run_state = job_runs.current()
    tz_name = getattr(now.tzinfo, "key", None) or now.tzname() or "UTC"
    try:
        if not is_dream:
            run_state.log("digest", "running", started)
        if is_dream:
            schedule_start = slot[0] if slot else None
            scheduled_day = schedule_start.date().isoformat() if slot else None
            with database() as db:
                briefing_day = now.date().isoformat() if manual else dreaming.briefing_day_for(schedule_start, probe["at"], db)
            # Probe the existing consent-filtered provider path once. Only a digest is persisted.
            plugin_facts = run_state.stage("gate", lambda: dreaming._collect_plugin_dreaming_facts_sync(
                now, tz_name, briefing_day,
            ), ())
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                if slot and not _same_dream_slot(db, sid, probe, scheduled_day):
                    dreaming.abort_run()
                    return
                if slot and dreaming_schedule.busy(db, chat_busy):
                    dreaming_schedule.defer(db, probe, slot, now, "busy")
                    run_state.skip_reason = "busy"
                    dreaming.abort_run()
                    return
                watermarks = dreaming_schedule.watermarks(db, plugin_facts)
                if (
                    slot and slot[2] is None and not run_state.failures and not run_state.skipped
                    and watermarks == dreaming_schedule.get(db, dreaming_schedule.WATERMARK_KEY)
                ):
                    dreaming_schedule.close(db, sid, scheduled_day)
                    outcome = dreaming_schedule.outcome(db, "skipped", sid, now)
                    run_state.skip_reason = "no_new_signals"
                else:
                    outcome = None
            if outcome:
                return {"status": "skipped", "reason": "no_new_signals",
                        "dreaming": dreaming.complete_run(outcome)}
            report, summary, briefing_day, conflicts, skills = _dream(
                now, probe["at"], manual, plugin_facts=plugin_facts,
                scheduled_start=schedule_start, watermarks=watermarks,
            )
            result = summary
            report.update(manual=manual, conflict_data=conflicts)
        elif is_weekly:
            week_key = dreaming.previous_completed_week_key(now.date())
            week_key, start_date, end_date = dreaming._iso_week_bounds(week_key)
            plugin_sections = dreaming._collect_plugin_sections_sync(
                late=late,
                now=now,
                period_type="weekly",
                period_key=week_key,
                start_date=start_date,
                end_date=end_date,
                timezone_name=tz_name,
            )
        else:
            day = now.date().isoformat()
            yesterday = (now.date() - timedelta(days=1)).isoformat()
            plugin_sections = dreaming._collect_plugin_sections_sync(
                late=late,
                now=now,
                period_type="daily",
                period_key=day,
                start_date=yesterday,
                end_date=yesterday,
                timezone_name=tz_name,
                base_date=day,
            )
        if not is_dream:
            if late:
                run_state.failures += 1
                run_state.error = "TimeoutError"
            run_state.log("digest", "timeout" if late else "success", started)
        with run_state.publication("report" if is_dream else "publish"), database() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
            if not job:
                raise HTTPException(404, i18n.ui_text(db, "schedule.missing"))
            if slot and not _same_dream_slot(db, sid, probe, scheduled_day):
                dreaming.abort_run()
                return
            if not manual and not is_dream and not _due(job, now):
                return
            if is_dream:
                dreaming.write_report(report)
                dreaming.queue_summary(db, briefing_day, "", {"report_day": report["day"]}, [], [])
                if not run_state.failures and not run_state.skipped:
                    dreaming_schedule.put(db, dreaming_schedule.WATERMARK_KEY, watermarks)
                if slot:
                    db.execute("DELETE FROM settings WHERE key=?", (dreaming_schedule.retry_key(sid, scheduled_day),))
                outcome = dreaming_schedule.outcome(
                    db, "done", sid, now, trigger="manual" if manual else "scheduled",
                )
            elif is_weekly:
                message_id, weekly_payload = _publish_weekly_message(
                    db, now, week_key=week_key, plugin_sections=plugin_sections
                )
                lang = i18n.output_language(db)
                dates = f"{weekly_payload['start_date']} – {weekly_payload['end_date']}"
                span = f" ({dates})" if lang == "en" else f"（{dates}）"
                lines = [
                    f"# {weekly_payload['period_key']} · {i18n.t('weekly.title', lang)}{span}",
                    "",
                    weekly_payload["headline"],
                ]
                published_sections = next((
                    sec["items"] for sec in weekly_payload["sections"]
                    if sec["kind"] == "plugin_sections"
                ), [])
                for sec in published_sections:
                    text = sec.get("summary") or sec.get("subtitle") or ("Updated" if lang == "en" else "已更新")
                    lines.append(f"- {sec['title']}" + (": " if lang == "en" else "：") + text)
                result = "\n".join(lines)
                if events.has_domain_listeners():
                    domain_events = [
                        (
                            "briefing.weekly_ready",
                            {
                                "week": weekly_payload["period_key"],
                                "start_date": weekly_payload["start_date"],
                                "end_date": weekly_payload["end_date"],
                                "headline": weekly_payload["headline"],
                                "plugin_sections_count": len(published_sections),
                            },
                        )
                    ]
            else:
                result = digest(db, now)
                day = now.date().isoformat()
                dreaming.save_daily_briefing_snapshot(db, now)
                if manual:
                    db.execute(
                        """INSERT INTO settings(key,value) VALUES (?,?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                        (storage.MORNING_MANUAL_DAY_KEY, day),
                    )
                if manual or not db.execute(
                    "SELECT 1 FROM messages WHERE scheduled_briefing_day=?", (day,)
                ).fetchone():
                    message_id = _publish_morning_message(
                        db,
                        now,
                        None if manual else day,
                        plugin_sections=plugin_sections,
                    )
                if events.has_domain_listeners():
                    domain_events = morning_events(db, day, result)
            row = db.execute(
                """UPDATE schedules SET result=?,last_run=?,last_scheduled_day=?
                   WHERE id=? RETURNING *""",
                (
                    result,
                    now.isoformat(timespec="seconds"),
                    scheduled_day if slot else now.date().isoformat()
                    if not manual else job["last_scheduled_day"],
                    sid,
                ),
            ).fetchone()
        _attach_refresh(message_id, late)
        data = dict(row)
        if message_id is not None:
            data["message_id"] = message_id
        if is_dream:
            data["dreaming"] = dreaming.complete_run(outcome, last_run=data["last_run"], summary=summary)
            events.publish("topics")
            domain_events.append(("dreaming.report_ready", {
                "day": briefing_day, "summary": summary, "skills_count": len(skills),
                "conflicts_count": len(conflicts),
            }))
        events.publish("briefing")
        for event_type, payload in domain_events:
            events.emit_domain_event(event_type, payload)
        return data
    except Exception as exc:
        if is_dream:
            try:
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    failed_at = now + timedelta(seconds=time.monotonic() - started)
                    if slot and _same_dream_slot(db, sid, probe, scheduled_day):
                        reason = dreaming_schedule.failure_reason(exc)
                        if reason in ("retry", "output") and failed_at < slot[1]:
                            dreaming_schedule.defer(db, probe, slot, failed_at, "retry")
                        else:
                            dreaming_schedule.close(db, sid, scheduled_day)
                    outcome = dreaming_schedule.outcome(
                        db, "error", sid, failed_at, trigger="manual" if manual else "scheduled",
                        error=job_runs.error_class(exc),
                    )
            except sqlite3.Error:
                dreaming.abort_run()
                logger.warning("Dreaming could not persist its last outcome")
            else:
                dreaming.complete_run(outcome)
        raise


def _same_dream_slot(db, sid, probe, day):
    job = db.execute("SELECT at,enabled,last_scheduled_day FROM schedules WHERE id=?", (sid,)).fetchone()
    return bool(job and job["enabled"] and job["at"] == probe["at"] and (job["last_scheduled_day"] or "") < day)


@api.get("/routine-runs")
def recent_runs():
    """Recent stage health without the schedule result or report text."""
    with database() as db:
        db.execute("BEGIN")
        runs = {r["id"]: dict(r, stages=[]) for r in db.execute(
            "SELECT * FROM job_runs ORDER BY id DESC LIMIT 50"
        )}
        for stage in db.execute(
            "SELECT * FROM job_stage_runs WHERE run_id IN (SELECT value FROM json_each(?)) ORDER BY rowid",
            (json.dumps(list(runs)),),
        ):
            runs[stage["run_id"]]["stages"].append(dict(stage))
        return list(runs.values())


@api.get("/schedules/{sid}/runs")
def watch_runs(sid: int):
    with database() as db:
        if not db.execute("SELECT 1 FROM watch_specs WHERE schedule_id=?", (sid,)).fetchone():
            raise HTTPException(404, "盯梢不存在")
        return db.execute("SELECT * FROM watch_runs WHERE schedule_id=? ORDER BY id DESC LIMIT 50", (sid,)).fetchall()


@api.post("/schedules/{sid}/run")
async def run_schedule(sid: int, feed_only: bool = False):
    with database() as db:
        job = db.execute("SELECT kind FROM schedules WHERE id=?", (sid,)).fetchone()
    if job and job["kind"] == "custom_watch" and not feed_only:
        result = await watches.run(sid, manual=True)
        if result is None:
            raise HTTPException(409, "盯梢配置已变更，本次检查中断")
        return result
    return await asyncio.to_thread(run_now, sid, feed_only)


def run_now(sid: int, feed_only: bool = False):
    if not feed_only:
        return run(sid, manual=True)
    with database() as db:
        _require_morning_schedule(db, sid)
    now_local = datetime.now().astimezone()
    day = now_local.date().isoformat()
    yesterday = (now_local.date() - timedelta(days=1)).isoformat()
    tz_name = getattr(now_local.tzinfo, "key", None) or now_local.tzname() or "UTC"
    late = []
    feed_plugins = dreaming._collect_plugin_sections_sync(
        late=late,
        now=now_local,
        persist=False,
        period_type="daily",
        period_key=day,
        start_date=yesterday,
        end_date=yesterday,
        timezone_name=tz_name,
        base_date=day,
    )
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        _require_morning_schedule(db, sid)
        message_id = _publish_morning_message(
            db, now_local, plugin_sections=feed_plugins,
        )
    _attach_refresh(message_id, late)
    return {"message_id": message_id}


def _require_morning_schedule(db, sid):
    job = db.execute("SELECT kind FROM schedules WHERE id=?", (sid,)).fetchone()
    if not job:
        raise HTTPException(404, i18n.ui_text(db, "schedule.missing"))
    if job["kind"] != "morning":
        raise HTTPException(422, "仅晨间简报支持只发到主会话")


def _incremental_topics(now):
    if events.activity_reasons() or not organizer.idle():
        return
    key = "daytime:last-probe"
    with database() as db:
        last = topics.activity_instant(topic_backfill.setting(db, key))
        if last is not None and now - last < timedelta(hours=2):
            return
    if not aux_llm.internal_routes():
        return
    with events.activity("topic_backfill", start_work=True) as admitted:
        if not admitted:
            return
        with topic_backfill.exclusive() as available:
            if not available:
                return
            with database() as db:
                last = topics.activity_instant(topic_backfill.setting(db, key))
                if last is not None and now - last < timedelta(hours=2):
                    return
                counts = topic_backfill.counts(db, days=1, now=now, limit=5)
                lane = "daytime"
                topic_backfill.save_setting(db, key, now.isoformat())
                order = ("domain", "topic", "merged")
                kinds = [kind for kind in order if counts[kind] >= 5]
                if not kinds:
                    return
                last_kind = topic_backfill.setting(db, f"{lane}:last-kind")
                start = order.index(last_kind) + 1 if last_kind in order else 0
                selected = next(kind for kind in order[start:] + order[:start] if kind in kinds)
                topic_backfill.save_setting(db, f"{lane}:last-kind", selected)
            if selected == "merged":
                topics._backfill_merged_turns(now=now, days=1, batch_size=25, max_batches=1, lane=lane)
            else:
                with budget_guard.dreaming_run():
                    if selected == "domain":
                        dreaming.reclassify_unassigned_turns(now=now, days=1, limit=12, lane=lane)
                    else:
                        dreaming.cluster_all_spaces(now=now, days=1, max_batches=1, lane=lane)


_maintenance_lock = threading.Lock()
_workers = set()
_worker_lock = threading.Lock()


def _dispatch(key, fn, *args, **kwargs):
    # One outstanding invocation per schedule, including during catch-up ticks.
    with _worker_lock:
        if key in _workers:
            return
        _workers.add(key)

    def work():
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            logger.warning("Scheduled job failed: %s", job_runs.error_class(exc))
        finally:
            with _worker_lock:
                _workers.discard(key)

    threading.Thread(target=work, name=f"schedule-{key}", daemon=True).start()


def tick(now, *, chat_busy=None):
    with _worker_lock:
        active = tuple(key for key in _workers if type(key) is int)
    with database() as db:
        dreaming_schedule.expire(db, now, active=active)
        jobs = db.execute("SELECT * FROM schedules WHERE kind!='custom_watch' ORDER BY at,id").fetchall()
        due = [job["id"] for job in jobs if (
            dreaming_schedule.due(db, job, now) if job["kind"] == "dreaming" else _due(job, now)
        )]
    for sid in due:
        if chat_busy is None:
            _dispatch(sid, run, sid, now=now)
        else:
            _dispatch(sid, run, sid, now=now, chat_busy=chat_busy)
    _dispatch("topics", _incremental_topics, now)


def publish_minute(now, previous):
    events.publish("quotas")
    with database() as db:
        at = dreaming.briefing_time(db)
    new_day = previous is not None and previous.date() != now.date()
    prior_time = previous.strftime("%H:%M") if previous and not new_day else ""
    crossed = previous is not None and prior_time < at <= now.strftime("%H:%M")
    if crossed or new_day:
        events.publish("briefing")


async def scheduler(*, chat_busy=None):
    await asyncio.to_thread(job_runs.recover)
    previous = None
    while True:
        now = datetime.now().astimezone()
        minute = now.replace(second=0, microsecond=0)
        try:
            if minute != previous:
                await asyncio.to_thread(publish_minute, minute, previous)
                previous = minute
            if chat_busy is None:
                await asyncio.to_thread(tick, now)
            else:
                await asyncio.to_thread(tick, now, chat_busy=chat_busy)
        except Exception:
            logger.exception("读取定时任务失败")
        await asyncio.sleep(30)


def clean_completed_todos(today: Date):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        todos.purge_completed(db, today)
        now = datetime.now().astimezone()
        delivery_gate.prune(db, now)
        watches.prune(db, now)


async def todo_scheduler():
    last_cleanup = None
    last_artifact_cleanup = None
    while True:
        now = datetime.now()
        with events.activity("todo_scheduler", start_work=True) as admitted:
            if admitted:
                try:
                    await asyncio.to_thread(todos.dispatch_due, now)
                except Exception:
                    logger.exception("待办提醒检查失败")
                if now.date() != last_cleanup:
                    try:
                        await asyncio.to_thread(clean_completed_todos, now.date())
                        last_cleanup = now.date()
                    except Exception:
                        logger.exception("已完成待办清理失败")
                hour = now.replace(minute=0, second=0, microsecond=0)
                if hour != last_artifact_cleanup:
                    try:
                        await asyncio.to_thread(tool_output.purge_artifacts)
                        last_artifact_cleanup = hour
                    except OSError:
                        logger.warning("工具结果清理失败")
        await asyncio.sleep(todos.POLL_SECONDS)
