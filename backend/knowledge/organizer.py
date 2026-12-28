"""Detached post-turn organizer: semantic routing, topic linking, and Wiki distillation."""

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from backend.agent import deepseek
from backend.core import storage
from backend.knowledge import semantic_router, topic_context, topics, wiki_pipeline
from backend.knowledge.router import SECRET
from backend.runtime import aux_llm
from backend.safety.secret_detector import redact_secret_fields

logger = logging.getLogger(__name__)
# Serialize follow-ups so recent() can see the preceding turn. Never wait for capacity.
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="turn-organizer")
_capacity = BoundedSemaphore(32)
_summary_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="summary-prewrite")
_summary_capacity = BoundedSemaphore(4)
_pending_lock = Lock()
_organize_lock = Lock()
_pending = 0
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
    domain_confidence: Literal["high", "medium", "low"] = "low"
    topic: dict[str, str] | None = None
    parent: int | None = None
    topic_id: int | None = None
    new_topic: dict[str, str] | None = None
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
    if not aux_llm.internal_routes():
        logger.info("回合 #%s 整理跳过：没有可用的 HTTP 或隔离 CLI 辅助模型", turn["id"])
    elif not _submit(_pool, _capacity, organize, turn["id"]):
        logger.warning("回合 #%s 整理延后：后台队列不可用", turn["id"])


def idle():
    with _pending_lock:
        return _pending == 0


def _release_context(capacity):
    global _pending
    with _pending_lock:
        _pending -= 1
        capacity.release()


def submit_context(work, *args) -> bool:
    return _submit(_summary_pool, _summary_capacity, work, *args)


def _submit(pool, capacity, work, *args):
    global _pending
    with _pending_lock:
        if not capacity.acquire(blocking=False):
            return False
        _pending += 1
    try:
        job = pool.submit(work, *args)
    except RuntimeError:  # shutting down
        _release_context(capacity)
        return False
    job.add_done_callback(lambda _: _release_context(capacity))
    return True


def organize(mid):
    with _organize_lock:
        _organize_safely(mid)


def _organize_safely(mid):
    try:
        _organize(mid)
    except Exception as exc:
        # This detached job must never replace a successful answer or retry a write.
        logger.warning("回合 #%s 整理失败 (%s)", mid, type(exc).__name__)


