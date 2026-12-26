"""Durable option-card delivery and narrow, request-side memory verification."""

import json
import logging
import re
import sqlite3

from backend.core import storage, telemetry
from backend.knowledge.router import SECRET

logger = logging.getLogger(__name__)
MEMORY_WARNING = "\n\n> 系统核验：未能确认本次明确要求的长期记忆已保存。"


class EventWriteError(OSError):
    pass


def failure(reason):
    return {"ok": False, "delivered": False, "error": reason,
            "instruction": "未确认交付。可重试一次；仍失败时请用正文说明并列出原选项，不要声称已发出。"}


def deliver(mid, card, body, *, write_event=None, recovered=False):
    """Accept delivery only once the actual chat message is committed, not when queued.

    The optional MCP event is a stream optimization. If commit fails after the
    append, the consumer must ignore that event unless its card_id was committed.
    """
    try:
        with storage.database() as db:
            db.execute("PRAGMA busy_timeout=2000")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT target.id, target.decision FROM messages source
                   JOIN messages target ON target.id=coalesce(source.merged_into_id, source.id)
                   WHERE source.id=?""", (mid,),
            ).fetchone()
            if row is None:
                raise ValueError("找不到本轮回复消息")
            if row["decision"]:
                raise ValueError("本轮已有选项卡，请勿重复发卡")
            if card is not None and not valid_card(card):
                raise ValueError("未生成有效的待选卡片")
            db.execute("UPDATE messages SET decision=?, reply=? WHERE id=?", (
                json.dumps(card, ensure_ascii=False) if card else None, body, row["id"],
            ))
            storage.sync_message_fts(db, row["id"])
            if write_event is not None:
                write_event(row["id"])
            if card:
                db.notify_decision(row["id"])
    except EventWriteError:
        telemetry.record_event("card_event_write_failed")
        return failure("无法写入回复交付事件，正文和选项卡未发送。")
    except ValueError as exc:
        telemetry.record_event("card_delivery_failed")
        return failure(f"回复交付失败：{exc}。")
    except (sqlite3.Error, OSError):
        telemetry.record_event("card_delivery_failed")
        return failure("无法持久化本轮回复，未确认选项卡交付。")
    if card:
        telemetry.record_event("card_recovered" if recovered else "card_delivered")
    return {"ok": True, "delivered": True, "has_options": bool(card), "body_chars": len(body),
            "instruction": "正文和选项已保存到本轮聊天，可结束本轮；不要重复输出。"}


def valid_card(card):
    return (isinstance(card, dict) and card.get("status") == "pending" and card.get("card_id")
            and bool(card.get("questions")))


def saved_card(mid, *, wait_for_commit=False):
    with storage.database() as db:
        if wait_for_commit:
            db.execute("PRAGMA busy_timeout=2000")
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT target.decision, target.reply FROM messages source
               JOIN messages target ON target.id=coalesce(source.merged_into_id, source.id)
               WHERE source.id=?""", (mid,),
        ).fetchone()
    if not row:
        return None, ""
    card = json.loads(row["decision"]) if row["decision"] else None
    if not isinstance(card, dict) or not card.get("card_id") or not card.get("questions"):
        card = None
    return card, row["reply"]


# Match a direct command or a request followed by an explicit "帮我记住".
# The captured text is evidence to verify, never content to write automatically.
_MEMORY = re.compile(
    r"^(?:请(?:你)?|帮我|替我|麻烦(?:你)?)\s*(?:长期)?(?:记住|记下来?|记下|保存到(?:个人画像|画像|交互规则|行为规则))"
    r"[：:，,\s]*(?P<after>.+)$"
    r"|^(?P<before>.+?)[，,；;。]\s*(?:请(?:你)?|帮我|替我)\s*(?:长期)?(?:记住|记下来?|记下)[。！!\s]*$"
    r"|^(?:请(?:你)?|帮我|替我)\s*把(?P<object>.+?)\s*(?:长期)?(?:记住|记下来?|记下)[。！!\s]*$"
    r"|^(?:please\s+)?remember\s+(?:that\s+)?(?P<en>.+)$", re.IGNORECASE,
)
_MEMORY_EXCLUDE = re.compile(
    r"不要(?:再)?(?:长期)?记|别记|不用记|不必记|忘掉|撤销|删掉|仅[限此本这]|只(?:限|在)?(?:这|本)次|这次有效"
    r"|不要(?:再)?保存|不要写入|(?:ignore|forget)\b|\b(?:don['’]t remember|only (?:for )?this (?:time|turn))\b"
    r"|[?？]|```|~~~|^\s*>|(?:引用|例句|示例)[：:]", re.IGNORECASE | re.MULTILINE,
)
_REFERENCE = re.compile(r"^(?:这[个件条点些]|上面|上述|刚才|前面|它|that\b|this\b)", re.IGNORECASE)


