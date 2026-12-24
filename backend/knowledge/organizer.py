"""Detached post-turn organizer: semantic routing, topic linking, and Wiki distillation."""

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from backend.agent import deepseek
from backend.core import storage
from backend.knowledge import semantic_router, topics, wiki_pipeline
from backend.knowledge.router import SECRET
from backend.runtime import aux_llm
from backend.safety.secret_detector import redact_secret_fields

logger = logging.getLogger(__name__)
# Serialize follow-ups so recent() can see the preceding turn. Never wait for capacity.
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="turn-organizer")
_capacity = BoundedSemaphore(32)
_wiki_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wiki-ingest")
_wiki_capacity = BoundedSemaphore(32)


class TopicUpdate(BaseModel):
    model_config = ConfigDict(strict=True)
    topic_id: int
    progress: str = ""
    conclusion: str = ""
    evidence: str = ""
    closure_signal: Literal["none", "likely_done", "waiting_external", "superseded"] = "none"


class Summary(BaseModel):
    model_config = ConfigDict(strict=True)
    domain: str | None = None
    archived: bool = False
    topic: dict[str, str] | None = None
    parent: int | None = None
    topic_id: int | None = None
    new_topic: dict | None = None
    topic_updates: list[TopicUpdate] = []
    wiki_worthy: bool = False
    topic_hint: str = ""

    @field_validator("topic_updates", mode="before")
    @classmethod
    def validate_updates(cls, value):
        result = []
        if isinstance(value, list):
            for item in value[:3]:
                try:
                    result.append(TopicUpdate.model_validate(item))
                except ValidationError:
                    continue
        return result


def submit(turn):
    if not aux_llm.routes():
        logger.debug("回合 #%s 整理跳过：未配置辅助模型", turn["id"])
    elif not submit_context(organize, turn["id"]):
        logger.warning("回合 #%s 整理延后：后台队列不可用", turn["id"])


def submit_context(work, *args) -> bool:
    """Use the existing bounded post-turn worker for context summaries."""
    if not _capacity.acquire(blocking=False):
        return False
    try:
        job = _pool.submit(work, *args)
    except RuntimeError:  # shutting down
        _capacity.release()
        return False
    job.add_done_callback(lambda _: _capacity.release())
    return True


def organize(mid):
    try:
        _organize(mid)
    except Exception as exc:
        # This detached job must never replace a successful answer or retry a write.
        logger.warning("回合 #%s 整理失败 (%s)", mid, type(exc).__name__)


def _organize(mid):
    # Step 1: Lightweight semantic space routing for unassigned turns (pushes SSE on match).
    semantic_decision = semantic_router.classify_and_update_turn(mid)

    with storage.database() as db:
        row = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        if not row or row["filed"] or row["callback_subtask_id"] or row["merged_into_id"]:
            logger.debug("回合 #%s 整理跳过：不存在、已归档、回调或 Steer 源", mid)
            return
        if topics.private_turn(row):
            logger.debug("回合 #%s 整理跳过：隐私或无效工具记录", mid)
            return
        if semantic_router._has_active_subtasks(db, mid):
            logger.debug("回合 #%s 整理延后：等待子任务终态", mid)
            return
        if not row["reply"] and not db.execute(
            "SELECT 1 FROM subtasks WHERE message_id=? OR anchor_message_id=?", (mid, mid)
        ).fetchone():
            logger.debug("回合 #%s 整理跳过：无回复", mid)
            return
        turn = storage.fetch_turn(db, mid)
        spaces = semantic_router.active_spaces(db)
        active_slugs = {space["slug"] for space in spaces}
        recent = topics.recent(db, mid)
        candidate_spaces = []
        if turn["domain"] in active_slugs:
            candidate_spaces = [turn["domain"]]
        elif semantic_router.is_unassigned_row(turn) and not turn["archived"]:
            candidate_spaces = [space["slug"] for space in spaces]
        space_topics = redact_secret_fields([
            topic for slug in candidate_spaces for topic in topics.recent_space_topics(db, slug)
        ])
        merged_content = storage.merged_user_content(db, mid, turn["content"])
    safe_turn = redact_secret_fields({key: turn[key] for key in ("reply", "quoted_text")} | {"content": merged_content})
    raw_summary = deepseek.summarize(
        safe_turn,
        safe_turn["reply"],
        spaces=redact_secret_fields(spaces),
        recent=redact_secret_fields(recent),
        space_topics=space_topics,
    )
    if not raw_summary:
        logger.warning("回合 #%s 整理延后：辅助模型未返回摘要", mid)
        return
    result = Summary.model_validate(raw_summary)
    if SECRET.search(result.model_dump_json()):
        logger.warning("回合 #%s 整理跳过：摘要命中敏感信息规则", mid)
        return
    if result.domain is not None and result.domain not in active_slugs:
        result = result.model_copy(update={"domain": None})

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = storage.fetch_turn(db, mid)
        if not current or semantic_router._has_active_subtasks(db, mid) or any(
            current[k] != turn[k]
            for k in (
                "content",
                "reply",
                "domain",
                "archived",
                "filed",
                "topic",
                "topic_parent",
                "topic_id",
                "topic_locked",
                "domain_locked",
            )
        ):
            logger.debug("回合 #%s 整理延后：状态已变更", mid)
            return
        # Never overwrite user-locked domain, already-archived domain, or wait-for-subtask turn.
        domain = current["domain"]
        archived = bool(current["archived"])
        if (
            not current.get("domain_locked")
            and not archived
            and (semantic_decision is None or semantic_decision.confidence == "low")
            and result.archived
            and result.domain in active_slugs
        ):
            if semantic_router.apply_domain_update(db, mid, result.domain):
                domain = storage.redirect(db, result.domain)
                archived = True
        parent = result.parent if result.parent in {r["id"] for r in recent} else None
        topics.link(db, mid, {**(result.topic or {}), "parent": parent})
        if domain:
            candidates = {topic["id"] for topic in space_topics if topic["space_slug"] == domain}
            topics.assign_or_create_topic(
                db, mid, topic_id=result.topic_id if result.topic_id in candidates else None,
                new_topic=result.new_topic,
            )
            if result.topic_updates:
                topics.apply_turn_updates(
                    db, mid, domain,
                    [update.model_dump() for update in result.topic_updates],
                    candidates,
                )
        topics.sync_merged_turns(db, mid)
        db.notify("message", mid)
        if (
            not archived
            or not domain
            or not result.wiki_worthy
            or any(
                call["name"] == "save_to_wiki" and call["ok"]
                for call in turn["tool_calls"]
            )
        ):
            return
    _submit_wiki(_ingest_turn, mid, domain, result.topic_hint[:160], turn["reply"])


