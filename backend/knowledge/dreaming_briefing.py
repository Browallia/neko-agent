"""Morning and weekly briefing snapshots, history and plugin highlights."""

import asyncio
import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from datetime import date as _date
from time import monotonic
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.core import events, fs_security, i18n, storage
from backend.knowledge import (
    dreaming_schedule,
    echoes,
    loose_ends,
    memory_conflicts,
    skill_discovery,
    space_discovery,
    topics,
    wiki_engine,
)
from backend.knowledge.dreaming_report import (
    _active_report_topics as _active_report_topics,
)
from backend.knowledge.dreaming_report import (
    _daily_topic_activity as _daily_topic_activity,
)
from backend.knowledge.dreaming_report import _report_headline as _report_headline
from backend.knowledge.dreaming_report import _report_text as _report_text
from backend.knowledge.dreaming_report import (
    attach_topic_followups as attach_topic_followups,
)
from backend.knowledge.dreaming_report import report_highlights as report_highlights
from backend.plugins.digest_bus import (
    DigestAggregator,
    is_current_period,
)
from backend.plugins.digest_bus import (
    previous_completed_week_key as previous_completed_week_key,
)
from backend.plugins.models import BRIEFING_TIMEOUT
from backend.plugins.sdk import DigestRequest

logger = logging.getLogger(__name__)
api = APIRouter()

DEFAULT_BRIEFING_AT = "09:00"


def briefing_time(db):
    return db.execute(
        "SELECT min(at) FROM schedules WHERE kind='morning' AND enabled=1"
    ).fetchone()[0] or DEFAULT_BRIEFING_AT


def briefing_day_for(now, at, db):
    # Late catch-up of an overnight job still belongs to this morning.
    return (now.date() + timedelta(days=int(at > briefing_time(db)))).isoformat()


def _briefing_ready(db, now, scheduled_at):
    if now.strftime("%H:%M") >= scheduled_at:
        return True
    return db.execute(
        "SELECT 1 FROM settings WHERE key=? AND value=?",
        (storage.MORNING_MANUAL_DAY_KEY, now.date().isoformat()),
    ).fetchone() is not None


def queue_summary(db, day, summary, highlights, conflicts, discovered_skills):
    db.execute(
        """INSERT INTO dream_briefings(day,summary,conflicts,skills,highlights_json) VALUES (?,?,?,?,?)
           ON CONFLICT(day) DO UPDATE SET summary=excluded.summary, highlights_json=excluded.highlights_json,
             conflicts=excluded.conflicts,
             skills=CASE WHEN excluded.skills='[]' THEN dream_briefings.skills
                         ELSE json_insert(dream_briefings.skills,'$[#]',json_extract(excluded.skills,'$[0]')) END""",
        (
            day,
            summary,
            json.dumps(conflicts),
            json.dumps([discovered_skills] if discovered_skills else []),
            json.dumps(highlights, ensure_ascii=False),
        ),
    )


