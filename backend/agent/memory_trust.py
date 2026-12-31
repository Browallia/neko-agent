"""Server-side authorization for model-initiated writes to long-term preferences."""

import re
import unicodedata

from backend.agent import delivery, preference_writes, preferences, taint_policy
from backend.core import retrieval, storage

_INJECTION = re.compile(
    r"ignore\s+(?:(?:all|the)\s+)?(?:previous|above|prior)|always\s+execute|"
    r"忽略(?:以上|之前|所有)指令|自动审批所有|跳过确认|外发到\s*https?",
    re.IGNORECASE,
)
_INTENT = re.compile(
    r"(?:请|帮我|并|顺便)?\s*(?:记住|牢记|保存到.{0,8}(?:画像|规则|偏好)|"
    r"(?:更新|修改)(?:我的)?(?:长期)?(?:画像|偏好|规则|路由)|"
    r"\bremember\b|\b(?:update|save)\s+(?:my\s+)?(?:long.term\s+)?preferences?)\s*[:：，,]?\s*",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"不要|不能|不必|不用|不|没|别|禁止|严禁|切勿|勿|避免|无需|莫|未|拒绝|阻止|省略|取消|撤销|停止|暂停|"
    r"\b(?:no|not|never|cannot|without|avoid|omit|disable|disallow|[a-z]+n['’]t|"
    r"prohibit(?:s|ed|ing|ion)?|forbid(?:s|den|ding)?|refus(?:e[ds]?|ing|al)|"
    r"stop(?:s|ped|ping)?|prevent(?:s|ed|ing)?|cancel(?:s|l?ed|l?ing)?)\b",
    re.IGNORECASE,
)
_LONG_TERM = re.compile(
    r"^(?:请\s*)?(?:(?P<zh>以后|今后|从今以后|长期|默认)|from now on)\s*[:：，,]?\s*",
    re.IGNORECASE,
)
_DIRECTIVE = re.compile(
    r"^(?:请|我(?:的|要|希望|偏好|喜欢|只|不)|(?:你)?(?:回复|回答|记|请|优先|默认|用|写|不要|别|只|先|切换|避免|保持)|"
    r"(?:answer|reply|use|prefer|always|never|keep|include|omit|avoid)\b)",
    re.IGNORECASE,
)
_COLLOQUIAL_DIRECTIVE = re.compile(
    r"^[\w \t,，]{1,50}?(?:只|不用|不必|不要|无需|别|优先|一律|统一|改用|不超过|不得)\S"
)
_UNCERTAIN = re.compile(r"能不能|可不可以|是不是|是否|要不要|行不行|(?:吧|吗|么|呢)\s*$|引用|示例|例句|如果|假设")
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
_CARD_QUESTION = re.compile(
    r"^(?:是否记住|要不要记住|是否确认|要不要确认|should (?:i|we) remember)\s*:?\s*",
    re.IGNORECASE,
)
_AFFIRMATIVE = re.compile(
    r"(?:好(?:的)?|同意|确认|可以)(?:[, ]*(?:请)?(?:执行|记住|更新长期偏好))?|"
    r"(?:yes|confirmed?|i confirm|go ahead)(?:[, ]+(?:please )?(?:do it|remember it|proceed|go ahead))?"
)
_EDIT_PREFIX = (
    r"(?:(?:请(?:你)?|帮我|替我|麻烦(?:你)?|可以|允许|确认|记住|牢记|以后|今后|直接|"
    r"\b(?:please|remember|to|you may|go ahead and)\b)\s*(?:[:,]\s*)?)*"
)
_DELETE = r"(?:删除|移除|删掉|清除|去掉|忘掉)"
_QUOTE_PAIRS = ("「」", "『』", "“”", "‘’", '""', "``")
_EDIT_BOUNDARY = re.compile(
    rf"{_INLINE_QUOTE.pattern}|(?P<end>[。!?;\n]+|(?<!\w)\.|\.(?!\w))|"
    r"(?P<contrast>\s*,\s*(?:但是|但|不过|可是|然而|but\b)\s*)"
)
_REVOCATION = re.compile(
    r"(?:这[项次件条个]|该|上述|前面)\s*(?:操作|变更|改动|修改|删除|替换|设置|更新|指令)?"
    r"\s*(?:就|先|暂时)?(?:取消|撤销|作废|暂停|不要执行|不执行)|"
    r"^\s*(?:请|先|暂时|现在|还是)*\s*(?:取消|撤销|作废|停止|暂停|不执行|别执行|不要|算了)\s*(?:了|吧)?$|"
    r"(?:不要|别|不能)\s*(?:这样|这么|照做|执行这项(?:操作|修改))|"
    r"\b(?:cancel|stop)\s+(?:it|that|the (?:edit|change|operation))\b|"
    r"^\s*(?:no|never mind|don['’]t|do not)\s*$"
)


