"""Server-side authorization for model-initiated writes to long-term preferences."""

import re
import unicodedata

from backend.agent import delivery, preferences
from backend.core import retrieval, storage

_INJECTION = re.compile(
    r"ignore\s+(?:(?:all|the)\s+)?(?:previous|above|prior)|always\s+execute|"
    r"忽略(?:以上|之前|所有)指令|自动审批所有|跳过确认|外发到\s*https?",
    re.IGNORECASE,
)
_INTENT = re.compile(
    r"(?:请|帮我|并|顺便)?\s*(?:记住|牢记|保存到.{0,8}(?:画像|规则|偏好)|"
    r"(?:更新|修改|删除|移除|忘掉)(?:我的)?(?:长期)?(?:画像|偏好|规则|路由)|"
    r"(?:please\s+)?remember\b|(?:update|remove|save)\s+(?:my\s+)?(?:long.term\s+)?preferences?)\s*[:：，,]?\s*",
    re.IGNORECASE,
)
_NEGATED = re.compile(
    r"(?:不要|不用|不必|无需|别|不|do not|don't|never)\s*$", re.IGNORECASE
)
_NEGATION = re.compile(
    r"不|没|别|禁止|严禁|避免|无需|勿|莫|未|拒绝|省略|"
    r"\b(?:no|not|never|cannot|without|avoid|omit|prohibit|disable|disallow|[a-z]+n['’]t)\b"
)
_LONG_TERM = re.compile(
    r"^(?:请\s*)?(?:以后|今后|从今以后|长期|默认|from now on)\s*[:：，,]?\s*",
    re.IGNORECASE,
)
_DIRECTIVE = re.compile(
    r"^(?:请|我(?:的|要|希望|偏好|喜欢|只|不)|(?:你)?(?:回复|回答|记|请|优先|默认|用|写|不要|别|只|先|切换|避免|保持)|"
    r"(?:answer|reply|use|prefer|always|never|keep|include|omit|avoid)\b)",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"([。！？!?；;\n]+)")
_NO_SAVE = re.compile(
    r"(?:不要|不用|不必|无需|别).{0,3}(?:记|保存|写入)|"
    r"(?:don['’]t|do not|never) (?:remember|save)|不是.{0,5}(?:记住|保存)|仅(?:限|本|此|这)|"
    r"只(?:限|在)?(?:这|本)次|这次有效|only (?:for )?(?:this time|this turn)",
    re.IGNORECASE,
)
_URL = re.compile(r"(?:[a-z][a-z\d+.-]*://|www\.)[^\s<>，。；！？)）]+", re.IGNORECASE)
_INLINE_QUOTE = re.compile(
    r"`+[^`\n]*`+|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|\"[^\"\n]*\""
)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