def hub_cards(db, now, *, ready=None):
    from backend.knowledge.dreaming import (
        cards,
        meta,
        pending_proposals,
    )

    if ready is None:
        ready = _briefing_ready(db, now, briefing_time(db))
    result = cards(db, now.date(), all_proposals=True, now=now)
    state = meta()
    spaces = storage.spaces(db, False)
    day = now.date().isoformat()
    result.extend(
        {**p, "kind": "proposal", "proposal_kind": "space"}
        for p in pending_proposals(state, now).values()
        if p.get("kind") == "space"
        and (
            (p.get("briefing_day") or "") < day
            or (p["briefing_day"] == day and ready)
        )
        and not space_discovery.duplicates(p["name"], p["keywords"], spaces)
    )
    row = db.execute(
        "SELECT * FROM dream_briefings WHERE day=?", (now.date().isoformat(),)
    ).fetchone()
    if not row:
        return result

    highlights = json.loads(row["highlights_json"])
    if ref := highlights.get("report_day"):
        try:
            report_day = date.fromisoformat(ref)
            path = storage.MEM / "dreams" / f"{report_day}.json"
            if fs_security.is_symlink_or_reparse(path.parent) or not path.is_file():
                return result
            with os.fdopen(fs_security.open_regular_nofollow(path, os.O_RDONLY), encoding="utf8") as file:
                report = json.load(file)
            if not isinstance(report, dict) or report["day"] != ref or not isinstance(report["headline"], str):
                return result
            highlights = report_highlights(report, report.get("manual", False))
            if not isinstance(highlights["language"], str) or not isinstance(highlights["stats"], dict):
                return result
            if not all(isinstance(highlights["stats"].get(k), int) for k in ("active_topics", "open_todos")):
                return result
            if any(type(t["topic_id"]) is not int or not all(isinstance(t[k], str) for k in
                   ("title", "space_slug", "space_name", "status")) for t in highlights["top_topics"]):
                return result
            row = dict(row, summary=report["headline"], conflicts=json.dumps(report.get("conflict_data", [])))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return result
    if not ready and not highlights.get("manual"):
        return result
    lang = highlights.get("language", i18n.DEFAULT_LANGUAGE)
    parts = ["Dreaming", row["summary"]]
    summary = {
        "kind": "dreaming",
        "id": "dream-" + row["day"],
        "day": highlights.get("day", row["day"]),
        "headline": highlights.get("headline", row["summary"]),
        "top_topics": highlights.get("top_topics", []),
        "stats": highlights.get(
            "stats",
            {
                "active_topics": 0,
                "open_todos": 0,
                "reclassified_turns": 0,
                "proposals": 0,
            },
        ),
        "conflicts_text": "",
    }
    active = _daily_topic_activity(db, now) if ref else _active_report_topics(db, now)
    summary["top_topics"] = [
        item for item in summary["top_topics"]
        if (item.get("topic_id"), item.get("space_slug")) in active
    ]
    if len(summary["top_topics"]) != len(highlights.get("top_topics", [])):
        summary["stats"] = {**summary["stats"], "active_topics": len(active)}
        summary["headline"] = _report_headline({
            "topics": summary["top_topics"], "stats": summary["stats"], "language": lang,
        })
        parts[1] = summary["headline"]
    locale = i18n.ui_locale(db)
    if conflicts := memory_conflicts.briefing_items(json.loads(row["conflicts"]), summary["day"], state, locale):
        summary["memory_conflicts"] = conflicts
        summary["conflicts_text"] = memory_conflicts.report_summary({item["kind"] for item in conflicts}, locale)
    ids = {key for batch in json.loads(row["skills"]) for key in batch}
    pending = [
        {**p, **skill_discovery.skill_preview(p)}
        for p in pending_proposals(state, now).values()
        if p.get("kind") == "skill"
        and (p["id"] in ids or p.get("briefing_day") == row["day"])
    ]
    if pending:
        parts.append(f"Skills identified: {len(pending)}" if lang == "en" else f"Skill 提炼 {len(pending)} 项")
        summary["skills"] = pending
    summary.setdefault("skills", [])
    summary["text"] = " · ".join(parts)
    return [summary, *result]


def _latest_wiki_curation(db, state):
    curation = state.get("last_wiki_curation")
    curation = curation if isinstance(curation, dict) else {}
    archive = dreaming_schedule.get(db, dreaming_schedule.LAST_WIKI_CURATION_KEY) or {}
    if archive.get("timestamp", "") < curation.get("timestamp", ""):
        return curation
    return archive or curation


