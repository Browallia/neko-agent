import re
from datetime import date, datetime, timedelta

from backend.core import events, storage
from backend.core.storage import database, propose_memory

POLL_SECONDS = 30
CATCH_UP = timedelta(minutes=15)
LOCAL_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
)

_MAX_SUMMARY_CHARS = 30
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_URL_RE = re.compile(r"https?://\S+")
_MARKUP_RE = re.compile(r"[*_~#>]+")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.)、])\s*")

# Conversational / reminder wrappers that obscure the actual action.
_LEADING_FILLER_RE = re.compile(
    r"^(?:"
    r"(?:你好|嗨|哈喽|喂|哎|嗯|那个|对了|顺便|麻烦|劳驾|请问|可以的话|有空|记得|别忘了|别忘|不要忘|千万别忘|务必|帮我|帮忙|请帮我|请你|请|能不能|可不可以|麻烦你|我想|我要|我需要|需要|准备|打算|计划|加个待办|记个待办|建个待办|添加待办|新建待办|创建待办|设个提醒|定个提醒|提醒我|提醒一下|待办事项|待办)"
    r"[\s,，:：、。!！?？~～-]*"
    r")+",
)
_LEADING_TIME_RE = re.compile(
    r"^(?:(?:今天|明天|后天|大后天|今晚|明早|明晚|下周[一二三四五六日天]?|本周[一二三四五六日天]?|周[一二三四五六日天]|星期[一二三四五六日天]|(?:\d{1,2}月\d{1,2}[日号])|(?:\d{1,2}[:：]\d{2})|(?:\d{1,2}点(?:半|\d{1,2}分)?)|上午|下午|中午|早上|晚上|凌晨)\s*[,，、:：]?\s*)+",
)
_TRAILING_FILLER_RE = re.compile(
    r"[\s,，。!！?？~～]*(?:谢谢|感谢|辛苦了|好不好|行不行|可以吗|吗|吧|呀|啊|哦|喔|哈|呢|一下|一下下)+[\s,，。!！?？~～]*$"
)
_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
_VAGUE_PRONOUN_RE = re.compile(r"^(?:这个|那个|这事|那事|这件事|那件事|它|搞定这个|处理一下这个|看一下这个|修一下这个|改一下这个)$")


def normalize_due_at(value):
    if value is None:
        return None
    if isinstance(value, str) and LOCAL_TIME.fullmatch(value):
        try:
            return datetime.fromisoformat(value).isoformat(timespec="seconds")
        except ValueError:
            pass
    raise ValueError("due_at 须为系统本地时间，格式 YYYY-MM-DD HH:MM[:SS]")


