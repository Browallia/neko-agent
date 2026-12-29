"""Durable option-card delivery and narrow, request-side memory verification."""

import json
import logging
import re
import sqlite3
import unicodedata

from backend.core import storage, telemetry
from backend.knowledge.router import SECRET

logger = logging.getLogger(__name__)


class EventWriteError(OSError):
    pass


def failure(reason):
    return {"ok": False, "delivered": False, "error": reason,
            "instruction": "未确认交付。可重试一次；仍失败时请用正文说明并列出原选项，不要声称已发出。"}


def deliver(mid, card, body, *, write_event=None, recovered=False, authorize=None):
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
            if authorize is not None:
                authorize(db, row["id"])
            if row["decision"]:
                raise ValueError("本轮已有选项卡，请勿重复发卡")
            if card is not None and not valid_card(card):
                raise ValueError("未生成有效的待选卡片")
            if card and card.get("supersedes"):
                from backend.runtime.resource_locks import supersede

                supersede(db, card)
            db.execute("UPDATE messages SET decision=?, reply=?, turn_outcome=? WHERE id=?", (
                json.dumps(card, ensure_ascii=False) if card else None, body, "needs_decision" if card else "answered", row["id"],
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
            "instruction": "正文和选项已保存到本轮聊天。请用一句非空短句确认交付，不要重复正文或选项，也不要代替用户选择。"}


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
    return str(text or "").strip().removeprefix("- ").strip().rstrip("。！.! ")


# Only discard conventional formatting/subjects, not arbitrary text before a
# colon (it could be a condition), or arbitrary words that could change meaning.
_MEMORY_LABEL = re.compile(
    r"^(?:\*\*)?(?:(?:个人|用户|饮品|饮食|交流|交互|回复|写作|语言|格式)?偏好|交互(?:行为)?规则"
    r"|(?:(?:user|drink|beverage|reply|response|writing|language|format) )?preferences?)(?:\*\*)?[ \t]*:(?:\*\*)?[ \t]*",
    re.IGNORECASE,
)
_MEMORY_SUBJECT = re.compile(r"^(?:我|用户)[ \t]*(?=更?喜欢|偏好|习惯|希望|倾向|通常|常用|需要|不|只|使用|默认)")
_MEMORY_EN_VERB = re.compile(r"^(?:(?:i|(?:the )?user) )?(prefer|like|want)s? ", re.IGNORECASE)


def _memory_key(text, *, strip_label=False):
    text = unicodedata.normalize("NFKC", _entry(text))
    if strip_label:
        text = _MEMORY_LABEL.sub("", text)
    text = _MEMORY_SUBJECT.sub("", text)
    return _MEMORY_EN_VERB.sub(lambda m: m[1].lower() + " ", text)


def memory_requests(text):
    """Return explicit, self-contained requests; ignore quotes, revocations and temporary instructions."""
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


def memory_readback(requests):
    """Return unmet requests and the scopes confirmed by actual stored entries."""
    if not requests:
        return (), set()
    current = {}
    for scope, read in (("behavior", storage.read_behavior), ("profile", storage.read_profile)):
        if not any(not target or target == scope for target, _ in requests):
            continue
        try:
            entries = [line for line in read().splitlines() if line.startswith("- ")]
        except (OSError, UnicodeError):
            logger.warning("无法回读长期记忆 (%s)", scope)
            continue
        current[scope] = {
            key for entry in entries
            for key in (_memory_key(entry), _memory_key(entry, strip_label=True))
            if key
        }
    missing, confirmed = [], set()
    for scope, value in requests:
        key = _memory_key(value)
        matches = {target for target, keys in current.items() if (not scope or scope == target) and key in keys}
        if matches:
            confirmed.update(matches)
        else:
            missing.append((scope, value))
    return tuple(missing), confirmed


def missing_memories(requests):
    return memory_readback(requests)[0]


_CARD_REQUEST = re.compile(
    r"^\s*(?:请(?:你)?|帮我)?\s*(?:给我|发|做|生成|展示|用|提供)\s*(?:一张|一个|个|张)?\s*(?:选项卡|确认卡|选择卡)"
    r"|^\s*(?:请(?:你)?|帮我)?\s*给我(?:[两二三四五六2-6]个)(?:备选)?(?:方案|选项)[^。！？\n]{0,12}(?:让我选|供我选|给我选)"
    r"|^\s*please\s+(?:show|present|send|give)\b[^\n.!?]*\b(?:option|decision|choice) card\b", re.IGNORECASE | re.MULTILINE,
)
_CHOICE_PROMPT = re.compile(
    r"(?:请(?:你)?选择|你(?:想|希望|会)?选哪|你(?:更)?倾向哪|你(?:想|希望)怎么(?:选|推进)|你选哪)"
    r"|\b(?:which (?:option|one) (?:would|do) you|please (?:choose|pick) (?:one|an option))\b", re.IGNORECASE,
)
_CHOICES = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(?:[1-9A-FＡ-Ｆ](?:\.(?!\d)|[、)）:：])|方案[一二三四五六A-F1-6][：:])[ \t]*(\S.*)")
_OPEN_FOLLOWUP = re.compile(r"你(?:想|希望)怎么推进")


def _choice_block(answer):
    # Keep a barrier where examples/quotes were removed, so they cannot bridge
    # an otherwise disconnected prompt and list.
    plain = re.sub(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|(?m:^[ \t]*>[^\n]*)", "\n…\n", answer)
    lines = plain.splitlines()
    prompts = [(i, line.strip()) for i, line in enumerate(lines)
               if not _CHOICES.match(line) and _CHOICE_PROMPT.search(line)]
    if len(prompts) != 1:
        return None
    index, question = prompts[0]

    def adjacent(step):
        i = index + step
        if 0 <= i < len(lines) and not lines[i].strip():
            i += step  # A Markdown paragraph break is allowed, not intervening prose.
        options = []
        while 0 <= i < len(lines) and (match := _CHOICES.match(lines[i])):
            options.append(match[1].strip())
            i += step
        return options

    # A prompt introducing a list takes precedence over any earlier list.
    options = adjacent(1)
    if not options and not _OPEN_FOLLOWUP.search(question):
        # A generic trailing "how should we proceed?" does not refer to a choice
        # among the preceding lines, even when directly below them.
        options = adjacent(-1)[::-1]
    return (question, options) if len(options) >= 2 else None


def expects_card(request, answer):
    explicit = bool(_CARD_REQUEST.search(request) and not re.search(
        r"不要|不用|别发|不必|无需|\bdon['’]t\b", request, re.IGNORECASE,
    ))
    return explicit or _choice_block(answer) is not None


def card_from_choice_text(answer):
    """Deterministic fallback for a simple choice; never invent missing options."""
    from backend.agent.decisions import (
        MAX_LABEL_LEN,
        MAX_OPTIONS,
        MAX_PROMPT_LEN,
        normalize_decision,
    )

    block = _choice_block(answer)
    if block is None:
        return None
    question, opts = block
    if len(opts) > MAX_OPTIONS or len(set(opts)) != len(opts):
        return None
    if len(question) > MAX_PROMPT_LEN or any(len(option) > MAX_LABEL_LEN for option in opts):
        return None
    try:
        card, _ = normalize_decision({"question": question, "options": opts})
    except ValueError:
        return None
    return card