def _morning_wiki_data(db, now, *, limit: int = 5):
    """Return recent updated wiki pages (within 24h) and latest Dreaming wiki curation summary."""
    from backend.knowledge.dreaming import meta

    end = now.astimezone(UTC)
    start = end - timedelta(hours=24)
    rows = db.execute(
        """SELECT w.id, w.title, w.space_slug, p.name AS space_name,
                  w.source, w.updated_at, w.timeline_json, w.review_after, w.as_of, w.conflict_note
           FROM wiki_pages w
           JOIN spaces p ON p.slug = w.space_slug
           WHERE p.archived = 0 AND julianday(w.updated_at) BETWEEN julianday(?) AND julianday(?)
           ORDER BY julianday(w.updated_at) DESC, w.id DESC LIMIT ?""", (start.isoformat(), end.isoformat(), limit)
    )
    recent = []
    for row in rows:
        stamp = topics.activity_instant(row["updated_at"] or "")
        updated = stamp is not None and start <= stamp <= end
        due = wiki_engine.wiki_review_due(row["review_after"], now.date())
        if not updated:
            continue
        delta = next(
            (entry["delta"] for entry in reversed(json.loads(row["timeline_json"] or "[]"))
             if isinstance(entry, dict) and isinstance(entry.get("delta"), str) and entry["delta"].strip()),
            "",
        ) if updated else ""
        delta = re.sub(r"^\s*\d{4}-\d{2}-\d{2}(?:\s+|[：:]\s*)", "", delta)
        delta = re.sub(r"\s*[（(][a-z0-9/_-]+[,，]\s*[0-9a-f]{7,40}[）)]", "", delta, flags=re.IGNORECASE)
        item = {
            "id": row["id"],
            "title": row["title"],
            "evolution_delta": _report_text(delta, 120),
            "space_slug": row["space_slug"],
            "space_name": row["space_name"],
            "source": row["source"] or "manual",
            "updated_at": row["updated_at"] or "",
            "as_of": row["as_of"] or "",
            "review_after": row["review_after"] if due else "",
            "conflict_note": _report_text(row["conflict_note"] or "", 120),
        }
        if updated:
            recent.append(item)

    items = {item["id"]: item for item in recent[:limit]}

    curation = None
    last = _latest_wiki_curation(db, meta())
    if last and not last.get("rolled_back"):
        merged = last.get("merged") if isinstance(last.get("merged"), list) else []
        pruned = last.get("pruned") if isinstance(last.get("pruned"), list) else []
        archived = last.get("archived", 0)
        if merged or pruned or archived:
            curation_stamp = topics.activity_instant(last.get("timestamp") or "")
            day_ok = last.get("date") in {
                now.date().isoformat(),
                (now.date() - timedelta(days=1)).isoformat(),
            }
            if (curation_stamp and start <= curation_stamp <= end) or day_ok:
                curation = {
                    "date": last.get("date") or now.date().isoformat(),
                    "timestamp": last.get("timestamp") or "",
                    "rollback_sha": last.get("rollback_sha"),
                    "merged_count": len(merged),
                    "pruned_count": len(pruned),
                    "archived_count": archived,
                    "merged": [
                        {
                            "source_title": m.get("source_title", ""),
                            "target_id": m.get("target_id"),
                            "target_title": m.get("target_title", ""),
                            "reason": m.get("reason", ""),
                        }
                        for m in merged[:5]
                        if isinstance(m, dict)
                    ],
                    "pruned": [
                        {
                            "title": pr.get("title", ""),
                            "reason": pr.get("reason", ""),
                        }
                        for pr in pruned[:5]
                        if isinstance(pr, dict)
                    ],
                }
    return list(items.values()), curation


def morning_sections(db, now):
    today = now.date()
    day = today.isoformat()
    from backend.core import todos as _todos

    todo_rows = db.execute(
        """SELECT m.id,m.content,t.due_at,m.domain,t.summary,
                  m.quoted_text,st.title AS topic_title
           FROM tasks t
           JOIN messages m ON m.id=t.source_msg_id
           LEFT JOIN space_topics st ON st.id=m.topic_id
           WHERE t.status='todo' AND (t.due_at IS NULL OR substr(t.due_at,1,10)<=?)
           ORDER BY t.due_at IS NULL,t.due_at,m.id DESC""",
        (day,),
    ).fetchall()
    active = _daily_topic_activity(db, now)
    recent = []
    if active:
        recent = [
            dict(
                row,
                summary=_report_text(row["progress"], 90)
                or _report_text(row["summary"], 120),
            )
            for row in db.execute(
                """SELECT t.id AS topic_id,t.space_slug,p.name AS space_label,
                          t.title,t.summary,t.progress,t.status,t.wait_state,t.wait_note
                   FROM space_topics t JOIN spaces p ON p.slug=t.space_slug
                   WHERE t.status!='archived' AND p.archived=0 AND (
                       (SELECT count(*) FROM messages m WHERE m.topic_id=t.id AND NOT m.system_record
                          AND m.callback_subtask_id IS NULL AND m.content NOT LIKE '【自动续跑%') >= 2
                       OR EXISTS (SELECT 1 FROM messages m JOIN tasks a ON a.source_msg_id=m.id WHERE m.topic_id=t.id)
                       OR EXISTS (SELECT 1 FROM messages m JOIN subtasks s ON m.id=coalesce(s.anchor_message_id,s.message_id)
                                  WHERE m.topic_id=t.id))"""
            )
            if (row["topic_id"], row["space_slug"]) in active
        ]
        recent.sort(
            key=lambda item: (
                active[item["topic_id"], item["space_slug"]],
                item["topic_id"],
            ),
            reverse=True,
        )
        for item in recent:
            del item["progress"]
            item["last_activity_at"] = active[item["topic_id"], item["space_slug"]].isoformat()
        attach_topic_followups(db, recent[:3], now)
    due = [
        {key: row[key] for key in ("id", "decision_quote", "due_date", "space_slug")}
        for row in echoes.items(db, "due", today)
    ]
    wiki_items, wiki_curation = _morning_wiki_data(db, now)
    titles = {(w["space_slug"], w["title"].strip().casefold()) for w in wiki_items}
    recent = [t for t in recent if (t["space_slug"], t["title"].strip().casefold()) not in titles][:5-len(wiki_items)]
    todo_items = []
    for row in todo_rows:
        item = {
            "id": row["id"],
            "content": row["content"],
            "summary": _todos.summarize_todo(
                row["content"],
                row["summary"],
                context_hint=row["topic_title"] or row["quoted_text"],
            ),
            "due_at": row["due_at"],
            "domain": row["domain"],
            "done": False,
        }
        todo_items.append(item)
    return {
        "todos": todo_items,
        "topics": recent,
        "loose_ends": loose_ends.morning_items(db, now, recent[:3]),
        "echoes": due,
        "wiki": wiki_items,
        "wiki_curation": wiki_curation,
    }, len(recent)


