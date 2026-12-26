import json
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote

from anyio import from_thread
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictInt

from backend.agent import reply_sanitizer
from backend.core import attention, config, decision_state, storage
from backend.core.storage import database, fetch_turn, propose_memory
from backend.knowledge import topics, wiki
from backend.knowledge.router import record
from backend.runtime import budget_guard
from backend.runtime.step_summary import redact_sensitive

router = APIRouter()


class Change(BaseModel):
    domain: str | None = None
    filed: bool | None = None
    topic_id: StrictInt | None = Field(default=None, ge=0)


class DismissDecision(decision_state.DecisionGuard):
    mode: Literal["dismiss", "cancel"] = "dismiss"
    revision: int | None = Field(None, ge=0)


@router.get("/api/messages/{mid}")
def get_message(mid: int):
    with database() as db:
        turn = fetch_turn(db, mid)
        if not turn:
            raise HTTPException(404, "消息不存在")
        return turn


@router.post("/api/messages/{mid}/decision/dismiss")
def dismiss_decision(mid: int, body: DismissDecision, request: Request = None):
    client_id = decision_state.request_client(request)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        turn = fetch_turn(db, mid)
        if not turn:
            raise HTTPException(404, "消息不存在")
        decision = turn.get("decision")
        if not isinstance(decision, dict) or not decision.get("questions"):
            raise HTTPException(404, "消息没有确认卡")
        if decision_state.check_message(body, turn, mode=body.mode):
            return turn
        if metadata := decision.get("budget_pause"):
            if metadata["revision"] != body.revision:
                raise decision_state.conflict(decision_state.message_state(mid, decision), turn, changed=True)
            decision = decision_state.set_resolution(decision, {
                "mode": body.mode, "answers": [],
                "resolved_at": datetime.now(UTC).isoformat(timespec="seconds"), "reply_message_id": None,
            }, body, client_id)
            return budget_guard.resolve_budget_pause(db, mid, decision, "stop")
        if decision.get("attention_source"):
            db.rollback()
            return from_thread.run(attention.submit, mid, decision, body.mode, None, body, client_id)
        decision = decision_state.set_resolution(decision, {
            "mode": body.mode,
            "answers": [],
            "summary": "已取消确认" if body.mode == "cancel" else "已关闭确认",
            "resolved_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "reply_message_id": None,
        }, body, client_id)
        db.execute(
            "UPDATE messages SET decision=? WHERE id=?",
            (json.dumps(decision, ensure_ascii=False), mid),
        )
        db.notify("message", mid)
        db.notify_decision(mid)
        return fetch_turn(db, mid)


