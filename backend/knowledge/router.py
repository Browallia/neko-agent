import re

from backend.core import i18n
from backend.safety.secret_detector import SECRET as SECRET

LABELS = {"life": "生活", "daily": "日常", "work": "工作", "stock": "股票"}

STOCK = re.compile(
    r"股票|股价|证券|大涨|涨停|跌停|股市|[港美A个持]股|基金|投资|自选|买入|卖出|建仓|持仓|加仓|减仓|清仓|仓位|"
    r"追高|追涨|回调|满仓|止损|止盈|行情|大盘|财报|估值|沪深|茅台|宁德时代|英伟达|"
    r"(?:关注|分析|观察)\s*[A-Z]{2,5}\b|\b(?:stocks?|trading|portfolio|investing|dividends?)\b",
    re.IGNORECASE,
)
WORK = re.compile(
    "工作|项目|客户|会议|团队|开会|例会|周会|需求|同事|老板|汇报|周报|日报|代码|上线|发布|排期|评审|产品|方案|合同|面试|公司|邮件|加班|开发|测试|交付|部署|PPT|bug|harness|agent|调研"
    r"|\b(?:work|projects?|clients?|meetings?|deployments?|code review)\b",
    re.IGNORECASE,
)
TODO = re.compile(r"待办|\b(?:to-?dos?|tasks?)\b", re.IGNORECASE)
REMINDER = re.compile(r"提醒我|待办|别忘了|\b(?:remind me|to-?do|don['’]t forget)\b", re.IGNORECASE)
TASK = re.compile(REMINDER.pattern + r"|提醒|记得|别忘|计划|安排|打卡|每天|每周|闹钟|\breminders?\b", re.IGNORECASE)
HEALTH = re.compile(
    r"健康|步数|睡眠|睡了|体重|血压|体检|医院|跑步|运动|健身|疼|肩|生病|感冒|\b(?:health|sleep|workout|blood pressure)\b", re.IGNORECASE
)
PERSON = re.compile("爸爸|妈妈|家人|生日|纪念日|父母|孩子")
LIFE = re.compile(
    "生活|饮食|早餐|午餐|晚餐|早饭|午饭|晚饭|吃了|电影|餐厅|咖啡|奶茶|旅行|旅游|喜欢|偏好|过敏|购物|超市|买了|消费|记账|支出|房租|打车"
)
MONEY = re.compile(
    r"(?:花了?|支出|消费|支付|付款|¥|￥)\s*(\d+(?:\.\d{1,2})?)|(\d+(?:\.\d{1,2})?)\s*[元块]"
)
SUGGESTED_SPACE_SLUG = re.compile(r"topic-[a-f0-9]{12}")


def space_keywords(space):
    # Suggested spaces store comma-separated phrases. Manual spaces also accept spaces.
    separators = (
        r"[,，、;；]+"
        if SUGGESTED_SPACE_SLUG.fullmatch(space.get("slug", ""))
        else r"[,，、;；\s]+"
    )
    return [
        word.strip()
        for word in re.split(separators, space.get("keywords") or "")
        if word.strip()
    ]


def matches_keyword(text, word):
    text, word = text.casefold(), word.casefold()
    if word and word.isascii() and word[0].isalnum() and word[-1].isalnum():
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])", text))
    return word in text


def keyword_match(text, spaces):
    matches = [
        (len(word), s["slug"])
        for s in spaces
        if not s.get("archived")
        for word in [s.get("name", ""), *space_keywords(s)]
        if word
        and (
            matches_keyword(text, word)
            if SUGGESTED_SPACE_SLUG.fullmatch(s["slug"])
            else word.casefold() in text.casefold()
        )
        and (not s.get("builtin") or word != LABELS.get(s["slug"]))
    ]
    return max(matches, key=lambda x: x[0], default=(0, None))[1]


def classify(text, spaces=None, preferred=None):
    """Offline/rule-only fallback classifier. Returns None when nothing clearly matches.

    Note: ``daily`` is NOT a catch-all fallback bucket. Casual chat or unmatched turns
    stay unassigned (``None`` / 仅聊天) rather than being forced into ``daily``.
    """
    if spaces is None:
        return builtin(text)
    active = [dict(s) for s in spaces if not dict(s).get("archived")]
    ids = {s["slug"] for s in active}
    key = keyword_match(text, active) or preferred or builtin(text)
    if key and key in ids:
        return key
    return None


def builtin(text):
    if STOCK.search(text):
        return "stock"
    if REMINDER.search(text):
        return "daily"
    if WORK.search(text):
        return "work"
    if TASK.search(text):
        return "daily"
    if any(pattern.search(text) for pattern in (HEALTH, PERSON, LIFE, MONEY)):
        return "life"
    return None


def record(db, mid, domain, text, *, allow_task: bool = True):
    """File an offline record and render its receipt independently of classification."""
    if not domain:
        return ""

    if domain == "life":
        match = MONEY.search(text)
        amount = next(filter(None, match.groups())) if match else None
        category = (
            "expense"
            if amount
            else "health"
            if HEALTH.search(text)
            else "person"
            if PERSON.search(text)
            else "note"
        )
        db.execute("INSERT OR REPLACE INTO life_logs VALUES (?,?,?)", (mid, category, amount))
        if amount:
            return i18n.ui_text(db, "record.expense", amount=amount)
        return i18n.ui_text(db, "record.life")
    if domain == "stock":
        symbol = re.search(
            r"(?<!\d)\d{5,6}(?!\d)|(?<![A-Za-z])[A-Z]{2,5}(?![A-Za-z])", text
        )
        db.execute(
            "INSERT OR REPLACE INTO trade_journal VALUES (?,?)",
            (mid, symbol[0] if symbol else None),
        )
        return i18n.ui_text(db, "record.stock")
    if domain == "work":
        db.execute("INSERT OR IGNORE INTO work_notes VALUES (?)", (mid,))
        return i18n.ui_text(db, "record.work")
    if domain not in LABELS:
        db.execute("INSERT OR IGNORE INTO daily_notes VALUES (?)", (mid,))
        return i18n.ui_text(db, "record.space")
    if allow_task and (TASK.search(text) or re.search("明天|后天|下周|今晚", text)):
        from backend.core import todos as _todos

        summary = _todos.summarize_todo(text)
        db.execute(
            "INSERT OR IGNORE INTO tasks(source_msg_id, status, summary) VALUES (?, 'todo', ?)",
            (mid, summary or None),
        )
        return i18n.ui_text(db, "record.todo")
    if not db.execute(
        "SELECT 1 FROM tasks WHERE source_msg_id=?", (mid,)
    ).fetchone():
        db.execute("INSERT OR IGNORE INTO daily_notes VALUES (?)", (mid,))
    return i18n.ui_text(db, "record.daily")