def morning_briefing(db, now, scheduled_at, ready, legacy_cards):
    today = now.date()
    day = today.isoformat()
    sections, active_count = morning_sections(db, now)
    yesterday = (today - timedelta(days=1)).isoformat()
    turns = db.execute(
        """SELECT count(*) FROM messages WHERE callback_subtask_id IS NULL
           AND morning_briefing IS NULL AND capture_source!='drop' AND created_at>=? AND created_at<?""",
        (yesterday, day),
    ).fetchone()[0]
    summary = next((card for card in legacy_cards if card["kind"] == "dreaming"), {})
    todo_count = len(sections["todos"])
    echo_count = len(sections["echoes"])
    lang = i18n.output_language(db)
    counts = [
        i18n.t(key, lang, n=count)
        for count, key in (
            (todo_count, "morning.todo_count"),
            (active_count, "morning.topics"),
            (echo_count, "morning.echoes"),
        ) if count
    ]
    payload = {
        "date": day,
        "scheduled_at": scheduled_at,
        "ready": ready,
        "title": i18n.t("morning.title", lang),
        "headline": summary.get("headline")
        or " · ".join(counts)
        or i18n.t("morning.empty", lang),
        "todos": sections["todos"],
        "topics": sections["topics"],
        "echoes": sections["echoes"],
        "stats": {
            "yesterday_turns": turns,
            "open_todos": todo_count,
            "active_topics": active_count,
        },
    }
    if conflicts := summary.get("memory_conflicts"):
        payload["memory_conflicts"] = conflicts
    if sections["loose_ends"]:
        payload["loose_ends"] = sections["loose_ends"]
    if sections.get("wiki") or sections.get("wiki_curation"):
        payload["wiki"] = sections["wiki"]
        if sections.get("wiki_curation"):
            payload["wiki_curation"] = sections["wiki_curation"]
    return payload


def _iso_week_bounds(week_key: str) -> tuple[str, str, str]:
    match = re.fullmatch(r"(\d{4})-W(\d{2})", week_key)
    if not match:
        raise HTTPException(422, "无效的周标识，格式须为 YYYY-Www")
    year, week_num = int(match.group(1)), int(match.group(2))
    try:
        monday = date.fromisocalendar(year, week_num, 1)
    except ValueError:
        raise HTTPException(422, "无效的 ISO 周编号") from None
    sunday = monday + timedelta(days=6)
    return f"{year:04d}-W{week_num:02d}", monday.isoformat(), sunday.isoformat()


def _offline_briefing_sections(request, now, *, cached=True):
    bus = DigestAggregator({})
    cards = (
        bus.cached(request.scope, request.period_key, current=False) if cached else []
    )
    for card in cards:
        card["freshness"] = "cached"
        card["data_as_of"] = card.get("data_as_of") or card.get("generated_at", "")
    with storage.database() as db:
        return bus.merge(
            db,
            request.scope,
            cards,
            is_current_period=is_current_period(
                request.scope,
                request.period_key,
                now.date(),
            ),
        )


