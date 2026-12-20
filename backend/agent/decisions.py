"""Structured interactive decision / option cards protocol and helpers."""

from __future__ import annotations

import json
import re
from typing import Any

from backend.knowledge.router import SECRET

MAX_QUESTIONS = 4
MAX_OPTIONS = 6
MIN_OPTIONS = 2
MAX_TITLE_LEN = 80
MAX_PROMPT_LEN = 200
MAX_LABEL_LEN = 80
MAX_DESC_LEN = 160
MAX_CUSTOM_LEN = 1200
MAX_LEAD_LEN = 600
MAX_BODY_LEN = 12000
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
    if text and SECRET.search(text):
        raise ValueError("选项卡内容包含敏感信息")
    return text[:limit]


def _clean_multiline(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if text and SECRET.search(text):
        raise ValueError("内容包含敏感信息")
    return text[:limit]


def _clean_id(value: Any, fallback: str, used: set[str]) -> str:
    raw = _SAFE_ID_RE.sub("", str(value or "").strip())[:24]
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


def _normalize_options(raw_options: Any, *, allow_single_option: bool) -> list[dict[str, Any]]:
    if not isinstance(raw_options, list):
        raise ValueError("每个问题必须提供 options 选项列表")
    options: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    seen_labels: set[str] = set()
    recommended_seen = False

    for idx, item in enumerate(raw_options):
        if len(options) >= MAX_OPTIONS:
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
        if rec and not recommended_seen:
            is_rec = True
            recommended_seen = True

        opt_id = _clean_id(raw_id, f"o{idx + 1}", used_ids)
        options.append(
            {
                "id": opt_id,
                "label": label,
                "description": desc,
                "recommended": is_rec,
                **({"action": action} if action else {}),
            }
        )

    minimum = 1 if allow_single_option else MIN_OPTIONS
    if len(options) < minimum:
        raise ValueError(f"每个确认项至少需要 {minimum} 个有效选项")
    return options


def normalize_decision(
    args: dict[str, Any], *, allow_single_option: bool = False
) -> tuple[dict[str, Any], str]:
    """Validate and normalize a decision card payload. Returns (decision_dict, lead_text)."""
    if not isinstance(args, dict):
        raise ValueError("选项卡参数必须是对象")

    if "preference_conflict" in args:
        conflict = _clean_text(args["preference_conflict"], MAX_PROMPT_LEN)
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
        card["preference_conflict"] = conflict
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
        options = _normalize_options(q.get("options"), allow_single_option=allow_single_option)
        q_id = _clean_id(q.get("id"), f"q{idx + 1}", used_q_ids)
        questions.append(
            {
                "id": q_id,
                "prompt": prompt,
                "options": options,
            }
        )

    if not questions:
        raise ValueError("至少需要 1 个确认项")

    if not title:
        title = "请确认以下事项" if len(questions) > 1 else "请确认"

    decision = {
        "version": 1,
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
    if (
        decision.get("status") == "resolved"
        and (decision.get("resolution") or {}).get("mode") not in DECISION_CLOSE_MODES
    ):
        raise DecisionConflictError("该确认卡已提交，无需重复操作")

    mode = str(reply_payload.get("mode") or "").strip()
    if mode not in ("option", "custom", "delegate"):
        raise ValueError("无效的确认方式")

    questions = decision["questions"]
    q_by_id = {q["id"]: q for q in questions}
    raw_answers = reply_payload.get("answers") or []
    resolved_answers: list[dict[str, Any]] = []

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


def preference_choice(source):
    """Resume from a validated, persisted resolution, never the client label."""
    card = source.get("decision") or {}
    if not card.get("preference_conflict") or card.get("status") != "resolved":
        return None
    answer = card["resolution"]["answers"][0]
    return {
        "choice": answer["option_id"] or "custom",
        "answer": answer["custom_text"] or answer["label"],
        "conflict": card["preference_conflict"],
        "request": source["content"],
        "quote": source.get("quoted_text"),
        "source_id": source["id"],
    }


def format_context_hint(decision: dict[str, Any] | None) -> str:
    """Render a compact summary of a decision card for LLM conversation context."""
    if not isinstance(decision, dict):
        return ""
    questions = decision.get("questions") or []
    if not questions:
        return ""
    parts = []
    for q in questions:
        opts = " / ".join(
            o["label"] + ("（推荐）" if o.get("recommended") else "")
            for o in (q.get("options") or [])
        )
        parts.append(f"{q.get('prompt', '')}（选项：{opts}）")
    status = decision.get("status")
    resolution = decision.get("resolution") or {}
    if status == "resolved" and resolution.get("mode") in DECISION_CLOSE_MODES:
        return "[交互选择卡已关闭，未选择执行任何选项]"
    tail = ""
    if status == "resolved" and resolution.get("summary"):
        tail = f"｜用户已确认：{resolution['summary']}"
    return f"[交互选择卡：{'；'.join(parts)}{tail}]"
