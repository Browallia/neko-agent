import json
from datetime import date, timedelta

from backend.core import storage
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


def evaluate_guardian(db, user_text, space_slug):
    if storage.reminders_muted():
        return None
    m = rhythm(db)
    sleep = m["sleep_hours"]
    short = sleep is not None and sleep < 6
    intro = f"最近睡眠只有 {sleep:g} 小时，" if short else ""
    base = {"metrics": m, "tags": tags(m), "wiki_page_id": None, "title": ""}
    matched = wiki.terms(user_text)
    for p in db.execute(
        """SELECT id,title,summary,discipline_rule,conflict_note,timeline_json FROM wiki_pages
        ORDER BY (space_slug=?) DESC,updated_at DESC""",
        (space_slug,),
    ):
        if not (
            p["title"] in user_text
            or wiki.terms(p["title"]) & matched
            or any(
                entity.casefold() in user_text.casefold()
                for entry in json.loads(p["timeline_json"])
                for entity in entry.get("entities", [])
                if len(entity) >= 2 and not entity.isdecimal()
            )
            or (wiki.terms(p["summary"]) & matched and wiki.market_symbol(user_text))
        ):
            continue
        rule = p["discipline_rule"] or p["summary"]
        if wiki.contrary(rule, user_text) or p["conflict_note"]:
            return dict(
                base,
                wiki_page_id=p["id"],
                title=p["title"],
                message=intro + f"你曾写下「{rule[:72]}」。要不要先对照一下再决定？",
            )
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