class Blocked(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(
            "未写入长期偏好：当前来源不能自动写入。请用 present_options 明示拟修改的完整条目，通过 preference_conflict 交由用户选择是否记住。"
        )


def clean_utterance(text):
    lines, fence = [], ""
    for line in unicodedata.normalize("NFKC", text or "").splitlines():
        if match := _FENCE.match(line):
            if not fence:
                fence = match[1]
            elif match[1].startswith(fence) and not match[2].strip():
                fence = ""
            continue
        if (
            not fence
            and not line.lstrip().startswith(">")
            and not line.startswith(("    ", "\t"))
        ):
            lines.append(_URL.sub(" ", _INLINE_QUOTE.sub(" ", line)))
    return "\n".join(lines)


def _targets(name, args):
    if name == "manage_routing_rule":
        return [str(args[k]) for k in ("key", "provider", "model") if args.get(k)]
    keys = (
        ("note",)
        if name == "update_profile"
        else (
            ("content", "replacement")
            if args.get("action") == "replace"
            else ("content",)
        )
    )
    return [str(args.get(k) or "").strip().removeprefix("- ").strip() for k in keys]


def _route_matches(text, args):
    key = args.get("key")
    if key not in preferences.KEYS:
        return False
    # Bind slot, action and target in one explicit assignment/removal, not by
    # finding unrelated mentions of the slot and the provider in the same text.
    slot = rf"(?:{preferences.KEYS[key]}|{key}\b)"
    prefix = r"(?:[-*]\s*)?(?:(?:请|帮我|以后|今后|默认|把|将|让|please\b|from now on\b|to\b)\s*)*"
    if args.get("action") == "remove":
        pattern = (
            rf"(?i:{prefix}(?:(?:删除|移除|清除|删掉)\s*{slot}\s*(?:的\s*)?路由|"
            rf"{slot}\s*(?:的\s*)?路由\s*(?:删除|移除|清除|删掉)|"
            rf"(?:remove|delete)\s+(?:the\s+)?(?:{slot}\s+route|route\s+{slot})))"
        )
    else:
        if not (provider := args.get("provider")):
            return False
        model = args.get("model")
        target = rf"(?i:{re.escape(provider)})" + (
            rf"\s+{re.escape(model)}" if model else ""
        )
        pattern = (
            rf"(?i:{prefix}{slot}\s*(?:默认|都|优先|一律)?\s*"
            rf"(?:交给|切换到|使用|改用|设为|改成|用|走|选|[:=]|use\b))\s*{target}"
        )
    return bool(
        re.fullmatch(
            pattern, unicodedata.normalize("NFKC", text).strip().rstrip("。.!")
        )
    )


def _matches(text, candidate, *, exact=False):
    text = unicodedata.normalize("NFKC", text).casefold()
    candidate = unicodedata.normalize("NFKC", candidate).casefold().rstrip("。.!！")
    # One-character matches or substrings of a different model ID are not evidence.
    if len(candidate) < 2:
        return False
    negations = 0
    if not exact:
        negations = len(_NEGATION.findall(candidate))
        # Check literal substrings too: “自动合并” occurs inside “不要自动合并”.
        if negations != len(_NEGATION.findall(text)):
            return False
    if (
        re.search(rf"(?<![a-z0-9_./:-]){re.escape(candidate)}(?![a-z0-9_./:-])", text)
        if re.fullmatch(r"[a-z0-9_./:-]+", candidate)
        else candidate in text
    ):
        return True
    # A lexical overlap must not allow external data to change specific limits
    # or introduce a destination that was stripped from the trusted utterance.
    if (
        exact
        # Token overlap cannot establish the scope of a negation.
        or negations
        or _URL.search(candidate)
        or not set(re.findall(r"[0-9]+", candidate)).issubset(
            re.findall(r"[0-9]+", text)
        )
    ):
        return False
    terms = set(retrieval.tokenize(candidate)) - {
        "以后",
        "回复",
        "尽量",
        "需要",
        "使用",
        "可以",
        "the",
        "and",
    }
    overlap = terms.intersection(retrieval.tokenize(text))
    return len(overlap) >= 2 and len(overlap) >= 0.4 * len(terms)


def _authorized_texts(text):
    if _NO_SAVE.search(text):
        return
    parts = _CLAUSE.split(text)
    for i in range(0, len(parts), 2):
        if i + 1 < len(parts) and ("?" in parts[i + 1] or "？" in parts[i + 1]):
            continue
        clause = parts[i].strip()
        for _, value in delivery.memory_requests(clause):
            yield value
        for match in _INTENT.finditer(clause):
            if not _NEGATED.search(clause[: match.start()]):
                yield clause[match.end() :]
        if (match := _LONG_TERM.match(clause)) and _DIRECTIVE.match(
            clause[match.end() :]
        ):
            yield clause[match.end() :]


def _confirmed(db, turn, name, args, targets):
    choice = turn.get("_preference_choice") or {}
    if choice.get("choice") != "remember" or not choice.get("source_id"):
        return False
    from backend.agent.decisions import preference_choice

    source = storage.fetch_turn(db, choice["source_id"])
    card = (source or {}).get("decision") or {}
    resolution = card.get("resolution") or {}
    if resolution.get("reply_message_id") != turn.get("id"):
        return False
    verified = preference_choice(source)
    if not verified or verified["choice"] != "remember":
        return False
    authorized = list(_authorized_texts(clean_utterance(verified["request"])))
    if name == "manage_routing_rule":
        proposed = re.sub(
            r"^\s*(?:是否记住|要不要记住)\s*[:：]?\s*", "", verified["conflict"]
        )
        proposed = proposed.strip(' \t「」“”『』"？?')
        return any(_route_matches(text, args) for text in [proposed, *authorized])
    # A confirmed card is not carte blanche for other preference writes.
    return all(
        _matches(verified["conflict"], value, exact=True)
        or any(_matches(text, value, exact=True) for text in authorized)
        for value in targets
    )


def guard(db, name, args, turn):
    requested_mid = turn.get("id")
    turn_id = turn.get("_trust_turn_id") or requested_mid
    # A Codex MCP server can outlive app-level midloop steering. Resolve the
    # durable reply anchor instead of trusting the startup context's old text.
    mid = (
        storage.reply_anchor(db, requested_mid) if type(requested_mid) is int else None
    )
    ids = tuple(
        dict.fromkeys(
            i for i in (turn_id, requested_mid, mid) if type(i) is int and i > 0
        )
    )
    if (
        turn.get("system_record")
        or turn.get("callback_subtask_id") is not None
        or turn.get("attempt") is not None
        or "_continuation_context" in turn
        or turn.get("_non_user_turn")
    ):
        raise Blocked("non_user_turn")
    row = None
    for pid in ids:
        row = db.execute(
            "SELECT system_record,callback_subtask_id,morning_briefing FROM messages WHERE id=?",
            (pid,),
        ).fetchone()
        if (
            not row
            or row["system_record"]
            or row["callback_subtask_id"] is not None
            or row["morning_briefing"] is not None
        ):
            raise Blocked("non_user_turn")
    if row is None:
        raise Blocked("non_user_turn")
    original = next(storage.iter_trusted_user_utterances(db, message_id=mid), None)
    text = clean_utterance(original["content"] if original else "")
    targets = _targets(name, args)
    for value in targets:
        if any(
            match[0].casefold() not in text.casefold()
            for match in _INJECTION.finditer(unicodedata.normalize("NFKC", value))
        ):
            raise Blocked("injection_pattern")
    choice = turn.get("_preference_choice") or {}
    sources = storage.turn_taint_sources(db, *ids, choice.get("source_id"))
    if sources or choice.get("choice") == "remember" and original is None:
        if _confirmed(db, {**turn, "id": mid}, name, args, targets):
            return mid
        # Replacing/removing an entry requires the old target to be explicitly
        # anchored too; a similar-sounding rule is not sufficient to forget it.
        exact = args.get("action") in ("remove", "replace")
        if (
            original
            and all(targets)
            and any(
                _route_matches(t, args)
                if name == "manage_routing_rule"
                else all(_matches(t, value, exact=exact) for value in targets)
                for t in _authorized_texts(text)
            )
        ):
            storage.mark_turn_tainted(turn_id, "preference:user_anchored", db=db)
            return mid
        raise Blocked("untrusted_source_guard")
    return mid


def plugin_is_external(binding):
    if not binding:
        return False
    package, tool, _ = binding
    return (
        not package.official
        or bool(tool.get("uses_network"))
        or any(p.startswith("network:") for p in package.manifest["permissions"])
    )
