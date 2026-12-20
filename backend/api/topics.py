from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool, StrictInt

from backend.core import storage
from backend.knowledge import topics, wiki
from backend.knowledge.router import SECRET

router = APIRouter(prefix="/api")
TopicStatus = Literal["active", "done", "paused", "archived"]


class TopicPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    summary: str | None = Field(default=None, max_length=80)
    status: TopicStatus | None = None
    pinned: StrictBool | None = None


class Merge(BaseModel):
    target_topic_id: StrictInt


@router.get("/spaces/{slug}/topics")
def space_topics(
    slug: str,
    q: str = "",
    status: Literal["all", "active", "done", "archived"] = "all",
    limit: int = Query(50, ge=1, le=100),
):
    with storage.database() as db:
        wiki.require_space(db, slug)
        return topics.fetch_space_topics(db, slug, q=q, status=status, limit=limit)


def _topic(db, topic_id):
    row = db.execute("SELECT * FROM space_topics WHERE id=?", (topic_id,)).fetchone()
    if not row:
        raise HTTPException(404, "主题不存在")
    return row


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
    if "summary" in patch:
        patch["summary"] = topics.strip_markdown_plain(patch["summary"], 80)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        _topic(db, topic_id)
        if patch:
            patch["updated_at"] = wiki.now()
            db.execute(
                "UPDATE space_topics SET "
                + ",".join(f"{key}=?" for key in patch)
                + " WHERE id=?",
                (*patch.values(), topic_id),
            )
            db.notify("topics")
        row = dict(_topic(db, topic_id))
        return dict(row, pinned=bool(row["pinned"]), locked=bool(row["locked"]))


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
        db.notify("topics")
        return {"merged": topic_id, "target_topic_id": target["id"]}
