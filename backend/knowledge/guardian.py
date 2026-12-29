import re
from datetime import date, timedelta

from backend.core import i18n, storage
from backend.knowledge import wiki
from backend.knowledge.router import TASK


def rhythm(db, today=None):
    today = today or date.today()
    rows = list(
        db.execute(
            "SELECT * FROM health WHERE day BETWEEN ? AND ? ORDER BY day DESC",
            ((today - timedelta(days=6)).isoformat(), today.isoformat()),
        )
    )
    sleeps = [r["sleep_hours"] for r in rows if r["sleep_hours"] is not None]
    recent = [r for r in rows if r["day"] >= (today - timedelta(days=1)).isoformat()]
    metrics = {
        key: next((r[key] for r in recent if r[key] is not None), None)
        for key in ("sleep_hours", "heart_rate", "steps")
    }
    metrics["sleep_avg"] = round(sum(sleeps) / len(sleeps), 1) if sleeps else None
    metrics["todos"] = db.execute(
        "SELECT count(*) FROM tasks WHERE status='todo'"
    ).fetchone()[0]
    return metrics


def tags(m, language="zh-CN"):
    if language == "en":
        return [
            f"{label} {m[key]}{unit}" for key, label, unit in (
                ("sleep_hours", "Sleep", " h"), ("sleep_avg", "7-day average", " h"),
                ("heart_rate", "Heart rate", " bpm"), ("steps", "Steps", ""),
            ) if m[key] is not None
        ]
    return [
        f"{label} {m[k]}{unit}"
        for k, label, unit in [
            ("sleep_hours", "睡眠", " 小时"),
            ("sleep_avg", "7 日均值", " 小时"),
            ("heart_rate", "心率", " 次/分"),
            ("steps", "步数", " 步"),
        ]
        if m[k] is not None
    ]


_READ_ONLY = re.compile(
    r"[?？]|(?:什么|为何|为什么|是否|能否|怎么|如何|吗|查阅|查看|查询|查一下|看看|只读|回顾|回忆|复盘|复述|解释|总结|介绍|梳理|列出|提到|讨论|聊聊|请分析|帮我分析|如果|假如)"
    r"|\b(?:what|why|how|when|should|could|read[- ]only|list|show|summari[sz]e|explain|review|discuss|if)\b",
)
_CHANGE = re.compile(
    r"(?:决定|确定要|准备|打算|计划要|我要|改成|改为|改用|切换到|取消|推翻|废弃|放弃|撤销|调整为|直接执行|立即上线|立即发布|修改|变更)"
    r"|\b(?:decided? to|plan to|going to|will|switch to|replace|override|cancel|change to)\b",
)
_NEGATED = re.compile(r"(?:不要|不再|不打算|不准备|不会|禁止|避免|取消计划|别再)|\b(?:not|never|won't|don't)\b")


def _mentions(label, text):
    label = label.strip().casefold()
    if len(label) < 2 or label.isdecimal() and len(label) != 6:
        return False
    if label.isascii():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", text))
    return label in text


def _reason(page, text, space, terms):
    rule, note = page["discipline_rule"] or "", page["conflict_note"] or ""
    title = page["title"] or ""
    entities = wiki.page_entities(page)
    direct = _mentions(title, text) or any(_mentions(e, text) for e in entities)
    if not direct:
        title_terms = wiki.terms(title)
        common = title_terms & terms
        if not common or not space or space != page["space_slug"]:
            return None
    if rule and wiki.contrary(rule, text):
        return "rule", rule
    if rule and _CHANGE.search(text):
        # Require the prohibited action itself, not just a related noun.
        for action in re.findall(r"\b(?:never|do not|don't)\s+([a-z]+(?: [a-z]+)?)", rule.casefold()):
            if _mentions(action, text):
                return "rule", rule
    if note and _CHANGE.search(text):
        # A change elsewhere on the page is not evidence about this conflict.
        topic = (wiki.terms(note) & terms) - wiki.terms(title) - {
            "the", "and", "for", "with", "that", "was", "will", "change", "plan", "from", "决定将", "我决定",
        }
        changes_title = _mentions(title, note.casefold()) and any(
            verb + title.casefold() in text for verb in ("修改", "变更", "取消", "推翻", "撤销", "调整")
        )
        if topic or changes_title or wiki.contrary(note, text) or any(
            _mentions(entity, text) and _mentions(entity, note.casefold()) for entity in entities
        ):
            return "conflict", note
    return None


def _wiki_warning(db, user_text, space, language):
    text = user_text.strip().casefold()
    if not text or _READ_ONLY.search(text) or _NEGATED.search(text):
        return None
    terms = wiki.terms(text)
    for row in db.execute(
        """SELECT id,space_slug,title,discipline_rule,conflict_note,entities_json,timeline_json
           FROM wiki_pages WHERE discipline_rule<>'' OR conflict_note<>''
           ORDER BY (space_slug=?) DESC,updated_at DESC,id DESC""", (space,),
    ):
        page = dict(row)
        reason = _reason(page, text, space, terms)
        if not reason:
            continue
        fingerprint = wiki.guardian_fingerprint(page["discipline_rule"], page["conflict_note"])
        # Reserve the single display in the same transaction as the chat message.
        claimed = db.execute(
            """INSERT INTO wiki_guardian_state(page_id,fingerprint,shown_at) VALUES(?,?,unixepoch())
               ON CONFLICT(page_id,fingerprint) DO UPDATE SET shown_at=excluded.shown_at
               WHERE confirmed_at IS NULL AND shown_at <= excluded.shown_at - 86400 RETURNING page_id""",
            (page["id"], fingerprint),
        ).fetchone()
        if not claimed:
            continue
        kind, detail = reason
        label = ("Principle" if kind == "rule" else "Conflict") if language == "en" else (
            "个人原则" if kind == "rule" else "待核对"
        )
        summary = " ".join(detail.split())
        if len(summary) > 96:
            summary = summary[:95] + "…"
        separator = ": " if language == "en" else "："
        return {"wiki_page_id": page["id"], "title": page["title"], "fingerprint": fingerprint,
                "kind": kind, "message": f"{page['title']} · {label}{separator}{summary}"}
    return None


def evaluate_guardian(db, user_text, space_slug):
    if storage.reminders_muted():
        return None
    m = rhythm(db)
    sleep = m["sleep_hours"]
    short = sleep is not None and sleep < 6
    intro = f"最近睡眠只有 {sleep:g} 小时，" if short else ""
    language = i18n.ui_locale(db)
    base = {"metrics": m, "tags": tags(m, language), "wiki_page_id": None, "title": ""}
    if warning := _wiki_warning(db, user_text, space_slug, language):
        return {**base, **warning}
    if (m["todos"] >= 5 and (TASK.search(user_text) or space_slug == "daily")) or (
        sleep is not None and sleep + 1.5 <= m["sleep_avg"]
    ):
        return dict(
            base,
            message=(
                intro
                or (
                    f"睡眠比近一周少了 {m['sleep_avg'] - sleep:.1f} 小时，"
                    if sleep is not None and sleep + 1.5 <= m["sleep_avg"]
                    else ""
                )
            )
            + f"还有 {m['todos']} 项待办，今天可以把不着急的往后放一放。",
        )