def _entry(text):
    return str(text or "").strip().removeprefix("- ").strip().rstrip("。！ ").strip()


def memory_requests(text):
    """Return exact, self-contained requests; ignore quotes, revocations and temporary instructions."""
    if _MEMORY_EXCLUDE.search(text) or SECRET.search(text):
        return ()
    requests = []
    for line in text.splitlines():
        line = line.strip()
        if not (match := _MEMORY.fullmatch(line)):
            continue
        value = _entry(next(group for group in match.groups() if group is not None))
        if not value or _REFERENCE.search(value) or value.startswith(('"', "“", "「", "『", "`")):
            continue
        scope = "behavior" if re.match(r".{0,15}保存到(?:交互|行为)规则", line) else (
            "profile" if re.match(r".{0,15}保存到(?:个人)?画像", line) else ""
        )
        requests.append((scope, value))
    return tuple(dict.fromkeys(requests))


def missing_memories(requests):
    if not requests:
        return ()
    try:
        current = {
            scope: {_entry(line) for line in read().splitlines() if line.startswith("- ")}
            for scope, read in (("behavior", storage.read_behavior), ("profile", storage.read_profile))
        }
    except (OSError, UnicodeError):
        logger.warning("无法回读长期记忆")
        return requests
    return tuple((scope, value) for scope, value in requests if not (
        value in current[scope] if scope else any(value in entries for entries in current.values())
    ))


_CARD_REQUEST = re.compile(
    r"^\s*(?:请(?:你)?|帮我)?\s*(?:给我|发|做|生成|展示|用|提供)\s*(?:一张|一个|个|张)?\s*(?:选项卡|确认卡|选择卡)"
    r"|^\s*(?:请(?:你)?|帮我)?\s*给我(?:[两二三四五六2-6]个)(?:备选)?(?:方案|选项)[^。！？\n]{0,12}(?:让我选|供我选|给我选)"
    r"|^\s*please\s+(?:show|present|send|give)\b[^\n.!?]*\b(?:option|decision|choice) card\b", re.IGNORECASE | re.MULTILINE,
)
_CHOICE_PROMPT = re.compile(
    r"(?:请(?:你)?选择|你(?:想|希望|会)?选哪|你(?:更)?倾向哪|你(?:想|希望)怎么(?:选|推进)|你选哪)"
    r"|\b(?:which (?:option|one) (?:would|do) you|please (?:choose|pick) (?:one|an option))\b", re.IGNORECASE,
)
_CHOICES = re.compile(r"(?m)^\s*(?:[-*]\s+)?(?:[1-9A-FＡ-Ｆ][.、)）:：]|方案[一二三四五六A-F1-6][：:])\s*(\S[^\n]*)")


def _choice_text(answer):
    return re.sub(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|(?m:^[ \t]*>[^\n]*)", "", answer)


def expects_card(request, answer):
    explicit = bool(_CARD_REQUEST.search(request) and not re.search(
        r"不要|不用|别发|不必|无需|\bdon['’]t\b", request, re.IGNORECASE,
    ))
    plain = _choice_text(answer)
    return explicit or bool(_CHOICE_PROMPT.search(plain) and len(_CHOICES.findall(plain)) >= 2)


def card_from_choice_text(answer):
    """Deterministic fallback for a simple choice; never invent missing options."""
    from backend.agent.decisions import (
        MAX_LABEL_LEN,
        MAX_OPTIONS,
        MAX_PROMPT_LEN,
        normalize_decision,
    )

    plain = _choice_text(answer)
    questions = [line.strip() for line in plain.splitlines() if _CHOICE_PROMPT.search(line)]
    opts = [option.strip() for option in _CHOICES.findall(plain)]
    if len(questions) != 1 or not 2 <= len(opts) <= MAX_OPTIONS or len(set(opts)) != len(opts):
        return None
    if len(questions[0]) > MAX_PROMPT_LEN or any(len(option) > MAX_LABEL_LEN for option in opts):
        return None
    try:
        card, _ = normalize_decision({"question": questions[0], "options": opts})
    except ValueError:
        return None
    return card