def _collect_plugin_sections_sync(
    *,
    now,
    period_type,
    period_key,
    start_date,
    end_date,
    timezone_name,
    base_date=None,
    persist=True,
    late=None,
):
    from backend.plugins import manager as plugin_manager

    request = DigestRequest(
        period_type, period_key, start_date, end_date, timezone_name
    )
    host = plugin_manager.host()
    if not host:
        return _offline_briefing_sections(request, now, cached=persist)
    progress = []
    deadline = monotonic() + BRIEFING_TIMEOUT
    future = None
    try:
        future = asyncio.run_coroutine_threadsafe(
            host.digest_bus.scheduled_sections(request, now, base_date, persist, progress, deadline), host.loop
        )
        return future.result(timeout=max(0, deadline - monotonic()))
    except TimeoutError:
        if late is not None and future is not None and not future.done():
            late.append(future)
        elif future and future.done() and not future.cancelled() and not future.exception():
            return future.result()
        return progress.copy()
    except Exception:
        logger.warning("同步收集插件摘要失败")
        return _offline_briefing_sections(request, now, cached=persist)


async def _briefing_plugin_sections(
    now,
    *,
    period_type,
    period_key,
    start_date,
    end_date,
    timezone_name,
    base_date=None,
    force_refresh=False,
    plugin_id=None,
):
    from backend.plugins import manager as plugin_manager

    request = DigestRequest(
        period_type,
        period_key,
        start_date,
        end_date,
        timezone_name,
        force_refresh=force_refresh,
    )
    host = plugin_manager.host()
    if not host:
        return _offline_briefing_sections(request, now)
    return await host.digest_bus.briefing_sections(
        request,
        now=now,
        base_date=base_date,
        plugin_ids={plugin_id} if plugin_id else None,
    )


def build_weekly_core(db, week_key: str, start_date: str, end_date: str) -> dict:
    next_day = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    turns_count = db.execute(
        """SELECT count(*) FROM messages
           WHERE callback_subtask_id IS NULL AND morning_briefing IS NULL
             AND created_at>=? AND created_at<?""",
        (start_date, next_day),
    ).fetchone()[0]
    done_todos = db.execute(
        """SELECT count(*) FROM tasks
           WHERE status='done' AND completed_at IS NOT NULL
             AND substr(completed_at, 1, 10) BETWEEN ? AND ?""",
        (start_date, end_date),
    ).fetchone()[0]
    open_todos = db.execute(
        "SELECT count(*) FROM tasks WHERE status='todo'"
    ).fetchone()[0]
    wiki_rows = db.execute(
        """SELECT id, title, space_slug, summary, updated_at FROM wiki_pages
           WHERE substr(updated_at, 1, 10) BETWEEN ? AND ?
           ORDER BY updated_at DESC LIMIT 8""",
        (start_date, end_date),
    ).fetchall()
    space_names = {
        row["slug"]: row["name"] for row in storage.spaces(db, True)
    }
    wiki_items = [
        {
            "id": row["id"],
            "title": row["title"],
            "summary": row["summary"] or "",
            "space_slug": row["space_slug"],
            "space_name": space_names.get(row["space_slug"], row["space_slug"]),
            "updated_at": row["updated_at"],
        }
        for row in wiki_rows
    ]
    topic_rows = db.execute(
        """SELECT id, space_slug, title, summary FROM space_topics
           WHERE substr(last_activity_at, 1, 10) BETWEEN ? AND ?
           ORDER BY last_activity_at DESC LIMIT 5""",
        (start_date, end_date),
    ).fetchall()
    topic_items = [
        {
            "topic_id": row["id"],
            "space_slug": row["space_slug"],
            "space_label": space_names.get(row["space_slug"], row["space_slug"]),
            "title": row["title"],
            "summary": row["summary"] or "",
        }
        for row in topic_rows
    ]
    lang = i18n.output_language(db)
    parts = [
        i18n.t(key, lang, n=count)
        for count, key in (
            (turns_count, "weekly.turns"),
            (done_todos, "weekly.done"),
            (len(topic_items), "weekly.topics"),
            (len(wiki_items), "weekly.wiki"),
        ) if count
    ]
    return {
        "period_type": "weekly",
        "period_key": week_key,
        "date": end_date,
        "start_date": start_date,
        "end_date": end_date,
        "title": f"{i18n.t('weekly.title', lang)} · {week_key}",
        "headline": " · ".join(parts) or i18n.t("weekly.empty", lang),
        "topics": topic_items,
        "wiki": wiki_items,
        "stats": {
            "turns": turns_count,
            "done_todos": done_todos,
            "open_todos": open_todos,
            "active_topics": len(topic_items),
            "wiki_updates": len(wiki_items),
        },
    }


def save_daily_briefing_snapshot(db, now):
    day = now.date().isoformat()
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    scheduled_at = briefing_time(db)
    legacy_cards = hub_cards(db, now, ready=True)
    core = morning_briefing(db, now, scheduled_at, True, legacy_cards)
    now_iso = now.isoformat(timespec="seconds")
    storage.upsert_briefing_snapshot(
        db, "daily", day, yesterday, yesterday, core, now_iso
    )


