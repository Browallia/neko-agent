"""Structured interactive decision / option cards protocol and helpers."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

from backend.safety.secret_detector import redact_peer_text, safe_identifier

MAX_QUESTIONS = 4
MAX_OPTIONS = 6
MAX_MULTI_OPTIONS = 20
MIN_OPTIONS = 2
MAX_TITLE_LEN = 80
MAX_PROMPT_LEN = 200
MAX_LABEL_LEN = 80
MAX_DESC_LEN = 160
MAX_CUSTOM_LEN = 1200
MAX_LEAD_LEN = 600
MAX_BODY_LEN = 12000
DEFAULT_TITLE = "请确认"
DEFAULT_DELEGATE_LABEL = "交给助手自主决策"

_FENCE_RE = re.compile(
    r"```(?:decision|options)\s*\n(.*?)\n```",
    re.DOTALL | re.IGNORECASE,
)
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
DECISION_CLOSE_MODES = ("dismiss", "cancel")
_REDUNDANT_OPTION_LABELS = {
    "自定义",
    "自定义回复",
    "自定义输入",
    "其他",
    "其它",
    "交给助手自主决策",
    "交给 agent 自主决策",
    "由助手自行决定",
    "由你决定",
}


class DecisionConflictError(ValueError):
    """Raised when attempting to resolve an already-resolved decision card."""


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.strip().split())
    if redact_peer_text(text) != text:
        raise ValueError("选项卡内容包含敏感信息")
    return text[:limit]


def _clean_multiline(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if redact_peer_text(text) != text:
        raise ValueError("内容包含敏感信息")
    return text[:limit]


def _clean_id(value: Any, fallback: str, used: set[str]) -> str:
    raw = _SAFE_ID_RE.sub("", safe_identifier(str(value or "")))[:24]
    candidate = raw or fallback
    if candidate not in used:
        used.add(candidate)
        return candidate
    suffix = 2
    while f"{candidate}_{suffix}" in used:
        suffix += 1
    unique = f"{candidate}_{suffix}"
    used.add(unique)
    return unique


def _normalize_options(raw_options: Any, *, allow_single_option: bool, multiple: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_options, list):
        raise ValueError("每个问题必须提供 options 选项列表")
    options: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    seen_labels: set[str] = set()
    recommended_seen = False

    for idx, item in enumerate(raw_options):
        if len(options) >= (MAX_MULTI_OPTIONS if multiple else MAX_OPTIONS):
            break
        if isinstance(item, str):
            label = _clean_text(item, MAX_LABEL_LEN)
            desc = ""
            rec = False
            raw_id = None
            action = None
        elif isinstance(item, dict):
            label = _clean_text(
                item.get("label") or item.get("title") or item.get("text") or "",
                MAX_LABEL_LEN,
            )
            desc = _clean_text(
                item.get("description") or item.get("detail") or item.get("hint") or "",
                MAX_DESC_LEN,
            )
            rec = bool(item.get("recommended"))
            raw_id = item.get("id") or item.get("value")
            action = item.get("action") if item.get("action") in DECISION_CLOSE_MODES else None
        else:
            continue

        if not label:
            continue
        norm_key = label.lower()
        if norm_key in seen_labels:
            continue
        # Avoid duplicating built-in footer actions if the model still included extra options.
        if norm_key in _REDUNDANT_OPTION_LABELS and len(raw_options) > MIN_OPTIONS:
            continue
        seen_labels.add(norm_key)

        is_rec = False
        if rec and (multiple or not recommended_seen):
            is_rec = True
            recommended_seen = True

        action_id = item.get("action_id") if isinstance(item, dict) else None
        if action_id:
            from backend.agent.proposals import ACTIONS

            handler = ACTIONS[action_id]
            if action and action != handler:
                raise ValueError("Conflicting option action")
            action = None if handler == "chat" else handler
        opt_id = _clean_id(raw_id, f"o{idx + 1}", used_ids)
        option = {
            "id": opt_id,
            "label": label,
            "description": desc,
            "recommended": is_rec,
            **({"action_id": action_id} if action_id else {}),
            **({"action": action} if action else {}),
        }
        if multiple and isinstance(item, dict):
            if action:
                raise ValueError("多选项不能用来关闭确认卡")
            if item.get("default_selected") is True:
                option["default_selected"] = True
            for field, limit in (("group", 24), ("detail_meta", 40)):
                if value := _clean_text(item.get(field), limit):
                    option[field] = value
            if item.get("detail_display") in ("collapsed", "inline"):
                option["detail_display"] = item["detail_display"]
        options.append(option)

    minimum = 1 if allow_single_option else MIN_OPTIONS
    if len(options) < minimum:
        raise ValueError(f"每个确认项至少需要 {minimum} 个有效选项")
    return options


def _normalize_checklist(question, options):
    count = len(options)
    minimum = question.get("min_select", 1)
    maximum = question.get("max_select")
    ceiling = count if maximum is None else maximum
    if (
        type(minimum) is not int
        or type(ceiling) is not int
        or not 0 <= minimum <= ceiling <= count
    ):
        raise ValueError(f"最少和最多勾选数须为 0 到 {count} 之间的整数，且最少不得超过最多")
    if sum(bool(option.get("default_selected")) for option in options) > ceiling:
        raise ValueError("默认勾选项超过了最多可选数量")
    return {
        "selection_mode": "multiple",
        "min_select": minimum,
        "max_select": maximum,
        "submit_label": _clean_text(question.get("submit_label"), 20) or "确认采纳",
        "detail_display": "inline" if question.get("detail_display") == "inline" else "collapsed",
    }


def normalize_decision(
    args: dict[str, Any], *, allow_single_option: bool = False
) -> tuple[dict[str, Any], str]:
    """Validate and normalize a decision card payload. Returns (decision_dict, lead_text)."""
    if not isinstance(args, dict):
        raise ValueError("选项卡参数必须是对象")

    from backend.agent import preference_writes, proposals

    metadata = proposals.metadata(args)
    if "preference_conflict" in args or "preference_write" in args:
        change = preference_writes.proposal(args["preference_write"]) if "preference_write" in args else None
        conflict = _clean_text(args.get("preference_conflict"), MAX_PROMPT_LEN)
        if args.get("preference_confirm") is True or change and not conflict:
            if not change:
                raise ValueError("请提供要确认的完整偏好条目")
            card, _ = normalize_decision({
                "title": "确认写入长期偏好",
                "question": "请核对要写入的内容",
                "options": [
                    {"id": "remember", "label": "确认写入（推荐）"},
                    {"id": "once", "label": "仅本次生效"},
                    {"id": "keep", "label": "暂不写入"},
                ],
                "allow_custom": False,
                "allow_delegate": False,
            })
            card.update(preference_confirm=True, preference_write=change)
            card["questions"][0]["prompt"] = preference_writes.preview(change)
            return card, "请核对下面的条目，再选择是否保存为长期偏好。"
        if not conflict:
            raise ValueError("请说明原偏好和本次要求的差异")
        card, _ = normalize_decision(
            {
                "title": "这次的要求与已有偏好不同",
                "question": conflict,
                "options": [
                    {
                        "id": "once",
                        "label": "仅这次",
                        "description": "本次按新要求执行，保留原偏好",
                    },
                    {
                        "id": "remember",
                        "label": "更新长期偏好",
                        "description": "按新要求更新对应记忆并执行",
                    },
                    {
                        "id": "keep",
                        "label": "沿用原偏好",
                        "description": "这次也按原来的偏好处理",
                    },
                ],
                "allow_custom": True,
                "allow_delegate": False,
            }
        )
        card.update(metadata)
        card["preference_conflict"] = conflict
        if change:
            card["preference_write"] = change
            # Approval must show what will actually be written, even in the
            # pending inbox where the model's accompanying prose is absent.
            card["questions"][0]["prompt"] = preference_writes.preview(change)
        return card, "请先选择如何处理这次冲突。"

    body = _clean_multiline(args.get("body") or "", MAX_BODY_LEN)
    lead = body or _clean_multiline(args.get("lead") or args.get("message") or "", MAX_LEAD_LEN)
    title = _clean_text(args.get("title") or "", MAX_TITLE_LEN)
    allow_custom = args.get("allow_custom")
    allow_delegate = args.get("allow_delegate")
    delegate_label = (
        _clean_text(args.get("delegate_label") or "", 40) or DEFAULT_DELEGATE_LABEL
    )

    raw_questions = args.get("questions")
    if isinstance(raw_questions, list) and raw_questions:
        source_questions = raw_questions[:MAX_QUESTIONS]
    else:
        prompt = args.get("question") or args.get("prompt") or title
        source_questions = [
            {
                **args,
                "id": args.get("id") or "q1",
                "prompt": prompt,
                "options": args.get("options"),
            }
        ]

    questions: list[dict[str, Any]] = []
    used_q_ids: set[str] = set()
    for idx, q in enumerate(source_questions):
        if not isinstance(q, dict):
            continue
        prompt = _clean_text(
            q.get("prompt") or q.get("question") or q.get("title") or "",
            MAX_PROMPT_LEN,
        )
        if not prompt and len(source_questions) == 1:
            prompt = title or "请选择你的偏好"
        if not prompt:
            raise ValueError("每个确认项必须包含问题说明")
        multiple = q.get("selection_mode") == "multiple"
        options = _normalize_options(
            q.get("options"), allow_single_option=allow_single_option, multiple=multiple
        )
        q_id = _clean_id(q.get("id"), f"q{idx + 1}", used_q_ids)
        questions.append(
            {
                "id": q_id,
                "prompt": prompt,
                "options": options,
                **(_normalize_checklist(q, options) if multiple else {}),
            }
        )

    if not questions:
        raise ValueError("至少需要 1 个确认项")

    if not title:
        title = "请确认以下事项" if len(questions) > 1 else DEFAULT_TITLE

    decision = {
        **metadata,
        "version": 1,
        "card_id": f"dec_{uuid4().hex[:12]}",
        "state_version": 1,
        "title": title,
        "allow_custom": True if allow_custom is None else bool(allow_custom),
        "allow_delegate": True if allow_delegate is None else bool(allow_delegate),
        "delegate_label": delegate_label,
        "status": "pending",
        "questions": questions,
        "resolution": None,
    }
    return decision, lead


def extract_from_text(text: str) -> tuple[str, dict[str, Any] | None]:
    """Fallback parser: extract a ```decision or ```options JSON block from assistant text."""
    if not text or "```" not in text:
        return text, None
    match = _FENCE_RE.search(text)
    if not match:
        return text, None
    raw_json = match.group(1).strip()
    if not raw_json:
        return text, None
    try:
        parsed = json.loads(raw_json)
        decision, lead = normalize_decision(parsed)
    except (json.JSONDecodeError, ValueError):
        return text, None

    before = text[: match.start()].rstrip()
    after = text[match.end() :].lstrip()
    parts = [p for p in (before, after) if p]
    cleaned = "\n\n".join(parts)
    if not cleaned and lead:
        cleaned = lead
    return cleaned, decision


def _resolve_checklist(question, item, mode, *, allow_custom):
    ids = item.get("option_ids", [])
    if (
        item.get("option_id") is not None
        or not isinstance(ids, list)
        or any(not isinstance(opt_id, str) for opt_id in ids)
        or len(ids) != len(set(ids))
    ):
        raise ValueError("多选项编号无效或重复")
    option_ids = set(ids)
    selected = [option for option in question["options"] if option["id"] in option_ids]
    if len(selected) != len(ids):
        raise ValueError("所选选项不存在")
    count = len(selected)
    minimum = question.get("min_select", 1)
    maximum = question.get("max_select")
    if count < minimum:
        raise ValueError(f"至少勾选 {minimum} 项")
    if maximum is not None and count > maximum:
        raise ValueError(f"最多勾选 {maximum} 项")
    note = _clean_multiline(item.get("custom_text"), MAX_CUSTOM_LEN)
    if "\x00" in note:
        raise ValueError("补充说明包含无效字符")
    if note and not allow_custom:
        raise ValueError("该确认卡不支持补充说明")
    if mode == "custom" and (count or not note):
        raise ValueError("仅填写补充说明时，请输入说明并清空勾选")
    return {
        "question_id": question["id"],
        "mode": "custom" if not count and note else "option",
        "option_id": None,
        "option_ids": [option["id"] for option in selected],
        "labels": [option["label"] for option in selected],
        "label": f"已选 {count} 项" if count or not note else "已补充说明",
        "custom_text": note,
    }


def _checklist_summary(answer, label_limit=None):
    label = answer["label"]
    labels = answer["labels"]
    if labels:
        label += "：" + "、".join(labels[:label_limit])
        if label_limit is not None and len(labels) > label_limit:
            label += f"等 {len(labels)} 项"
    return label


def has_checklist_question(decision):
    return any(q.get("selection_mode") == "multiple" for q in decision.get("questions") or [])


def format_checklist_reply(decision):
    """Build a bounded chat message from validated checklist answers."""
    resolution = decision["resolution"]
    if resolution["mode"] == "delegate":
        return None
    questions = decision["questions"]

    def render(label_limit=None):
        lines = []
        for question, answer in zip(questions, resolution["answers"], strict=True):
            note = answer.get("custom_text")
            if "option_ids" in answer:
                text = _checklist_summary(answer, label_limit)
                if answer["mode"] == "custom":
                    text = note
                elif note:
                    text += f"\n补充说明：{note}"
            else:
                text = note or answer["label"]
            lines.append(f"- {question['prompt']}：{text}" if len(questions) > 1 else text)
        return ("确认以下选择：\n" if len(questions) > 1 else "") + "\n".join(lines)

    limit = 1400
    text = render()
    if len(text) > limit:
        text = render(label_limit=3)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def validate_and_resolve(
    decision: dict[str, Any],
    reply_payload: dict[str, Any],
    *,
    reply_message_id: int | None,
    resolved_at: str,
) -> dict[str, Any]:
    """Validate a user's decision submission and return the updated decision dict."""
    if not isinstance(decision, dict) or not decision.get("questions"):
        raise ValueError("目标消息不包含有效的确认卡")
    if decision.get("status") != "pending":
        raise DecisionConflictError("该确认卡已处理")

    mode = str(reply_payload.get("mode") or "").strip()
    if mode not in ("option", "custom", "delegate"):
        raise ValueError("无效的确认方式")

    questions = decision["questions"]
    q_by_id = {q["id"]: q for q in questions}
    raw_answers = reply_payload.get("answers") or []
    resolved_answers: list[dict[str, Any]] = []

    if decision.get("preference_confirm") and (
        mode != "option" or not isinstance(raw_answers, list) or len(raw_answers) != 1
        or not isinstance(raw_answers[0], dict) or raw_answers[0].get("custom_text")
    ):
        raise ValueError("请直接选择确认卡中的一个选项")

    if mode == "delegate":
        if not decision.get("allow_delegate", True):
            raise ValueError("该确认卡不支持自主决策")
        for q in questions:
            resolved_answers.append(
                {
                    "question_id": q["id"],
                    "mode": "delegate",
                    "option_id": None,
                    "label": decision.get("delegate_label") or DEFAULT_DELEGATE_LABEL,
                    "custom_text": "",
                }
            )
        summary = decision.get("delegate_label") or DEFAULT_DELEGATE_LABEL
    else:
        if not isinstance(raw_answers, list) or not raw_answers:
            raise ValueError("请先选择或填写确认内容")
        ans_by_qid: dict[str, dict[str, Any]] = {}
        for item in raw_answers:
            if not isinstance(item, dict):
                continue
            qid = str(item.get("question_id") or "").strip()
            if not qid and len(questions) == 1:
                qid = questions[0]["id"]
            if qid not in q_by_id:
                raise ValueError("包含无效的确认项编号")
            if qid in ans_by_qid and q_by_id[qid].get("selection_mode") == "multiple":
                raise ValueError("同一个多选确认项只能提交一次")
            ans_by_qid[qid] = item

        if len(ans_by_qid) != len(questions):
            raise ValueError("请完成全部确认项后再提交")

        summary_parts: list[str] = []
        modes_used: set[str] = set()
        for q in questions:
            item = ans_by_qid[q["id"]]
            item_mode = str(item.get("mode") or mode).strip()
            if item_mode not in ("option", "custom", "delegate"):
                raise ValueError("包含无效的选项模式")
            multiple = q.get("selection_mode") == "multiple"
            if multiple and item_mode != "delegate":
                answer = _resolve_checklist(
                    q, item, item_mode, allow_custom=decision.get("allow_custom", True)
                )
                modes_used.add(answer["mode"])
                resolved_answers.append(answer)
                summary_parts.append(
                    _checklist_summary(answer, 2)
                    + ("（含补充说明）" if answer["custom_text"] else "")
                )
                continue
            if item.get("option_ids"):
                raise ValueError("该确认项不支持提交多个选项")
            modes_used.add(item_mode)

            if item_mode == "option":
                opt_id = str(item.get("option_id") or "").strip()
                opt = next((o for o in q["options"] if o["id"] == opt_id), None)
                if not opt:
                    raise ValueError("所选选项不存在")
                resolved_answers.append(
                    {
                        "question_id": q["id"],
                        "mode": "option",
                        "option_id": opt["id"],
                        "label": opt["label"],
                        "custom_text": "",
                    }
                )
                summary_parts.append(opt["label"])
            elif item_mode == "custom":
                if not decision.get("allow_custom", True):
                    raise ValueError("该确认卡不支持自定义回复")
                custom_text = _clean_multiline(
                    item.get("custom_text") or "", MAX_CUSTOM_LEN
                )
                if not custom_text:
                    raise ValueError("自定义回复不能为空")
                resolved_answers.append(
                    {
                        "question_id": q["id"],
                        "mode": "custom",
                        "option_id": None,
                        "label": "自定义回复",
                        "custom_text": custom_text,
                    }
                )
                summary_parts.append(custom_text[:80])
            else:
                if not decision.get("allow_delegate", True):
                    raise ValueError("该确认卡不支持自主决策")
                label = decision.get("delegate_label") or DEFAULT_DELEGATE_LABEL
                resolved_answers.append(
                    {
                        "question_id": q["id"],
                        "mode": "delegate",
                        "option_id": None,
                        "label": label,
                        "custom_text": "",
                    }
                )
                summary_parts.append(label)

        if modes_used == {"custom"}:
            mode = "custom"
        elif modes_used == {"delegate"}:
            mode = "delegate"
        elif any("option_ids" in answer for answer in resolved_answers):
            mode = "option"
        summary = "；".join(summary_parts)

    updated = {
        **decision,
        "status": "resolved",
        "resolution": {
            "mode": mode,
            "answers": resolved_answers,
            "summary": summary[:240],
            "resolved_at": resolved_at,
            "reply_message_id": reply_message_id,
        },
    }
    return updated