def _organize(mid):
    with storage.database() as db:
        row = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        if (not row or row["filed"] or row["system_record"] or row["callback_subtask_id"]
                or row["merged_into_id"] or row["context_kind"] in ("cancelled", "compaction")):
            logger.debug("回合 #%s 整理跳过：不存在、系统记录、已归档、回调或 Steer 源", mid)
            return
        if row["steer_status"] in ("queued", "running"):
            logger.debug("回合 #%s 整理延后：主会话尚未结束", mid)
            return
        if topics.private_turn(row):
            logger.debug("回合 #%s 整理跳过：隐私或无效工具记录", mid)
            return
        if semantic_router.has_active_subtasks(db, mid):
            logger.debug("回合 #%s 整理延后：等待子任务终态", mid)
            return
        turn = dict(row)
        tasks = topic_context.terminal_subtasks(db, mid)
        if not turn["reply"] and not turn["decision"] and not tasks:
            logger.debug("回合 #%s 整理跳过：无回复", mid)
            return
        spaces = semantic_router.active_spaces(db)
        active_slugs = {space["slug"] for space in spaces}
        editable = semantic_router.is_unassigned_row(turn, include_unarchived=True) and not turn["topic_locked"]
        candidate_spaces = active_slugs if editable else active_slugs & {turn["domain"]}
        context = topic_context.routing_context(db, turn)
        if not (tasks or topic_context.has_context(turn, context)) and semantic_router.is_pure_chitchat(turn["content"]):
            logger.debug("回合 #%s 整理跳过：无任务上下文的闲聊", mid)
            return
        recent = topics.recent(db, mid)
        space_topics = topic_context.candidate_topics(db, candidate_spaces, context)
        merged_content = "\n\n".join([*(
            r["content"] for r in db.execute("SELECT * FROM messages WHERE merged_into_id=? ORDER BY id", (mid,))
            if topics.safe_turn(r)
        ), turn["content"]])
    safe_turn = redact_secret_fields({
        "reply": turn["reply"] or "",
        "quoted_text": turn["quoted_text"] if not turn["reply_to"] or context.get("quote") else None,
        "content": merged_content,
        "context": context, "subtasks": tasks, "space_hint": turn["domain"], "space_fixed": not editable,
    })
    raw_summary = deepseek.summarize(
        safe_turn,
        safe_turn["reply"],
        spaces=redact_secret_fields(spaces),
        recent=redact_secret_fields(recent),
        space_topics=redact_secret_fields(space_topics),
    )
    if not raw_summary:
        logger.warning("回合 #%s 整理延后：辅助模型未返回摘要", mid)
        return
    result = Summary.model_validate(raw_summary)
    if SECRET.search(result.model_dump_json()):
        logger.warning("回合 #%s 整理跳过：摘要命中敏感信息规则", mid)
        return

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        if not current or dict(current) != turn or semantic_router.has_active_subtasks(db, mid):
            logger.debug("回合 #%s 整理延后：状态已变更", mid)
            return
        domain = current["domain"]
        archived = bool(current["archived"])
        if (editable and result.archived and result.domain in active_slugs
                and result.domain_confidence in ("high", "medium")):
            if semantic_router.apply_domain_update(db, mid, result.domain, include_unarchived=True):
                domain = storage.redirect(db, result.domain)
                archived = True
        parent = result.parent if result.parent in {r["id"] for r in recent} else None
        topics.link(db, mid, {**(result.topic or {}), "parent": parent})
        if domain in active_slugs and (archived or not editable):
            candidates = {topic["id"] for topic in space_topics if topic["space_slug"] == domain}
            live = db.execute("SELECT topic_id FROM messages WHERE id=?", (mid,)).fetchone()
            if not live["topic_id"] and result.domain in (None, domain):
                topics.assign_or_create_topic(
                    db, mid, topic_id=result.topic_id if result.topic_id in candidates else None,
                    new_topic=result.new_topic if result.topic_id is None else None,
                )
            if result.topic_updates:
                topics.apply_turn_updates(
                    db, mid, domain,
                    [update.model_dump() for update in result.topic_updates],
                    candidates,
                )
            for task in tasks:
                topics.sync_subtask_topic_and_domain(db, task["id"], refresh_summary=False)
        if archived or current["domain_locked"]:
            topics.sync_merged_turns(db, mid)
        if not db.execute("SELECT topic_id FROM messages WHERE id=?", (mid,)).fetchone()[0]:
            logger.debug("回合 #%s 未挂主题：无有效空间/主题决策或已锁定", mid)
        db.notify("message", mid)
        if (
            not archived
            or not domain
            or not result.wiki_worthy
            or any(
                call["name"] == "save_to_wiki" and call.get("ok")
                for call in json.loads(turn["tool_calls"] or "[]")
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
    if not force and os.getenv("PYTEST_CURRENT_TEST"):
        return
    if not aux_llm.internal_routes():
        logger.info("子任务 #%s Wiki 沉淀跳过：没有可用的 HTTP 或隔离 CLI 辅助模型", tid)
        return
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
            """SELECT s.message_id, s.anchor_message_id, s.title, s.status,
                      s.result, s.report_path, s.runner_meta
               FROM subtasks s
               WHERE s.owner='main' AND s.local_analysis=0 AND s.id=?""",
            (tid,),
        ).fetchone()
        if not row or row["status"] != "done":
            return None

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

    mid = row["anchor_message_id"] or row["message_id"]
    if mid:
        # Also cover direct maintenance calls and a Wiki worker that beats the
        # queued organizer to this anchor. Check again after any in-flight pass.
        with _organize_lock:
            with storage.database() as db:
                anchor = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if semantic_router.is_unassigned_row(anchor, include_unarchived=True) and aux_llm.internal_routes():
                _organize_safely(mid)

    with storage.database() as db:
        return wiki_pipeline.ingest_to_wiki(db, wiki_pipeline.WikiIngestRequest(
            kind="subtask", title=row["title"], content=content,
            message_id=mid,
            subtask_id=tid, report_path=row["report_path"], closeout=co or {},
        ))