@router.patch("/api/messages/{mid}")
def change(mid: int, body: Change):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        if not row:
            raise HTTPException(404, "消息不存在")

        if row["capture_source"] == "drop":
            raise HTTPException(422, "请在随手存回执里修改去向")
        if row["morning_briefing"] is not None:
            raise HTTPException(422, "晨间简报不能归档或归类")
        if body.topic_id is not None and row["callback_subtask_id"] is not None:
            raise HTTPException(422, "子任务回传消息不能手动修改所属话题")

        clearing_domain = body.domain == ""
        if clearing_domain:
            domain = None
        elif body.domain is not None:
            wiki.require_space(db, body.domain, True)
            domain = body.domain
        else:
            domain = row["domain"]

        if domain != row["domain"] and next(storage.iter_trusted_user_utterances(db, message_id=mid), None):
            storage.friction(
                db,
                "route",
                row["domain"] or "unassigned",
                domain or "unassigned",
                row["content"],
                source_message_id=mid,
            )

        filed = row["filed"] if body.filed is None else body.filed
        if clearing_domain:
            remember = False
        else:
            remember = bool(
                (row["archived"] or body.domain is not None or filed) and domain
            )
        locked = bool(row["domain_locked"] or body.domain is not None)
        topic_id = row["topic_id"] if domain == row["domain"] else None
        topic_locked = row["topic_locked"] if domain == row["domain"] else 0
        if body.topic_id is not None:
            topic_id = body.topic_id or None
            topic_locked = 1
            if (
                topic_id
                and not db.execute(
                    "SELECT 1 FROM space_topics WHERE id=? AND space_slug=?",
                    (topic_id, domain),
                ).fetchone()
            ):
                raise HTTPException(422, "主题不属于当前空间")
        db.execute(
            """UPDATE messages SET domain=?,filed=?,archived=?,domain_locked=?,topic_id=?,topic_locked=?
               WHERE id=?""",
            (domain, filed, int(remember), int(locked), topic_id, topic_locked, mid),
        )
        if (
            domain != row["domain"]
            or topic_id != row["topic_id"]
            or body.topic_id is not None
        ):
            for tid in {row["topic_id"], topic_id}:
                topics.refresh_activity(db, tid)
            for task in db.execute(
                "SELECT id FROM subtasks WHERE coalesce(anchor_message_id,message_id)=?",
                (mid,),
            ).fetchall():
                topics.sync_subtask_topic_and_domain(
                    db, task["id"], refresh_summary=False
                )
            db.notify("topics")
        if filed != row["filed"] and (domain or row["domain"]):
            db.notify("topics")
        if clearing_domain or (
            remember and (domain != row["domain"] or not row["archived"])
        ):
            # Reclassifying a message never silently creates or drops explicit tasks.
            for table in (
                "life_logs",
                "daily_notes",
                "work_notes",
                "trade_journal",
            ):
                db.execute(f"DELETE FROM {table} WHERE source_msg_id=?", (mid,))
            if remember and domain:
                receipt = record(db, mid, domain, row["content"], allow_task=False)
                if (
                    row["archived"]
                    and row["domain"]
                    and row["reply"]
                    in (
                        record(None, mid, row["domain"], row["content"]),
                        record(
                            None, mid, row["domain"], row["content"], allow_task=False
                        ),
                    )
                ):
                    db.execute("UPDATE messages SET reply=? WHERE id=?", (receipt, mid))
                    storage.sync_message_fts(db, mid, row["content"], receipt)
            for key in {row["domain"], domain}:
                if key:
                    propose_memory(db, key)
            db.notify("briefing")
        if filed != row["filed"] and row["decision"]:
            db.notify_decision(mid)
        db.notify("message", mid)
        return fetch_turn(db, mid)


@router.get("/api/messages/{mid}/attachment")
def download(mid: int):
    return _download(mid)


@router.get("/api/messages/{mid}/attachments/{aid}")
def download_attachment(mid: int, aid: int):
    return _download(mid, aid)


def _download(mid: int, aid: int | None = None):
    with database() as db:
        row = db.execute(
            "SELECT name,mime,data FROM attachments WHERE message_id=? AND (? IS NULL OR id=?) ORDER BY id LIMIT 1",
            (mid, aid, aid),
        ).fetchone()
        if not row:
            raise HTTPException(404, "附件不存在")
        return Response(
            row["data"],
            media_type=row["mime"],
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(row["name"], safe=""),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )


@router.get("/api/messages/{mid}/report")
def get_message_report(mid: int):
    with database() as db:
        row = db.execute(
            "SELECT id, content, report_path, report_chars FROM messages WHERE id=?",
            (mid,),
        ).fetchone()
    if not row or not row["report_path"]:
        raise HTTPException(404, "报告不存在")
    loaded = reply_sanitizer.read_main_report(mid, row["report_path"])
    if loaded is None:
        raise HTTPException(404, "报告不存在")
    path, content = loaded
    raw_title = " ".join(redact_sensitive(row["content"], str(config.ROOT)).split())
    title = raw_title[:48] if raw_title else f"主会话报告 #{mid}"
    return {
        "id": row["id"],
        "title": title,
        "filename": row["report_path"],
        "path": path.as_posix(),
        "content": content,
        "chars": len(content),
    }
