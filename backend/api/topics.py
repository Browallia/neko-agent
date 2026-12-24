from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool, StrictInt

from backend.core import storage
from backend.knowledge import dreaming, topics, wiki
from backend.knowledge.router import SECRET

router = APIRouter(prefix="/api")
TopicStatus = Literal["active", "done", "paused", "archived"]


class TopicPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    summary: str | None = Field(default=None, max_length=80)
    status: TopicStatus | None = None
    status_locked: StrictBool | None = None
    progress: str | None = Field(default=None, max_length=60)
    conclusion: str | None = Field(default=None, max_length=160)
    wait_state: Literal["", "waiting_external"] | None = None
    wait_note: str | None = Field(default=None, max_length=80)
    pinned: StrictBool | None = None


class DismissAction(BaseModel):
    text: str = Field(min_length=1, max_length=120)


class Merge(BaseModel):
    target_topic_id: StrictInt


@router.get("/spaces/{slug}/topics")
def space_topics(
    slug: str,
    q: str = "",
    status: Literal["all", "active", "done", "paused", "archived"] = "all",
    limit: int = Query(50, ge=1, le=100),
    view: Literal["summary", "full"] = "full",
):
    with storage.database() as db:
        if view == "summary":
            db.execute("BEGIN")
        wiki.require_space(db, slug)
        if view == "summary":
            return topics.fetch_space_topic_summaries(db, slug, q=q, status=status, limit=limit)
        result = topics.fetch_space_topics(db, slug, q=q, status=status, limit=limit)
        dreaming.attach_topic_followups(db, result["topics"], datetime.now().astimezone(), id_key="id")
        return result


def _topic(db, topic_id):
    row = db.execute("SELECT * FROM space_topics WHERE id=?", (topic_id,)).fetchone()
    if not row:
        raise HTTPException(404, "主题不存在")
    return row


@router.get("/topics/{topic_id}")
def get_topic(topic_id: int):
    with storage.database() as db:
        db.execute("BEGIN")
        row = _topic(db, topic_id)
        detail = topics.fetch_topic_detail(db, row)
        dreaming.attach_topic_followups(db, [detail], datetime.now().astimezone(), id_key="id")
        return {"next_action_items": [], **detail}


@router.patch("/topics/{topic_id}")
def patch_topic(topic_id: int, body: TopicPatch):
    patch = body.model_dump(exclude_none=True)
    if SECRET.search(str(patch)):
        raise HTTPException(422, "主题包含敏感内容")
    if "title" in patch:
        patch["title"] = topics.strip_markdown_plain(patch["title"], 80)
        if topics.is_followup_or_noise(patch["title"]):
            raise HTTPException(422, "请输入明确的主题名称")
        patch["locked"] = 1
    for key, maximum in (("summary", 80), ("progress", 60), ("conclusion", 160), ("wait_note", 80)):
        if key in patch:
            patch[key] = topics.strip_markdown_plain(patch[key], maximum)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _topic(db, topic_id)
        if patch:
            stamp = patch["updated_at"] = datetime.now().astimezone().isoformat()
            if "status" in patch:
                active = patch["status"] == "active"
                patch.setdefault("status_locked", not active)
                patch.update(
                    status_source="user", closed_at=None if active else stamp,
                    closed_reason="" if active else "user_manual",
                    closed_by_message_id=None, closed_by_subtask_id=None,
                    closure_candidate_json="",
                )
                if active and current["status"] != "active":
                    patch["last_activity_at"] = stamp
            if "status" in patch and "wait_state" not in patch:
                patch["wait_state"] = ""
            if "wait_state" in patch:
                patch.update(
                    wait_message_id=None, wait_subtask_id=None,
                    wait_evidence_at=stamp if patch["wait_state"] else None,
                )
                if not patch["wait_state"]:
                    patch["wait_note"] = ""
            if {"progress", "conclusion", "wait_state", "status"} & patch.keys():
                patch["progress_evidence_at"] = stamp
                patch.setdefault("closure_candidate_json", "")
            db.execute(
                "UPDATE space_topics SET "
                + ",".join(f"{key}=?" for key in patch)
                + " WHERE id=?",
                (*patch.values(), topic_id),
            )
            if "progress_evidence_at" in patch:
                topics.refresh_activity(db, topic_id)
            topics.notify_lifecycle(db)
        return topics.public_topic(_topic(db, topic_id))


@router.post("/topics/{topic_id}/dismiss-action")
def dismiss_action(topic_id: int, body: DismissAction):
    text = topics.strip_markdown_plain(body.text, 120)
    if not topics.action_fingerprint(text):
        raise HTTPException(422, "请输入有效的待跟进内容")
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = _topic(db, topic_id)
        dismissed = topics.dismissed_actions(row)
        if not topics.action_dismissed(text, dismissed):
            dismissed = [*dismissed, text][-20:]
            db.execute(
                "UPDATE space_topics SET dismissed_actions_json=?,updated_at=? WHERE id=?",
                (wiki.dump(dismissed), wiki.now(), topic_id),
            )
            topics.notify_lifecycle(db)
        return {"dismissed_actions": dismissed}


@router.post("/topics/{topic_id}/merge")
def merge_topic(topic_id: int, body: Merge):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        source = _topic(db, topic_id)
        target = _topic(db, body.target_topic_id)
        if source["space_slug"] != target["space_slug"] or topic_id == target["id"]:
            raise HTTPException(422, "请选择同一空间内的另一主题")
        for row in db.execute(
            "UPDATE messages SET topic_id=? WHERE topic_id=? RETURNING id",
            (target["id"], topic_id),
        ).fetchall():
            db.notify("message", row["id"])
        db.execute("DELETE FROM space_topics WHERE id=?", (topic_id,))
        db.execute(
            "UPDATE space_topics SET updated_at=? WHERE id=?",
            (wiki.now(), target["id"]),
        )
        topics.refresh_activity(db, target["id"])
        topics.notify_lifecycle(db)
        return {"merged": topic_id, "target_topic_id": target["id"]}