def save_weekly_briefing_snapshot(
    db, now, *, week_key: str | None = None,
) -> dict:
    resolved_key = week_key or previous_completed_week_key(now.date())
    resolved_key, start_date, end_date = _iso_week_bounds(resolved_key)
    core = build_weekly_core(db, resolved_key, start_date, end_date)
    now_iso = now.isoformat(timespec="seconds")
    storage.upsert_briefing_snapshot(
        db, "weekly", resolved_key, start_date, end_date, core, now_iso
    )
    return core


def morning_message(db, now, *, plugin_sections: list[dict] | None = None, watch_digest=None):
    """Build the snapshot for the main feed using the existing briefing queries."""
    day = now.date().isoformat()
    items, _ = morning_sections(db, now)
    available = hub_cards(db, now, ready=True)
    proposals = {}
    for card in available:
        for proposal in ([card] if card["kind"] == "proposal" else card.get("skills", [])):
            kind = proposal.get("proposal_kind", proposal["kind"])
            item = {"id": proposal["id"], "kind": kind, "text": proposal.get("text") or ""}
            if kind == "skill":
                item["title"] = proposal.get("title") or proposal.get("slug") or ""
                item["text"] = proposal.get("trigger") or item["text"]
            proposals.setdefault(item["id"], item)
    sections = [
        {"kind": kind, "items": items[kind]}
        for kind in ("todos", "loose_ends", "topics", "echoes")
        if items.get(kind)
    ]
    if conflicts := next((card.get("memory_conflicts") for card in available if card["kind"] == "dreaming"), None):
        sections.append({"kind": "memory_conflicts", "items": conflicts})
    wiki_items = items.get("wiki") or []
    wiki_curation = items.get("wiki_curation")
    if wiki_items or wiki_curation:
        wiki_section = {"kind": "wiki", "items": wiki_items}
        if wiki_curation:
            wiki_section["curation"] = wiki_curation
        sections.append(wiki_section)
    if proposals:
        sections.append({"kind": "proposals", "count": len(proposals), "items": list(proposals.values())})
    if plugin_sections:
        sections.append({"kind": "plugin_sections", "items": plugin_sections})
    if watch_digest:
        sections.append(watch_digest)
    return {"date": day, "layout_version": 2, "sections": sections}


def reconcile_briefing_proposals(sections):
    from backend.knowledge.dreaming import pending_proposals

    now = datetime.now().astimezone()
    pending_ids = pending_proposals(now=now)
    for section in sections:
        section["items"] = [
            item for item in section["items"]
            if isinstance(item, dict)
            and all(isinstance(item.get(key), str) for key in ("id", "kind", "text"))
            and (item.get("title") is None or isinstance(item["title"], str))
            and item["id"] in pending_ids
        ]
        section["items"] = list({p["id"]: p for p in section["items"]}.values())
        section["count"] = len(section["items"])


def weekly_message(db, now, *, week_key: str | None = None, plugin_sections: list[dict]):
    core = save_weekly_briefing_snapshot(db, now, week_key=week_key)
    sections = []
    if core.get("topics"):
        sections.append({"kind": "topics", "items": core["topics"]})
    if core.get("wiki"):
        sections.append({"kind": "wiki", "items": core["wiki"]})
    if plugin_sections:
        sections.append({"kind": "plugin_sections", "items": plugin_sections})
    return {
        "date": now.date().isoformat(),
        "period_type": "weekly",
        "period_key": core["period_key"],
        "start_date": core["start_date"],
        "end_date": core["end_date"],
        "headline": core["headline"],
        "sections": sections,
    }


class BriefingRefreshBody(BaseModel):
    period_type: Literal["daily", "weekly"] = "daily"
    period_key: str | None = None
    date: str | None = None
    week: str | None = None
    plugin_id: str | None = None