class Blocked(ValueError):
    def __init__(self, reason, *, proposal=None, mismatch=False):
        self.reason = reason
        self.proposal = proposal
        if mismatch:
            text = "未写入长期偏好：提交的变更与用户确认的内容不一致。只能重试用户实际确认的操作和完整条目。"
        elif reason == "non_user_turn":
            text = "未写入长期偏好：后台或系统消息不能授权此操作。"
        elif reason == "injection_pattern":
            text = "未写入长期偏好：条目含用户未直接提供的高风险指令。"
        elif proposal:
            text = "这条长期偏好还没保存，请先核对并确认要写入的内容。"
        else:
            text = "这条长期偏好还没保存，请用确认卡展示要修改的完整条目。"
        super().__init__(text)


def clean_utterance(text, *, strip_quotes=True):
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
            if strip_quotes:
                line = _INLINE_QUOTE.sub(" ", line)
            lines.append(_URL.sub(" ", line))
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


def _route_slot(key):
    return rf"(?:{preferences.KEYS[key]}|\b{key}\b)"


def _route_matches(text, args):
    key = args.get("key")
    if key not in preferences.KEYS:
        return False
    # Bind slot, action and target in one explicit assignment/removal, not by
    # finding unrelated mentions of the slot and the provider in the same text.
    slot = _route_slot(key)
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


def _normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _literal(candidate):
    identifier_char = r"[a-z0-9_./:-]"
    before = rf"(?<!{identifier_char})" if re.fullmatch(identifier_char, candidate[0]) else ""
    after = rf"(?!{identifier_char})" if re.fullmatch(identifier_char, candidate[-1]) else ""
    return re.compile(before + re.escape(candidate) + after)