def is_preference_card(card):
    return bool((card or {}).get("preference_confirm") or (card or {}).get("preference_conflict"))


def preference_choice(source):
    """Resume from a validated, persisted resolution, never the client label."""
    card = source.get("decision") or {}
    if not is_preference_card(card) or card.get("status") != "resolved":
        return None
    answers = (card.get("resolution") or {}).get("answers") or []
    if not answers:
        return None
    answer = answers[0]
    choice = {
        "choice": answer["option_id"] or "custom",
        "answer": answer["custom_text"] or answer["label"],
        "conflict": card.get("preference_conflict") or card["questions"][0]["prompt"],
        "request": source["content"],
        "quote": source.get("quoted_text"),
        "source_id": source["id"],
    }
    if "preference_write" in card:
        choice["write"] = card["preference_write"]
    return choice


def format_context_hint(decision: dict[str, Any] | None) -> str:
    """Render a compact summary of a decision card for LLM conversation context."""
    if not isinstance(decision, dict):
        return ""
    questions = decision.get("questions") or []
    if not questions:
        return ""
    status = decision.get("status")
    resolution = decision.get("resolution") or {}
    if status == "resolved" and resolution.get("mode") in DECISION_CLOSE_MODES:
        return "[交互选择卡已关闭，未选择执行任何选项]"
    has_checklist = has_checklist_question(decision)
    if has_checklist and status == "resolved":
        parts = []
        answers = {answer["question_id"]: answer for answer in resolution.get("answers") or []}
        for question in questions:
            answer = answers.get(question["id"])
            if not answer:
                continue
            detail = answer.get("custom_text") or answer["label"]
            if "option_ids" in answer:
                count = len(answer["option_ids"])
                detail = f"用户已勾选 {count}/{len(question['options'])} 项"
                if answer["labels"]:
                    detail += "：" + " / ".join(answer["labels"])
                if answer["custom_text"]:
                    detail += f"；补充说明：{answer['custom_text']}"
            parts.append(f"{question['prompt']}｜{detail}")
        return f"[多选勾选卡：{'；'.join(parts)}]"
    parts = []
    for q in questions:
        opts = " / ".join(
            o["label"] + ("（推荐）" if o.get("recommended") else "")
            for o in (q.get("options") or [])
        )
        parts.append(f"{q.get('prompt', '')}（选项：{opts}）")
    tail = ""
    if status == "resolved" and resolution.get("summary"):
        tail = f"｜用户已确认：{resolution['summary']}"
    title = "多选勾选卡" if has_checklist else "交互选择卡"
    return f"[{title}：{'；'.join(parts)}{tail}]"
