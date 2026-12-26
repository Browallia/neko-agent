from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from backend.core import i18n, storage, todos
from backend.core.storage import database, fetch_turn, propose_memory
from backend.knowledge import wiki

router = APIRouter()
DueAt = Annotated[str, AfterValidator(todos.normalize_due_at)]


class TaskCreate(wiki.Body):
    title: str = Field(min_length=1, max_length=1800)
    summary: str | None = Field(default=None, max_length=120)
    due_at: DueAt | None = None


@router.post("/api/tasks")
def add_task(body: TaskCreate):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        summary = todos.summarize_todo(body.title, body.summary)
        existing = todos.find_active(db, body.title.strip(), body.due_at)
        if existing:
            mid = existing["source_msg_id"]
            changed = False
            if body.due_at is not None and existing["due_at"] != body.due_at:
                todos.set_due_at(db, mid, body.due_at)
                changed = True
            explicit_summary = todos.normalize_summary(body.summary)
            if explicit_summary and existing["summary"] != explicit_summary:
                todos.set_summary(db, mid, explicit_summary)
                changed = True
            if changed:
                db.notify("message", mid)
                db.notify("briefing")
            return fetch_turn(db, mid)
        domain = storage.redirect(db, "daily")
        receipt = i18n.ui_text(db, "todo.added")
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived,filed,context_kind)
               VALUES(?,?,?,?,1,1,'filing_receipt')""",
            (domain, body.title, receipt, wiki.now()),
        ).lastrowid
        storage.sync_message_fts(db, mid, body.title, receipt)
        db.execute(
            "INSERT INTO tasks(source_msg_id,status,due_at,summary) VALUES(?,'todo',?,?)",
            (mid, body.due_at, summary or None),
        )
        propose_memory(db, domain)
        db.notify("topics")
        db.notify("message", mid)
        db.notify("briefing")
        return fetch_turn(db, mid)


@router.get("/api/tasks")
def list_tasks(status: Literal["todo", "done", "all"] = "all"):
    with database() as db:
        if status != "todo":
            todos.purge_completed(db, date.today())
        rows = db.execute(
            """SELECT m.id, m.content, m.created_at, m.domain, m.quoted_text,
                      t.status, t.due_at, t.completed_at, t.summary,
                      st.title AS topic_title,
                      sp.name AS space_name
               FROM tasks t
               JOIN messages m ON m.id=t.source_msg_id
               LEFT JOIN space_topics st ON st.id=m.topic_id
               LEFT JOIN spaces sp ON sp.slug=m.domain
               WHERE ?='all' OR t.status=?
               ORDER BY (t.status='todo') DESC,
                        CASE WHEN t.status='todo' THEN (t.due_at IS NULL) ELSE 0 END,
                        CASE WHEN t.status='todo' THEN t.due_at END,
                        m.id DESC
               LIMIT 100""",
            (status, status),
        ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            hint = item.pop("topic_title", None) or item.pop("quoted_text", None)
            item["summary"] = todos.summarize_todo(
                item["content"], item.get("summary"), context_hint=hint
            )
            result.append(item)
        return result


class TaskToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    done: bool | None = None
    due_at: DueAt | None = None
    summary: str | None = Field(default=None, max_length=120)


@router.patch("/api/tasks/{mid}")
def toggle_task(mid: int, body: TaskToggle):
    change_due_at = "due_at" in body.model_fields_set
    change_summary = "summary" in body.model_fields_set
    if body.done is None and not change_due_at and not change_summary:
        raise HTTPException(422, "请提供 done、due_at 或 summary")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if change_due_at:
            todos.set_due_at(db, mid, body.due_at)
        if change_summary:
            todos.set_summary(db, mid, body.summary)
        if body.done is not None:
            todos.set_status(db, mid, "done" if body.done else "todo")
        turn = fetch_turn(db, mid)
        if not turn or not turn["is_task"]:
            raise HTTPException(404, "待办不存在")
        propose_memory(db, "daily")
        if turn["domain"]:
            db.notify("topics")
        db.notify("message", mid)
        db.notify("briefing")
        return {
            "id": mid,
            "status": turn["task_status"],
            "due_at": turn["due_at"],
            "completed_at": turn["completed_at"],
            "summary": todos.summarize_todo(turn.get("content"), turn.get("task_summary")),
            "turn": turn,
        }