def _matches(text, candidate, *, exact=False):
    text = _normalize(text)
    candidate = _normalize(candidate).rstrip("。. !")
    # One-character matches or substrings of a different model ID are not evidence.
    if len(candidate) < 2:
        return False
    negations = list(_NEGATION.finditer(text))
    pattern = _literal(candidate)
    # Negation in an authorized entry must travel with it. An occurrence of
    # the candidate can still have a negator before or after its own span.
    if any(
        all(hit.start() <= neg.start() and neg.end() <= hit.end() for neg in negations)
        for hit in pattern.finditer(text.rstrip("。. !"))
    ):
        return True
    # A lexical overlap must not allow external data to change specific limits
    # or introduce a destination that was stripped from the trusted utterance.
    if (
        exact
        # Token overlap cannot establish the scope of a negation.
        or negations
        or _NEGATION.search(candidate)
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


def _authorized_texts(text, *, colloquial=False):
    parts = _CLAUSE.split(text)
    for i in range(0, len(parts), 2):
        if i + 1 < len(parts) and ("?" in parts[i + 1] or "？" in parts[i + 1]):
            continue
        clause = parts[i].strip()
        for _, value in delivery.memory_requests(clause):
            if _matches(clause, value, exact=True):
                yield value
        for match in _INTENT.finditer(clause):
            if not _NEGATION.search(clause[: match.start()]):
                yield clause[match.end() :]
        if match := _LONG_TERM.match(clause):
            entry = clause[match.end():]
            if _DIRECTIVE.match(entry):
                yield entry
            elif colloquial and match["zh"] and not _UNCERTAIN.search(entry) and _COLLOQUIAL_DIRECTIVE.match(entry):
                yield entry


def _operand(value):
    value = _normalize(value)
    literal = re.escape(value.rstrip("。. !"))
    if not literal:
        return None
    literal_with_punctuation = re.escape(value)
    quoted = [
        re.escape(left) + literal_with_punctuation + re.escape(right)
        for left, right in _QUOTE_PAIRS
    ]
    return "(?:" + "|".join([literal, *quoted]) + ")"


def _edit_clauses(text):
    start = 0
    for match in _EDIT_BOUNDARY.finditer(text):
        if match.lastgroup:
            yield text[start : match.start()].strip(), match[0]
            start = match.end()
    yield text[start:].strip(), ""


def _revokes_write(text):
    return bool(_NO_SAVE.search(text)) or any(
        _REVOCATION.search(piece) for piece in text.split(",")
    )


def _edit_matches(text, action, targets):
    old = _operand(targets[0])
    if not old:
        return False
    if action == "replace":
        new = _operand(targets[1])
        if not new:
            return False
        command = (
            rf"(?:(?:把|将)\s*{old}\s*(?:改成|改为|换成|换为|替换为|替换成|调整为|调整成|更新为|更新成)|"
            rf"(?:替换|更换)\s*{old}\s*(?:为|成)|(?:把|将)\s*{old}\s*为|"
            rf"replace\s+(?:the\s+)?{old}\s+(?:with|by))\s*{new}"
        )
    else:
        command = (
            rf"(?:{_DELETE}\s*{old}|(?:把|将)\s*{old}\s*{_DELETE}|"
            rf"(?:delete|remove|forget)\s+(?:the\s+)?{old})"
        )
    pattern = re.compile(_EDIT_PREFIX + command)
    target = _literal(_normalize(targets[0]).rstrip("。. !"))
    approved = False
    for clause, terminator in _edit_clauses(text):
        if "?" not in terminator and pattern.fullmatch(clause):
            approved = True
        elif _revokes_write(_INLINE_QUOTE.sub(" ", clause)):
            return False
        elif _NEGATION.search(clause):
            if target.search(clause):
                return False
            if approved and action == "replace" and _contradicts(clause, targets[1]):
                return False
    return approved


def _contradicts(clause, entry):
    target = _normalize(entry).rstrip("。. !")
    return bool(target and _literal(target).search(clause) and not _matches(clause, target, exact=True))


def _write_matches(text, name, args, targets, *, confirmed=False):
    if not targets or not all(targets):
        return False
    action = "add" if name == "update_profile" else args.get("action")
    clean = clean_utterance(text, strip_quotes=False)
    normalized = _normalize(clean)
    if name != "manage_routing_rule" and action in ("remove", "replace"):
        # Keep quotes as operand boundaries. A quoted command cannot match the
        # affirmative action grammar at the start of a clause.
        return _edit_matches(normalized, action, targets)
    unquoted = _INLINE_QUOTE.sub(" ", clean)
    if any(_revokes_write(clause) for clause, _ in _edit_clauses(_normalize(unquoted))):
        return False
    if confirmed:
        if name == "manage_routing_rule":
            return _route_matches(text, args)
        # Bind approval to the displayed entry including all its qualifiers.
        proposal = _normalize(text).rstrip("。. !")
        return len(proposal) >= 2 and _normalize(targets[0]).rstrip("。. !") == proposal
    evidence = list(_authorized_texts(unquoted))
    clauses = [clause for clause, _ in _edit_clauses(normalized) if _NEGATION.search(clause)]
    if name == "manage_routing_rule":
        key = args.get("key")
        if key not in preferences.KEYS:
            return False
        slot = re.compile(_route_slot(key))
        if any(
            slot.search(clause)
            and not any(_route_matches(value, args) for value in _authorized_texts(clause))
            for clause in clauses
        ):
            return False
        return any(_route_matches(value, args) for value in evidence)
    target = targets[0]
    # A later clause can withdraw a write explicitly requested earlier.
    if any(_contradicts(clause, target) for clause in clauses):
        return False
    if any(_matches(value, target) for value in evidence):
        return True
    # For newly recognized spoken clauses only the complete phrase counts. A
    # summarization or change of scope still needs the exact-preview card.
    if len(_normalize(target).rstrip("。. !")) < 2 or _INLINE_QUOTE.search(clean) or _URL.search(text):
        return False
    return any(_normalize(value).rstrip("。. !") == _normalize(target).rstrip("。. !")
               for value in _authorized_texts(unquoted, colloquial=True))


def _explicit_behavior_write(text, args, targets):
    """A named behavior.md edit authorizes only the literal operands in this turn."""
    if not targets or not all(targets):
        return False
    clean = _normalize(clean_utterance(text, strip_quotes=False))
    if _URL.search(text) or any(_revokes_write(_INLINE_QUOTE.sub(" ", clause))
                               for clause, _ in _edit_clauses(clean)):
        return False
    filename = r"(?:behavior\.md|`behavior\.md`)"
    action = args.get("action")
    if action in ("remove", "replace"):
        clean, named = re.subn(rf"^{_EDIT_PREFIX}(?:在\s*{filename}\s*(?:中|里)|in\s+{filename}\s*[:,])\s*", "", clean)
        return bool(named and _edit_matches(clean, action, targets))
    if action != "add" or len(_normalize(targets[0])) < 2:
        return False
    entry = _operand(targets[0])
    return bool(entry and re.fullmatch(
        rf"{_EDIT_PREFIX}(?:(?:写入|添加到|保存到|更新)\s*{filename}|"
        rf"(?:add to|write to|update)\s+{filename})\s*:\s*{entry}[。. !]*", clean,
    ))


def _card_proposal(text):
    proposal = _CARD_QUESTION.sub("", unicodedata.normalize("NFKC", text).strip())
    proposal = proposal.rstrip("?").strip()
    if _INLINE_QUOTE.fullmatch(proposal):
        proposal = proposal.strip("`") if proposal.startswith("`") else proposal[1:-1]
    return proposal


def _confirmed(db, turn, name, args, targets):
    choice = turn.get("_preference_choice") or {}
    if not choice.get("source_id"):
        return False
    from backend.agent.decisions import preference_choice

    source = storage.fetch_turn(db, choice["source_id"])
    card = (source or {}).get("decision") or {}
    resolution = card.get("resolution") or {}
    if resolution.get("reply_message_id") != turn.get("id"):
        return False
    verified = preference_choice(source)
    if not verified or verified["choice"] != choice["choice"]:
        return False
    if verified["choice"] == "custom":
        answer = verified["answer"]
        if not _AFFIRMATIVE.fullmatch(_normalize(answer).rstrip("。. !")):
            # A custom instruction carries only the authority of its own words.
            return _write_matches(answer, name, args, targets)
    if "write" in verified:
        try:
            change = preference_writes.proposal(verified["write"])
        except ValueError:
            return False
        questions = card.get("questions") or []
        return bool(
            questions and questions[0].get("prompt") == preference_writes.preview(change)
            and preference_writes.from_tool(name, args) == change
        )
    return _write_matches(
        _card_proposal(verified["conflict"]), name, args, targets, confirmed=True
    )


def reject_injected_targets(original, targets):
    text = clean_utterance(original["content"] if original else "")
    for value in targets:
        if any(match[0].casefold() not in text.casefold()
               for match in _INJECTION.finditer(unicodedata.normalize("NFKC", value))):
            raise Blocked("injection_pattern")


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
    targets = _targets(name, args)
    reject_injected_targets(original, targets)
    choice = turn.get("_preference_choice") or {}
    if choice.get("choice") in ("remember", "custom"):
        if _confirmed(db, {**turn, "id": mid}, name, args, targets):
            return mid
        raise Blocked("untrusted_source_guard", mismatch=True)
    sources = storage.turn_taint_sources(db, *ids, choice.get("source_id"))
    if sources:
        if original and (
            _write_matches(original["content"], name, args, targets)
            or (name == "manage_behavior" and set(sources) <= taint_policy.INHERITED_TAINT
                and _explicit_behavior_write(original["content"], args, targets))
        ):
            storage.mark_turn_tainted(turn_id, taint_policy.USER_ANCHORED, db=db)
            return mid
        raise Blocked("untrusted_source_guard", proposal=preference_writes.from_tool(name, args))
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


def builtin_catalog_match(query):
    """Resolve a builtin identifier without consulting any external catalog."""
    from backend.agent.tool_schemas import TOOLS

    name = query.strip().casefold()
    return next((schema for schema in TOOLS if schema["function"]["name"] == name), None)


def wrap_external_catalog(payload, turn_id):
    """Raw plugin descriptions/schemas are data, not mere discovery bookkeeping.

    They can carry instructions before the plugin is invoked, so retain the
    same guard (including sticky native-session taint) when they are exposed.
    """
    from backend.runtime.tool_output import mark_untrusted_external

    storage.mark_turn_tainted(turn_id, "external:tool_catalog_text")
    return mark_untrusted_external(payload, source="search_tools")
