from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import Field

from backend.core import storage
from backend.core.storage import database
from backend.knowledge import wiki, wiki_pipeline

api = APIRouter(prefix="/api")
Status = Literal["all", "due", "pending", "resolved"]


def items(db, status="all", today=None):
    day = (today or date.today()).isoformat()
    return [
        dict(r, is_due=bool(r["is_due"]))
        for r in db.execute(
            """SELECT *,
    (status='pending' AND due_date<=?) is_due FROM decision_echoes
    WHERE ?='all' OR status=? OR (?='due' AND is_due)
    ORDER BY is_due DESC,due_date,id DESC""",
            (day, status, status, status),
        )
    ]


@api.get("/echoes")
def list_echoes(status: Status = "all"):
    with database() as db:
        return items(db, status)


class Echo(wiki.Body):
    decision_quote: str = Field("", max_length=100000)
    expectation: str = Field("", max_length=4000)
    message_id: int | None = None
    wiki_page_id: int | None = None
    space_slug: str | None = None
    due_date: date | None = None
    days: int = Field(7, ge=1, le=3650)


def get(db, eid):
    row = db.execute("SELECT * FROM decision_echoes WHERE id=?", (eid,)).fetchone()
    if not row:
        raise HTTPException(404, "复盘记录不存在")
    return dict(
        row,
        is_due=row["status"] == "pending"
        and row["due_date"] <= date.today().isoformat(),
    )


def due_on(today: date, days: int, explicit: date | None) -> date:
    return explicit or today + timedelta(days=days)


@api.post("/echoes")
def create_echo(body: Echo):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        space = body.space_slug
        quote = body.decision_quote
        if body.message_id is not None:
            turn = storage.fetch_turn(db, body.message_id)
            if not turn:
                raise HTTPException(404, "消息不存在")
            space = space or turn["domain"]
            quote = quote or turn["content"] or turn["reply"]
        if not quote.strip() or wiki.SECRET.search(quote):
            raise HTTPException(422, "请填写不含敏感信息的判断")
        pid = body.wiki_page_id
        if pid is not None:
            space = wiki.page(db, pid)["space_slug"]
        elif body.message_id:
            source = db.execute(
                """SELECT id FROM wiki_pages WHERE space_slug=? AND EXISTS(
                SELECT 1 FROM json_each(raw_refs_json) WHERE value LIKE ?
                UNION ALL SELECT 1 FROM json_each(sources_json) WHERE value ->> 'message_id' = ?)
                ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (space, f"{body.message_id}-%", body.message_id),
            ).fetchone()
            if source:
                pid = source["id"]
        space = space or storage.redirect(db, "daily")
        wiki.require_space(db, space)
        due = due_on(date.today(), body.days, body.due_date)
        eid = db.execute(
            """INSERT INTO decision_echoes(message_id,space_slug,wiki_page_id,decision_quote,
        expectation,due_date,created_at) VALUES(?,?,?,?,?,?,?)""",
            (
                body.message_id,
                space,
                pid,
                quote,
                body.expectation,
                due.isoformat(),
                wiki.now(),
            ),
        ).lastrowid
        db.notify("briefing")
        return get(db, eid)


class Review(wiki.Body):
    actual_outcome: str = Field(min_length=1, max_length=4000)
    reflection: str = Field("", max_length=4000)
    write_to_wiki: bool = False


@api.patch("/echoes/{echo_id}")
def review(echo_id: int, body: Review):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        old = get(db, echo_id)
        if old["status"] == "resolved":
            raise HTTPException(409, "已复盘")
        pid = old["wiki_page_id"]
        if body.write_to_wiki:
            content = (
                f"- **当时的判断**：{old['decision_quote']}\n"
                f"- **预期**：{old['expectation']}\n"
                f"- **实际结果**：{body.actual_outcome}\n"
                f"- **复盘**：{body.reflection}"
            )
            pid = wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
                kind="echo_review", space_slug=old["space_slug"],
                title=wiki.heading(old["decision_quote"]), content=content,
                message_id=old["message_id"], wiki_page_id=pid,
                closeout={"answer": body.reflection or body.actual_outcome},
                use_model=False,
            ))["id"]
        db.execute(
            """UPDATE decision_echoes SET actual_outcome=?,reflection=?,status='resolved',
        wiki_page_id=?,resolved_at=? WHERE id=?""",
            (body.actual_outcome, body.reflection, pid, wiki.now(), echo_id),
        )
        db.notify("briefing")
        return get(db, echo_id)