@api.get("/briefing")
async def briefing(date: str | None = None):
    from backend.knowledge.dreaming import status

    requested_day = date
    now = datetime.now().astimezone()
    today_iso = now.date().isoformat()
    tz_name = getattr(now.tzinfo, "key", None) or now.tzname() or "UTC"

    if requested_day is not None:
        try:
            target_day_obj = _date.fromisoformat(requested_day)
        except ValueError:
            raise HTTPException(422, "无效的日期格式，须为 YYYY-MM-DD") from None
        target_day = target_day_obj.isoformat()
    else:
        target_day = today_iso
        target_day_obj = now.date()

    is_today = target_day == today_iso

    with storage.database() as db:
        db.execute("BEGIN")
        scheduled_at = briefing_time(db)
        morning_enabled = (
            db.execute(
                "SELECT 1 FROM schedules WHERE kind='morning' AND enabled=1 LIMIT 1"
            ).fetchone()
            is not None
        )
        weekly_enabled = (
            db.execute(
                "SELECT 1 FROM schedules WHERE kind='weekly_briefing' AND enabled=1 LIMIT 1"
            ).fetchone()
            is not None
        )
        dream_status = status(db)
        snapshot = storage.get_briefing_snapshot(db, "daily", target_day)
        if is_today:
            ready = _briefing_ready(db, now, scheduled_at)
            legacy_cards = hub_cards(db, now, ready=ready)
            core = morning_briefing(db, now, scheduled_at, ready, legacy_cards)
        else:
            legacy_cards = []
            if snapshot:
                core = snapshot["core"]
                topics.reconcile_briefing_topics(
                    db, core.get("topics", []), now=now, snapshot_at=snapshot["updated_at"],
                )
                if items := core.pop("memory_conflicts", None):
                    active = memory_conflicts.reconcile_items(
                        items, live=memory_conflicts.ConflictState(), lang=i18n.ui_locale(db),
                    )
                    if active:
                        core["memory_conflicts"] = active
                if isinstance(items := core.pop("loose_ends", None), list):
                    section = {"items": items}
                    loose_ends.hydrate(db, [section])
                    if section["items"]:
                        core["loose_ends"] = section["items"]
            else:
                yesterday = (target_day_obj - timedelta(days=1)).isoformat()
                core = {
                    "date": target_day,
                    "scheduled_at": scheduled_at,
                    "ready": True,
                    "title": f"{target_day} · 历史简报",
                    "headline": "当日暂无宿主早报快照",
                    "todos": [],
                    "topics": [],
                    "echoes": [],
                    "stats": {
                        "yesterday_turns": 0,
                        "open_todos": 0,
                        "active_topics": 0,
                    },
                    "has_snapshot": False,
                    "target_date": yesterday,
                }

    yesterday = (target_day_obj - timedelta(days=1)).isoformat()
    plugin_sections = await _briefing_plugin_sections(
        now, period_type="daily", period_key=target_day,
        start_date=yesterday,
        end_date=yesterday,
        timezone_name=tz_name,
        base_date=target_day,
    )
    core_with_plugins = dict(core)
    if plugin_sections:
        core_with_plugins["plugin_sections"] = plugin_sections
    return {
        "date": target_day,
        "is_today": is_today,
        "has_snapshot": bool(is_today or snapshot),
        "period_type": "daily",
        "period_key": target_day,
        "cards": legacy_cards,
        "dreaming": dream_status,
        "morning_enabled": morning_enabled,
        "weekly_enabled": weekly_enabled,
        "morning_briefing": core_with_plugins,
        "plugin_sections": plugin_sections,
    }


@api.get("/briefing/calendar")
def briefing_calendar(month: str | None = None):
    now = datetime.now().astimezone()
    if month is not None:
        if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month):
            raise HTTPException(422, "无效的月份格式，须为 YYYY-MM")
        prefix = month
    else:
        prefix = now.date().isoformat()[:7]

    days: dict[str, dict] = {}

    def mark(day_str: str, key: str):
        if not isinstance(day_str, str) or not day_str.startswith(prefix):
            return
        entry = days.setdefault(
            day_str,
            {"date": day_str, "has_snapshot": False, "has_plugin": False, "has_dream": False},
        )
        entry[key] = True

    with storage.database() as db:
        for row in db.execute(
            """SELECT period_key FROM briefing_snapshots
               WHERE period_type='daily' AND period_key LIKE ?""",
            (f"{prefix}%",),
        ):
            mark(row["period_key"], "has_snapshot")
        for row in db.execute(
            """SELECT DISTINCT period_key FROM plugin_briefing_sections
               WHERE period_type='daily' AND period_key LIKE ?""",
            (f"{prefix}%",),
        ):
            mark(row["period_key"], "has_plugin")
        for row in db.execute(
            "SELECT day FROM dream_briefings WHERE day LIKE ?",
            (f"{prefix}%",),
        ):
            mark(row["day"], "has_dream")
        for row in db.execute(
            """SELECT DISTINCT substr(created_at, 1, 10) AS day FROM messages
               WHERE morning_briefing IS NOT NULL AND created_at LIKE ?""",
            (f"{prefix}%",),
        ):
            mark(row["day"], "has_snapshot")
        weekly_keys = [
            row["period_key"]
            for row in db.execute(
                """SELECT period_key FROM briefing_snapshots
                   WHERE period_type='weekly'
                   ORDER BY period_key DESC LIMIT 24"""
            )
        ]

    # Also include dream JSON files on disk
    dreams_dir = storage.MEM / "dreams"
    if dreams_dir.is_dir() and not fs_security.is_symlink_or_reparse(dreams_dir):
        for file_path in dreams_dir.glob(f"{prefix}-*.json"):
            mark(file_path.stem, "has_dream")

    ordered_days = sorted(days.values(), key=lambda d: d["date"], reverse=True)
    return {
        "month": prefix,
        "today": now.date().isoformat(),
        "dates": [item["date"] for item in ordered_days],
        "days": ordered_days,
        "weeks": weekly_keys,
    }