def _clean_plain(text: str | None) -> str:
    if not isinstance(text, str):
        return ""
    s = _CODE_FENCE_RE.sub(" ", text)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _URL_RE.sub(" ", s)
    s = _MARKUP_RE.sub(" ", s)
    s = _BULLET_PREFIX_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _trim_summary(text: str, limit: int = _MAX_SUMMARY_CHARS) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip(" ,，。；;：:、!！?？~～-")
    if len(s) <= limit:
        return s
    # Prefer cutting at a natural comma/space boundary near the limit.
    cut_window = s[:limit]
    for sep in ("，", ",", "、", "：", ":", " "):
        idx = cut_window.rfind(sep)
        if idx >= max(8, limit // 2):
            candidate = cut_window[:idx].rstrip(" ,，。；;：:、")
            if candidate:
                return candidate + "…"
    return s[: limit - 1].rstrip(" ,，。；;：:、") + "…"


def normalize_summary(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = _clean_plain(value)
    if not cleaned:
        return None
    return _trim_summary(cleaned, _MAX_SUMMARY_CHARS)


def summarize_todo(
    content: str | None,
    explicit_summary: str | None = None,
    *,
    context_hint: str | None = None,
) -> str:
    """Return a concise, self-contained 10-30 char summary for a todo item.

    Always returns a readable non-empty string if content has any text.
    """
    explicit = normalize_summary(explicit_summary)
    if explicit:
        return explicit

    plain = _clean_plain(content)
    if not plain:
        hint = _clean_plain(context_hint)
        return _trim_summary(hint) if hint else ""

    # Split into sentences/clauses and pick the first substantive one.
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(plain) if c.strip()]
    best = ""
    for clause in clauses:
        cand = clause
        # Strip leading conversational/reminder fillers iteratively.
        for _ in range(3):
            next_cand = _LEADING_FILLER_RE.sub("", cand).strip()
            if next_cand == cand:
                break
            cand = next_cand
        # Strip trailing polite/interrogative particles.
        cand = _TRAILING_FILLER_RE.sub("", cand).strip(" ,，:：、")
        # If leading filler stripped everything, keep original clause.
        if not cand:
            continue
        # If a time phrase sits at the very front AND substantial action follows it,
        # keep the action concise while preserving time when short enough.
        without_time = _LEADING_TIME_RE.sub("", cand).strip()
        if without_time and len(cand) > _MAX_SUMMARY_CHARS and len(without_time) >= 4:
            cand = without_time
        # Also remove another pass of filler that may have followed the time phrase
        # (e.g. "明天下午记得帮我取快递" -> after time strip -> "记得帮我取快递" -> "取快递").
        if without_time and len(without_time) >= 4:
            stripped_after_time = _LEADING_FILLER_RE.sub("", without_time).strip()
            if stripped_after_time and len(stripped_after_time) >= 4:
                time_prefix = cand[: len(cand) - len(without_time)].strip()
                combined = f"{time_prefix}{stripped_after_time}" if time_prefix and len(time_prefix) + len(stripped_after_time) <= _MAX_SUMMARY_CHARS else stripped_after_time
                cand = combined
        cand = _TRAILING_FILLER_RE.sub("", cand).strip(" ,，:：、")
        if cand:
            best = cand
            break

    if not best:
        best = _TRAILING_FILLER_RE.sub("", plain).strip(" ,，:：、") or plain

    # If the clause is still a vague demonstrative ("帮我修一下这个" -> "修一下这个")
    # and we have a context hint (e.g. topic title or quoted message), combine them.
    hint = _clean_plain(context_hint)
    if hint and (len(best) <= 6 or _VAGUE_PRONOUN_RE.match(best) or any(p in best for p in ("这个", "那个", "这事", "这件事"))):
        hint_short = _trim_summary(hint, 16).rstrip("…")
        if hint_short and hint_short not in best:
            replaced = re.sub(r"(?:这件事|那件事|这个|那个|这事|那事)", hint_short, best, count=1)
            if replaced != best:
                best = replaced
            else:
                best = f"{best}（{hint_short}）"

    return _trim_summary(best, _MAX_SUMMARY_CHARS)


def find_active(db, content, due_at):
    # An explicit time can fill an existing untimed task. Distinct times are distinct tasks.
    return db.execute(
        """SELECT t.source_msg_id, t.due_at, t.summary
           FROM tasks t JOIN messages m ON m.id=t.source_msg_id
           WHERE t.status='todo' AND trim(m.content)=:content
             AND (:due_at IS NULL OR t.due_at IS NULL OR t.due_at=:due_at)
           ORDER BY (t.due_at=:due_at) DESC, t.source_msg_id DESC LIMIT 1""",
        {"content": content, "due_at": due_at},
    ).fetchone()


def set_due_at(db, mid, due_at):
    return db.execute(
        """UPDATE tasks SET due_at=?,
               reminded_at=CASE WHEN due_at IS ? THEN reminded_at END
           WHERE source_msg_id=?""",
        (due_at, due_at, mid),
    )


def set_summary(db, mid, summary):
    normalized = normalize_summary(summary)
    return db.execute(
        "UPDATE tasks SET summary=? WHERE source_msg_id=?",
        (normalized, mid),
    )


def set_status(db, mid, status):
    now = datetime.now().isoformat(timespec="seconds")
    return db.execute(
        """UPDATE tasks SET status=?,
               completed_at=CASE WHEN ?='done' THEN
                   CASE WHEN status='done' THEN coalesce(completed_at, ?) ELSE ? END
               END
           WHERE source_msg_id=?""",
        (status, status, now, now, mid),
    )


def purge_completed(db, today: date):
    removed = db.execute(
        """DELETE FROM tasks WHERE status='done' AND coalesce(
               substr(completed_at,1,10),
               (SELECT substr(created_at,1,10) FROM messages WHERE id=tasks.source_msg_id)
           ) < ? RETURNING source_msg_id""",
        (today.isoformat(),),
    ).fetchall()
    if removed:
        propose_memory(db, "daily")
        for row in removed:
            db.notify("message", row["source_msg_id"])
        db.notify("briefing")
        db.notify("topics")


def dispatch_due(now: datetime):
    if now.tzinfo is not None:
        now = now.astimezone().replace(tzinfo=None)
    if not events.has_domain_listeners("todo.due"):
        return
    timestamp = now.isoformat(timespec="seconds")
    since = (now - CATCH_UP).isoformat(timespec="seconds")
    with database() as db:
        if not storage.begin_scheduler_write(db):
            return
        candidates = db.execute(
            """SELECT t.source_msg_id AS task_id, t.due_at, t.summary, m.content, m.domain
               FROM tasks t JOIN messages m ON m.id=t.source_msg_id
               WHERE t.status='todo' AND t.due_at IS NOT NULL
                 AND t.reminded_at IS NULL AND t.due_at BETWEEN ? AND ?
               ORDER BY t.due_at, t.source_msg_id LIMIT 32""",
            (since, timestamp),
        ).fetchall()
        for row in candidates:
            mid, due_at = row["task_id"], row["due_at"]
            if db.execute(
                "UPDATE tasks SET reminded_at=? WHERE source_msg_id=? AND reminded_at IS NULL",
                (timestamp, mid),
            ).rowcount:
                payload = dict(row)
                payload["summary"] = summarize_todo(
                    payload.get("content"), payload.get("summary")
                )
                db.notify_domain(
                    "todo.due",
                    {**payload, "day": due_at[:10], "dedup_key": f"todo:{mid}:{due_at}"},
                )