def _ingest_turn(mid, domain, title, reply):
    try:
        with storage.database() as db:
            wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
                kind="turn", space_slug=domain, message_id=mid, title=title, content=reply,
            ))
    except Exception:
        logger.warning("回合 #%s Wiki 沉淀失败", mid, exc_info=True)


def _submit_wiki(fn, *args):
    if not _wiki_capacity.acquire(blocking=False):
        return
    try:
        job = _wiki_pool.submit(fn, *args)
    except RuntimeError:
        _wiki_capacity.release()
        return
    job.add_done_callback(lambda _: _wiki_capacity.release())


def submit_subtask_wiki(tid: int, *, force: bool = False) -> None:
    """Schedule detached subtask compilation via the configured auxiliary provider."""
    if (force or not os.getenv("PYTEST_CURRENT_TEST")) and aux_llm.routes():
        _submit_wiki(_compile_subtask_wiki_safe, tid)


def _compile_subtask_wiki_safe(tid: int) -> None:
    try:
        compile_subtask_closeout_to_wiki(tid)
    except Exception as exc:
        logger.warning("子任务 #%s Wiki 沉淀失败 (%s)", tid, type(exc).__name__, exc_info=True)


def compile_subtask_closeout_to_wiki(tid: int) -> dict | None:
    """Distill a completed subtask's <closeout> into wiki_pages + memory/wiki + notes/index.md via aux_llm."""
    with storage.database() as db:
        row = db.execute(
            """SELECT s.id, s.message_id, s.anchor_message_id, s.title, s.status,
                      s.result, s.report_path, s.runner_meta,
                      m.domain AS domain
               FROM subtasks s
               LEFT JOIN messages m ON m.id = coalesce(s.anchor_message_id, s.message_id)
               WHERE s.id=?""",
            (tid,),
        ).fetchone()
        if not row or row["status"] != "done":
            return None
        active_slugs = [s["slug"] for s in semantic_router.active_spaces(db)]
        domain = row["domain"] if row["domain"] in active_slugs else next(iter(active_slugs), None)

    from backend.runtime import closeout

    parsed, content = closeout.extract_closeout(row["result"] or "")
    meta = {}
    if row["runner_meta"]:
        try:
            meta = json.loads(row["runner_meta"])
        except (ValueError, TypeError):
            pass
    co = meta.get("closeout") if isinstance(meta, dict) else None
    co = co if isinstance(co, dict) else parsed
    if not row["report_path"] and not any(
        (co or {}).get(key) for key in ("answer", "did", "artifacts", "pitfalls", "verified")
    ):
        return None

    with storage.database() as db:
        return wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
            kind="subtask", space_slug=domain, title=row["title"], content=content,
            message_id=row["anchor_message_id"] or row["message_id"],
            subtask_id=tid, report_path=row["report_path"], closeout=co or {},
        ))