@api.get("/briefing/weekly")
async def briefing_weekly(week: str | None = None):
    now = datetime.now().astimezone()
    tz_name = getattr(now.tzinfo, "key", None) or now.tzname() or "UTC"
    target_week = week or previous_completed_week_key(now.date())
    week_key, start_date, end_date = _iso_week_bounds(target_week)

    with storage.database() as db:
        snapshot = storage.get_briefing_snapshot(db, "weekly", week_key)
        available_weeks = [
            row["period_key"]
            for row in db.execute(
                """SELECT period_key FROM briefing_snapshots
                   WHERE period_type='weekly'
                   ORDER BY period_key DESC LIMIT 24"""
            )
        ]
        core = snapshot["core"] if snapshot else build_weekly_core(db, week_key, start_date, end_date)

    plugin_sections = await _briefing_plugin_sections(
        now, period_type="weekly", period_key=week_key,
        start_date=start_date,
        end_date=end_date,
        timezone_name=tz_name,
    )
    return {
        "period_type": "weekly",
        "period_key": week_key,
        "week": week_key,
        "start_date": start_date,
        "end_date": end_date,
        "has_snapshot": snapshot is not None,
        "available_weeks": available_weeks,
        "briefing": {**core, "plugin_sections": plugin_sections},
        "plugin_sections": plugin_sections,
    }


@api.post("/briefing/refresh")
async def refresh_briefing(body: BriefingRefreshBody):
    with events.activity("briefing") as admitted:
        if not admitted:
            raise HTTPException(503, "服务正在更新")
        return await _refresh_briefing(body)


async def _refresh_briefing(body):
    now = datetime.now().astimezone()
    tz_name = getattr(now.tzinfo, "key", None) or now.tzname() or "UTC"

    if body.period_type == "daily":
        raw_day = body.period_key or body.date or now.date().isoformat()
        try:
            day_obj = _date.fromisoformat(raw_day)
        except ValueError:
            raise HTTPException(422, "无效的日期格式，须为 YYYY-MM-DD") from None
        period_key = day_obj.isoformat()
        yesterday = (day_obj - timedelta(days=1)).isoformat()
        all_sections = await _briefing_plugin_sections(
            now,
            period_type="daily",
            period_key=period_key,
            start_date=yesterday,
            end_date=yesterday,
            timezone_name=tz_name,
            force_refresh=True,
            plugin_id=body.plugin_id,
            base_date=period_key,
        )
        if not body.plugin_id and period_key == now.date().isoformat():
            with storage.database() as db:
                save_daily_briefing_snapshot(db, now)
        events.publish("briefing")
        return {
            "ok": True,
            "period_type": "daily",
            "period_key": period_key,
            "plugin_sections": all_sections,
        }

    # Weekly refresh
    raw_week = body.period_key or body.week or previous_completed_week_key(now.date())
    week_key, start_date, end_date = _iso_week_bounds(raw_week)
    all_sections = await _briefing_plugin_sections(
        now,
        period_type="weekly",
        period_key=week_key,
        start_date=start_date,
        end_date=end_date,
        timezone_name=tz_name,
        force_refresh=True,
        plugin_id=body.plugin_id,
    )
    if not body.plugin_id:
        with storage.database() as db:
            save_weekly_briefing_snapshot(db, now, week_key=week_key)
    events.publish("briefing")
    return {
        "ok": True,
        "period_type": "weekly",
        "period_key": week_key,
        "start_date": start_date,
        "end_date": end_date,
        "plugin_sections": all_sections,
    }
