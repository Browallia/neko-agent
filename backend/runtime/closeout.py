"""Structured subtask <closeout> parsing, receipt formatting, and cross-task experience recall."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from backend.agent import taint_policy
from backend.core.reply_limits import LONG_REPLY_REPORT_CHARS, REPORT_PREVIEW_CHARS
from backend.knowledge.router import SECRET
from backend.ops import restart_suggestion
from backend.runtime import step_summary

ANALYSIS_TASK_MODES = frozenset({"review", "design", "research"})
RESTART_ACTIVATION_NOTE = (
    "修改正在运行的 Neko 后端或前端时，以必要的本地测试及构建为验收；不要自行重启、使用 --delay 或等待新实例验证。"
    "如需提醒用户，可不带 --delay 运行 `python -m backend.ops.server_ctl restart`。"
    "`restart_suggested` 表示已发出网页顶部重启提示，不表示重启已安排或已生效。"
    "若仅剩用户点击重启生效，填 status: done / blocker_kind: none，在 answer 说明待生效；"
    "已发出提示时加 `activation: restart_suggested`，不要把重启写入 risk 或 next。"
    "有其他阻塞或必要验证未通过时，照实报告，不加 activation。\n"
)
# Independent sessions consume the same receipt fields without the main chat's presentation rules.
OWNED_CLOSEOUT_CONTRACT = (
    f"{RESTART_ACTIVATION_NOTE}"
    "向负责会话报告结果和证据，末尾附以下结项信息。status 表示本次任务的交付程度。"
    "关键资料缺失或必要验证受阻时说明缺口；同类修复连续两次无效时先重查前提，不盲目叠加补丁。块内可按需补充 did、artifacts、images、pitfalls、next。\n"
    "<closeout>\n"
    "status: done | partial | blocked\n"
    "blocker_kind: none | code | human_gate | env_sandbox\n"
    "answer: 结论\n"
    "verified: 真实行为或产物验证结果（仅编译/lint 通过不算功能验证；未验证写未验证项）\n"
    "risk: 影响本次交付的阻塞（无则省略）\n"
    "</closeout>"
)
ASYNC_ACCEPTANCE_NOTE = (
    "若任务只要求提交已授权的脱离式异步操作，确认确实已调度（状态 scheduled/draining）后，"
    "填 status: done / blocker_kind: none；异步待确认项写 pitfalls，不写 risk。"
)
CLOSEOUT_PROMPT_CONTRACT = (
    "任务结束时，请在回复最末尾附一段轻量结构化结项块（系统会自动解析沉淀，用户聊天区不会展示原始标签；无内容字段写“无”或省略）：\n"
    f"{RESTART_ACTIVATION_NOTE}"
    f"{ASYNC_ACCEPTANCE_NOTE}\n"
    "若同类修复连续两次无效，先重查前提与根因再继续。\n"
    "<closeout>\n"
    "status: done | partial | blocked\n"
    "blocker_kind: none | code | human_gate | env_sandbox\n"
    "answer: 以 Neko 的口吻写一屏回执，约 150–250 字，简单任务更短。先给结论，再给关键数字或变化、必要下一步。"
    "完整分析和清单留在结项块之前的 Markdown 报告。不复述 risk，不写过程套话。\n"
    "did: 内部工程记账，一句话概括已完成事项\n"
    "artifacts: 关键产物、修改文件路径或报告要点（无则写 无）\n"
    "images: 需展示的本机 PNG/JPEG/WebP/GIF 路径（可用 path | 图注，多图用分号或换行；无则省略）\n"
    "verified: 真实行为或产物验证命令与结果（仅编译/lint 通过不算功能验证；未验证则写 无）\n"
    "pitfalls: 跨任务经验沉淀、踩坑记录或常规备注（无则写 无）\n"
    "risk: 仅记录影响本任务交付正确性的当前阻塞或未通过的必要验证；"
    "被评审对象的缺陷或合入风险写入 answer / pitfalls / next（无则省略）\n"
    "next: 需用户拍板推进的单一具体可执行短动作（点击即触发，如“开发 AGY 常驻适配器”；多条用分号或换行拆开；"
    "严禁写成“确认是否…”“决定…”“A 或 B”这类元问题或混合分支；无后续动作或任务已完全闭环则省略）\n"
    "</closeout>"
)

_CLOSEOUT_BLOCK_RE = re.compile(
    r"(?:^|\n)(?:```[a-zA-Z0-9_-]*\s*\n)?<closeout>\s*([\s\S]*?)\s*</closeout>(?:\s*\n```)?\s*$",
    re.IGNORECASE,
)
_CLOSEOUT_ANYWHERE_RE = re.compile(
    r"(?:```[a-zA-Z0-9_-]*\s*\n)?<closeout>\s*([\s\S]*?)\s*</closeout>(?:\s*\n```)?",
    re.IGNORECASE,
)

_KEY_ALIASES: dict[str, str] = {
    "status": "status",
    "状态": "status",
    **dict.fromkeys(("blocker_kind", "blocker_type", "block_kind", "阻塞类型", "阻塞分类"), "blocker_kind"),
    "activation": "activation",
    "answer": "answer",
    "takeaways": "answer",
    "key_findings": "answer",
    "findings": "answer",
    "conclusion": "answer",
    "conclusions": "answer",
    "核心结论": "answer",
    "核心发现": "answer",
    "实质结论": "answer",
    "主要结论": "answer",
    "did": "did",
    "done": "did",
    "summary": "did",
    "完成": "did",
    "完成事项": "did",
    "已完成": "did",
    "结论": "did",
    "artifacts": "artifacts",
    "artifact": "artifacts",
    "产物": "artifacts",
    "关键产物": "artifacts",
    "文件": "artifacts",
    **dict.fromkeys(("images", "image", "preview_images", "图片", "预览图"), "images"),
    "verified": "verified",
    "verify": "verified",
    "verification": "verified",
    "验证": "verified",
    "验证结果": "verified",
    "pitfalls": "pitfalls",
    "pitfall": "pitfalls",
    "missing": "pitfalls",
    "risks": "pitfalls",
    "issues": "pitfalls",
    "遗留": "pitfalls",
    "踩坑": "pitfalls",
    "遗留与踩坑": "pitfalls",
    "遗留问题": "pitfalls",
    "风险与遗留": "pitfalls",
    "risk": "risk",
    "blocking_risk": "risk",
    "blocker": "risk",
    "交付风险": "risk",
    "阻塞风险": "risk",
    "next": "next",
    "next_step": "next",
    "next_steps": "next",
    "next_reply": "next",
    **dict.fromkeys(("actions", "next_actions", "action", "后续动作", "可执行动作"), "next"),
    "下一步": "next",
    "可选下一步": "next",
    "建议": "next",
}

_EMPTY_VALUES = {
    "",
    "无",
    "暂无",
    "没有",
    "none",
    "n/a",
    "na",
    "null",
    "-",
    "—",
    "略",
}

_VALID_STATUSES = {"done", "partial", "blocked", "failed"}
_BLOCKER_ALIASES = {
    **dict.fromkeys(("none", "无", "null"), "none"),
    **dict.fromkeys(("code", "代码", "bug", "test", "build"), "code"),
    **dict.fromkeys(("human_gate", "human", "auth", "approval", "decision", "人工", "人工确认", "授权"), "human_gate"),
    **dict.fromkeys(("env_sandbox", "sandbox", "env", "environment", "沙箱", "环境", "环境受限"), "env_sandbox"),
}
_NEXT_PREFIX = "- **可选下一步**："
_INCOMPLETE_LABELS = {"partial": "部分完成", "blocked": "受阻", "failed": "失败"}
_ASYNC_WRAPUP_RE = re.compile(
    r"(?:(?:结项|退出|队列空闲|重启)(?:后|时).{0,28}(?:重启|核验|验证|收尾|执行|完成)"
    r"|(?:后台|异步|独立进程|定时任务|自动进程).{0,24}(?:重启|核验|验证|收尾|执行|完成)"
    r"|(?:重启|核验|验证|收尾).{0,24}(?:已安排|已调度|后台执行|异步执行|由独立进程)"
    r"|(?:queued|after (?:exit|restart)).{0,32}(?:restart|verification|finish)"
    r"|\b(?:scheduled|draining)\b.{0,32}(?:重启|排空|restart|\bPID\b)"
    r"|(?:重启|排空|restart|\bPID\b).{0,32}\b(?:scheduled|draining)\b"
    r"|切换进程|待[^；;。\n]{0,16}(?:重启|排空|切换|核验)|新\s*PID[^；;。\n]{0,12}(?:未|待))",
    re.IGNORECASE,
)
_MATERIAL_GAP_RE = re.compile(
    r"缺(?:失|少|漏)|尚缺|(?:尚未|未能)(?:实现|交付|修复|调度|提交|受理)|需要手动|等待授权"
    r"|\b(?:not (?:yet )?(?:implemented|delivered|fixed|scheduled|queued|accepted)"
    r"|requires? manual intervention|awaiting approval)\b",
    re.IGNORECASE,
)
_RISK_NOTE_RE = re.compile(r"^> \*\*(?:部分完成|待收尾|受阻|失败|交付风险)\*\*(?:：.+)?$")
_GENERIC_REPORT_FALLBACK = "子任务已结项，详细结果见完整报告。"

_CODE_FENCE_RE = re.compile(
    r"(?m)^[ \t]*(?P<fence>(?P<marker>`|~)(?P=marker){2,})[^\n]*(?:\n|$)"
    r"[\s\S]*?(?:^[ \t]*(?P=fence)(?P=marker)*[ \t]*$|\Z)"
)
_FENCE_LINE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"(?m)^ {0,3}(#{1,6})[ \t]+([^\n]+)")
_SUMMARY_HEADING_RE = re.compile(
    r"^(?:核心结论(?:摘要)?|主要结论|关键结论|最终结论|结论(?:摘要|速览)?|一句话结论|"
    r"核心发现|关键发现|(?:执行)?摘要|概要|总结|"
    r"tl;dr|executive summary|summary|conclusions?|key (?:findings|takeaways)|takeaways)"
    r"(?:[（(][^）)\n]{1,24}[）)])?$",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+|\d+、\s*|\*\*\d+[.、)])")
_DIVIDER_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
_IMAGE_ONLY_RE = re.compile(r"^!\[[^\]]*\]\([^\)]+\)$")
_SENTENCE_END_RE = re.compile(r"(?:[。！？]|(?<!\d)[.!?](?=\s|$))(?:[”’」』）)\]]*)")
_CLAUSE_END_RE = re.compile(r"[；;](?:[”’」』）)\]]*)")
_INLINE_MARKUP_RE = re.compile(r"`+[^`\n]+`+|\[[^\]\n]*\]\([^\n]*?\)|\*\*[^*\n]+\*\*|<[^>\n]*>")

_SUBSTANTIVE_FACT_RE = re.compile(
    r"(?:不是|并非|而是|仅支持|不支持|完全隔离|相互隔离|隔离|缺少|缺失|导致|引发|造成|"
    r"原因(?:在于|是)|根因(?:在于|是)|改为|改用|新增了?|移除了?|删除了?|替换为?|包含|纳入|"
    r"由[^，。！？；\n]{1,24}组成|位于|返回|报错|超时|泄漏|绕过|生效|失效|兼容|不兼容|"
    r"区别在于|差异在于|\b(?:not|only supports?|isolated|causes?|missing|replaced|added|removed|returns?|because)\b)",
    re.IGNORECASE,
)
_PROCESS_ONLY_CLAUSE_RE = re.compile(
    r"^(?:已(?:经)?\s*)?(?:"
    r"(?:(?:通过|经(?:过)?|基于)[^，。！？；]{0,18}|(?:克隆|拉取|阅读|查阅)(?:了)?(?:源码|代码|仓库|文档))?"
    r"(?:完成(?:了)?|进行(?:了)?|做(?:了)?)[^，。！？；]{0,24}?"
    r"(?:调研|核查|排查|核验|验证|分析|调查|检查|研究|审查|梳理|修复|实现|整改|整理|总结)(?:工作|任务|报告)?"
    r"|(?:调研|核查|排查|核验|分析|调查|检查|研究|审查|梳理|阅读|查阅|克隆|拉取|整理|输出|撰写|编写|生成|给出)"
    r"(?:了)?[^，。！？；]{0,24}?"
    r"(?:源码|代码|仓库|文档|日志|配置|机制|架构|关系|链路|流程|报告|方案|结论|摘要|细节|问题|现状)"
    r"|(?:核清|实锤|明确|确认|查清|理清|摸清|搞清|定位)(?:了)?[^，。！？；]{0,24}?"
    r"(?:关系|机制|链路|流程|区别|差异|原因|根因|现状|问题|架构|方案|逻辑|行为|归属|情况)"
    r"|(?:调研|核查|排查|分析|检查|任务|修复|核验)(?:已)?(?:完成|完毕)"
    r"|(?:详细)?(?:结果|结论|内容|分析|报告)?(?:详见|见)(?:完整)?报告"
    r"|已完成|已验收|已结项"
    r"|(?:done|(?:completed|finished|wrote|generated|saved|produced|investigated|checked|analyzed|reviewed)"
    r"(?:\s+(?:the|all))?(?:\s+[a-z0-9_-]+){0,4}\s*"
    r"(?:research|investigation|analysis|review|audit|verification|check|fix|task|report|codebase)?)"
    r"|see\s+(?:the\s+)?(?:full\s+)?report"
    r")$",
    re.IGNORECASE,
)

# A failure *gate/path* being tested is not itself a failing verification.
_FAILURE_RESULT = (
    r"(?:(?:未通过|失败|报错)(?!\s*(?:门禁|路径|场景|用例|分支|逻辑|处理|回滚|提示|断言|状态|行为|策略))"
    r"|failed\b(?!\s+(?:cases?|paths?|gates?|guards?|branches|branch|handling|rollback)\b)"
    r"|(?:退出码|exit code)\s*[:=]?\s*[1-9]\d*)"
)
_CHECK_FAILURE = (
    r"(?:测试|单测|验证|构建|编译|pytest|ruff|vitest|npm (?:test|run build)|tests?|build|lint|verification|CI)"
    r"`?\s*(?:仍(?:然)?|尚|未能|还|有\s*\d+\s*(?:项|个|条))?\s*"
    + _FAILURE_RESULT
)
_FAILED_COUNT = r"\b[1-9]\d*\s+failed\b"
_DIRECT_CHECK_FAILURE_RE = re.compile(
    rf"(?:{_CHECK_FAILURE}|(?:pytest\s*:?\s*)?{_FAILED_COUNT})(?:\s*[:：,，].*)?[。.!！]?",
    re.IGNORECASE,
)
_VERIFICATION_FAILURE_RE = re.compile(
    rf"{_CHECK_FAILURE}|{_FAILED_COUNT}"
    r"|阻塞\s*[：:]"
    r"|(?:无法|未能|不能|阻塞)\s*(?:交付|发布|上线|部署|启动|运行|推送|提交|联调|完成)",
    re.IGNORECASE,
)
_VERIFICATION_PASS_RE = re.compile(
    r"(?<!未)(?<!没)(?<!不)通过|(?<!not )\b(?:passed|successful|succeeded)\b", re.IGNORECASE,
)
_HISTORICAL_FAILURE_RE = re.compile(
    r"基线|修复前|改动前|修改前|复现|原分支|\bbaseline\b|\bbefore (?:the )?fix\b|"
    r"\brepro(?:duc(?:e|ed|ing|tion))?\b", re.IGNORECASE,
)
_FINAL_PASS_OVERRIDE_RE = re.compile(
    r"\b0\s+failed\b|零失败|全量.{0,48}(?:(?<![未没不])(?<!没有)通过|(?<!not )\bpassed\b)"
    r"|\ball\s+(?:tests?|checks?)\s+passed\b|\bfull\s+(?:pytest|tests?|checks?).{0,48}(?<!not )\bpassed\b",
    re.IGNORECASE,
)
_RECOVERED_CHECK_RE = re.compile(r"先失败后通过|\bfailed\s*(?:->|→)\s*passed\b", re.IGNORECASE)
_NOTE_SPLIT_RE = re.compile(r"[；;\n]|(?<=[。！？])\s*|(?<=[.!?])\s+")
_PYTEST_RE = re.compile(r"(?<![A-Za-z0-9_])pytest(?![A-Za-z0-9_])", re.IGNORECASE)
_READONLY_TEMP_RE = re.compile(
    r"只读沙箱|\bread-only (?:sandbox|file ?system)\b|\bEROFS\b|无可用临时目录|"
    r"\bno usable temporary directory\b|"
    r"(?:/tmp|临时目录)[^；;。]{0,30}(?:不可写|只读|无法写入|not writable)",
    re.IGNORECASE,
)
_PYTEST_NOT_RUN_RE = re.compile(
    r"未(?:能)?(?:启动|运行|执行|跑)|(?:无法|不能)(?:启动|运行|执行)|跳过|"
    r"\b(?:not run|skipped|(?:could not|cannot|unable to) (?:start|run)|failed to start)\b|"
    r"\bno usable temporary directory\b|无可用临时目录",
    re.IGNORECASE,
)
_CONCRETE_FAILURE_RE = re.compile(
    rf"{_FAILED_COUNT}|(?<![A-Za-z0-9_])AssertionError(?![A-Za-z0-9_])|"
    r"(?:ruff|lint|vitest|测试用例|断言|验证|构建|编译)`?\s*"
    r"(?:检查\s*)?(?:有\s*\d+\s*(?:项|个|条))?\s*"
    rf"(?:{_FAILURE_RESULT}|error\b)"
    r"|(?<![A-Za-z0-9_])ruff`?\s+[A-Z]+\d{3,4}(?![A-Za-z0-9_])|(?:无法|未能|不能)\s*(?:交付|完成)",
    re.IGNORECASE,
)
_ROUTINE_NOTE_RE = re.compile(
    r"(?:临时(?:文件|目录|克隆|仓库)|(?:/var)?/tmp/|弃用(?:提示|警告)|DeprecationWarning|"
    r"未(?:清理|删除)[^，。；;]{0,12}临时|未(?:在)?真机(?:上)?实测)",
    re.IGNORECASE,
)

_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "have",
    "will",
    "task",
    "subtask",
    "please",
    "check",
    "test",
    "done",
    "none",
    "true",
    "false",
}


def _clean_value(value: str, workdir: str | None = None, *, multiline: bool = False) -> str:
    text = value.strip() if multiline else " ".join(part.strip() for part in value.splitlines() if part.strip())
    if not text or text.lower() in _EMPTY_VALUES:
        return ""
    redacted = step_summary.redact_sensitive(text, workdir).strip()
    if not redacted or SECRET.search(redacted):
        return "[已隐藏]"
    return redacted


def normalize_blocker_kind(value: Any) -> str | None:
    """Accept only declared blocker categories and their documented aliases."""
    if not isinstance(value, str):
        return None
    return _BLOCKER_ALIASES.get(value.strip().strip("`'\"").lower())


def _closeout_fields(body: str) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    current_key: str | None = None
    key_indent = 0
    bulleted_keys: bool | None = None
    answer_fence = ""
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            if current_key == "answer":
                fields[current_key].append("")
            continue
        is_bullet = bool(re.match(r"^[-*+]\s+", line))
        indent = len(raw_line) - len(raw_line.lstrip())
        if current_key == "answer":
            fence = _FENCE_LINE_RE.match(line)
            if answer_fence or fence:
                if not answer_fence:
                    answer_fence = fence[1]
                elif fence and fence[1].startswith(answer_fence) and not fence[2].strip():
                    answer_fence = ""
                fields["answer"].append(raw_line[key_indent:])
                continue
        allow_key = not (
            current_key == "answer"
            and ((is_bullet and bulleted_keys is False) or indent > key_indent)
        )
        if allow_key:
            m = re.match(r"^(?:[-*+]\s+)?([A-Za-z_\u4e00-\u9fff/ ]{1,24})\s*[:：]\s*(.*)$", line)
            if m:
                raw_key = m.group(1).strip().lower().replace(" ", "_")
                canonical = _KEY_ALIASES.get(raw_key) or _KEY_ALIASES.get(m.group(1).strip())
                if canonical:
                    if bulleted_keys is None:
                        bulleted_keys = is_bullet
                    current_key = canonical
                    key_indent = indent
                    val = m.group(2).strip()
                    fields.setdefault(canonical, [])
                    if val:
                        fields[canonical].append(val)
                    continue
        if current_key is not None:
            cleaned_item = raw_line[key_indent:] if current_key == "answer" else re.sub(r"^[-*+]\s+", "", line)
            if cleaned_item:
                fields[current_key].append(cleaned_item)

    return fields


def _closeout_match(text):
    match = _CLOSEOUT_BLOCK_RE.search(text)
    if match is not None:
        return match
    return next(reversed(list(_CLOSEOUT_ANYWHERE_RE.finditer(text))), None)


def image_fields(text: str | None) -> dict[str, str]:
    """Read media declarations for internal import before display redaction."""
    match = _closeout_match(text or "")
    if match is None:
        return {}
    fields = _closeout_fields(match.group(1))
    return {key: "；".join(fields[key]) for key in ("images", "artifacts") if fields.get(key)}


def _parse_kv_body(body: str, workdir: str | None = None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for key, values in _closeout_fields(body).items():
        if key == "blocker_kind":
            normalized = normalize_blocker_kind("；".join(values))
            if normalized:
                parsed[key] = normalized
            continue
        if key == "answer":
            cleaned = _clean_value("\n".join(values), workdir, multiline=True)
            if "[已隐藏" in cleaned:
                cleaned = "[已隐藏]"
        else:
            cleaned = _clean_value("；".join(values), workdir)
        if not cleaned:
            continue
        if key == "status":
            norm = cleaned.lower().split("|")[0].strip().split()[0]
            if norm in _VALID_STATUSES:
                parsed["status"] = norm
            elif "部分" in cleaned or "partial" in cleaned.lower():
                parsed["status"] = "partial"
            elif "阻塞" in cleaned or "block" in cleaned.lower():
                parsed["status"] = "blocked"
            elif cleaned in ("完成", "已完成"):
                parsed["status"] = "done"
        else:
            parsed[key] = cleaned
    return parsed


def extract_closeout(
    text: str | None, *, workdir: str | None = None
) -> tuple[dict[str, str] | None, str]:
    """Parse trailing or embedded <closeout> block and return (closeout_dict, clean_visible_text)."""
    if not text:
        return None, ""
    match = _closeout_match(text)
    if match is None:
        return None, text
    parsed = _parse_kv_body(match.group(1), workdir=workdir)
    clean_text = (text[: match.start()] + text[match.end() :]).strip()
    if not parsed:
        return None, clean_text or text
    return parsed, clean_text


def is_process_only(text: str) -> bool:
    """Return True when text only describes completed activity/process without concrete findings."""
    plain = re.sub(r"^\*\*结论\*\*\s*[:：]\s*", "", text.strip())
    plain = _LIST_ITEM_RE.sub("", plain).strip("*_ 。！？.!，,;；")
    if plain.lower() in _EMPTY_VALUES or plain == "[已隐藏]":
        return True
    if _SUBSTANTIVE_FACT_RE.search(plain):
        return False
    clauses = [
        c.strip()
        for c in re.split(
            r"[，,。！？；;\n]+|并(?=完成|核清|实锤|确认|明确|查清|理清|摸清|搞清|定位|整理|输出|撰写|给出|补充)|\s+and\s+",
            plain,
            flags=re.IGNORECASE,
        )
        if c.strip()
    ]
    if not clauses:
        return True
    return all(_PROCESS_ONLY_CLAUSE_RE.fullmatch(clause) for clause in clauses)


def is_routine_note_only(text: str) -> bool:
    """Return True when text consists solely of non-blocking routine ops notes."""
    notes = [n.strip() for n in re.split(r"[；;\n]+|(?<=。)\s*", text.strip()) if n.strip()]
    if not notes:
        return False
    return all(
        _ROUTINE_NOTE_RE.search(note) and not _VERIFICATION_FAILURE_RE.search(note)
        for note in notes
    )


def _sentence_prefix(text: str, limit: int, *, allow_clause_fallback: bool = False) -> str:
    if len(text) <= limit:
        return text
    masked = _INLINE_MARKUP_RE.sub(lambda match: " " * len(match[0]), text)
    start = _LIST_ITEM_RE.match(text)
    pos = start.end() if start else 0
    ends = _SENTENCE_END_RE.finditer(masked, pos)
    end = max((match.end() for match in ends if match.end() <= limit), default=0)
    if end:
        return text[:end].rstrip()
    if allow_clause_fallback:
        clause_ends = _CLAUSE_END_RE.finditer(masked, pos)
        cend = max((match.end() for match in clause_ends if match.end() <= limit), default=0)
        if cend:
            return text[:cend].rstrip()
        nl = masked.rfind("\n", pos, limit)
        if nl > pos:
            return text[:nl].rstrip()
    return ""


def _summary_units(text: str) -> Iterator[tuple[str, str]]:
    for paragraph in re.split(r"\n[ \t]*\n", text.strip()):
        item: list[str] = []
        separator = "\n\n"
        for line in paragraph.splitlines():
            line = line.strip()
            if item and _LIST_ITEM_RE.match(line):
                yield separator, "\n".join(item)
                item = []
                separator = "\n"
            if line:
                item.append(line)
        if item:
            yield separator, "\n".join(item)


def _excerpt(text: str, *, limit: int = REPORT_PREVIEW_CHARS, max_units: int = 5) -> str:
    parts: list[str] = []
    used = 0
    for separator, unit in _summary_units(text):
        if (
            not unit
            or _DIVIDER_RE.match(unit)
            or _IMAGE_ONLY_RE.match(unit)
            or unit.startswith("|")
            or unit.endswith((":", "："))
            or is_process_only(unit)
        ):
            continue
        sep = separator if parts else ""
        remaining = limit - used - len(sep)
        if len(unit) > remaining:
            if not parts:
                prefix = _sentence_prefix(unit, remaining, allow_clause_fallback=True)
                if prefix:
                    parts.append(prefix)
                    used += len(prefix)
            if parts:
                break
            continue
        parts.append(sep + unit)
        used += len(sep) + len(unit)
        if len(parts) >= max_units:
            break
    return "".join(parts).strip()


def _normalize_heading_title(raw_title: str) -> str:
    title = raw_title.strip("*_# ：:")
    title = re.sub(r"^[^\w\u4e00-\u9fff]+", "", title)
    title = re.sub(r"^(?:\d+|[一二三四五六七八九十]+)[.、)）]\s*", "", title)
    return title.strip("*_ ：:")


def _format_child_headings(section: str) -> str:
    """Turn nested subheadings inside a conclusion section into clean bold lead-ins."""
    return _HEADING_RE.sub(lambda m: f"\n**{m.group(2).strip('*# ')}**\n", section)


def summarize_report(text: str, *, limit: int = REPORT_PREVIEW_CHARS) -> str:
    """Extract the conclusion section or opening takeaways without cutting Markdown blocks."""
    if not text:
        return ""
    prose = _CODE_FENCE_RE.sub("\n", text)
    headings = list(_HEADING_RE.finditer(prose))
    for i, heading in enumerate(headings):
        level = len(heading.group(1))
        title = _normalize_heading_title(heading.group(2))
        if _SUMMARY_HEADING_RE.fullmatch(title):
            end = len(prose)
            for nxt in headings[i + 1 :]:
                if len(nxt.group(1)) <= level:
                    end = nxt.start()
                    break
            section = _format_child_headings(prose[heading.end() : end])
            if excerpt := _excerpt(section, limit=limit, max_units=5):
                return excerpt

    # Fallback: prefer substantive opening block before the first level-2+ section
    first_major = next((h for h in headings if len(h.group(1)) >= 2), None)
    if first_major is not None:
        opening = _HEADING_RE.sub("\n", prose[: first_major.start()])
        if excerpt := _excerpt(opening, limit=limit, max_units=4):
            return excerpt

    return _excerpt(_HEADING_RE.sub("\n", prose), limit=limit, max_units=4)


def _readonly_pytest_skip_evidence(note: str, sandbox: str | None) -> bool:
    return bool(
        sandbox == "read-only" and _PYTEST_RE.search(note)
        and _READONLY_TEMP_RE.search(note) and _PYTEST_NOT_RUN_RE.search(note)
    )


def _verification_note_failed(note: str, sandbox: str | None, *, verified: bool = False) -> bool:
    # Ignore the startup error, never a separately reported assertion, lint error or failed test count.
    if _readonly_pytest_skip_evidence(note, sandbox):
        return bool(_CONCRETE_FAILURE_RE.search(note))
    return bool(
        _VERIFICATION_FAILURE_RE.search(note)
        or (verified and sandbox == "read-only" and _CONCRETE_FAILURE_RE.search(note))
    )


def _unresolved_verification_note(value: str, sandbox: str | None) -> str:
    """Walk backward so passing evidence never excuses a subsequent failure."""
    later_pass = final_pass = False
    for note in reversed(_NOTE_SPLIT_RE.split(value)):
        current = _RECOVERED_CHECK_RE.sub(" passed ", note)
        if _verification_note_failed(current, sandbox, verified=True):
            if not (final_pass or (later_pass and _HISTORICAL_FAILURE_RE.search(note))):
                return note.strip()
        else:
            later_pass |= bool(_VERIFICATION_PASS_RE.search(current))
            final_pass |= bool(_FINAL_PASS_OVERRIDE_RE.search(current))
    return ""


def _risk_notes(data: dict[str, Any]) -> Iterator[str]:
    value = _clean_value(str(data.get("risk") or ""))
    if not value or value == "[已隐藏]":
        return
    # Legacy/incomplete closeouts may use risk alone to declare a blocker.
    # With explicit completion, free-form risk is advisory unless backed by a
    # declared blocker or by a direct statement that a check did not pass.
    advisory = (data.get("status") == "done"
                and normalize_blocker_kind(data.get("blocker_kind")) in (None, "none"))
    for part in _NOTE_SPLIT_RE.split(value):
        note = part.strip()
        if note and (not advisory or _DIRECT_CHECK_FAILURE_RE.fullmatch(note)):
            yield note


def verification_failed(
    closeout: dict[str, Any], *, sandbox: str | None = None, task_mode: str | None = None,
) -> bool:
    # In a completed analysis, legacy risk notes can describe the subject rather than the report.
    if not (task_mode in ANALYSIS_TASK_MODES and closeout.get("status") == "done"):
        if any(_verification_note_failed(note, sandbox) for note in _risk_notes(closeout)):
            return True
    return bool(_unresolved_verification_note(str(closeout.get("verified") or ""), sandbox))


def verification_passed(
    closeout: dict[str, Any], *, sandbox: str | None = None, task_mode: str | None = None,
) -> bool:
    return not verification_failed(closeout, sandbox=sandbox, task_mode=task_mode) and bool(
        _VERIFICATION_PASS_RE.search(str(closeout.get("verified") or ""))
    )


def delivery_risk(
    closeout: dict[str, str], *, task_status: str = "done", sandbox: str | None = None,
    error: str | None = None, include_verified: bool = True,
) -> str:
    """Select a runtime error or current blocker, never a lessons-learned note."""
    if task_status == "failed" and (reason := _clean_value(error or "")) and reason != "[已隐藏]":
        return _short_blocker(reason)
    for note in _risk_notes(closeout):
        if _verification_note_failed(note, sandbox) or not (
            _readonly_pytest_skip_evidence(note, sandbox) or _ROUTINE_NOTE_RE.search(note)
        ):
            return _short_blocker(note)
    if include_verified and (note := _unresolved_verification_note(
        _clean_value(str(closeout.get("verified") or "")), sandbox,
    )):
        return _short_blocker(note)
    return ""


def _short_blocker(note: str) -> str:
    return _sentence_prefix(note, 140, allow_clause_fallback=True) or note[:140].rstrip("，,；;：: ")


def _wrapup_notes(data: dict[str, Any]) -> str:
    return "\n".join(str(data.get(key) or "") for key in ("risk", "pitfalls", "answer", "verified"))


def has_material_gap(data: dict[str, Any]) -> bool:
    return bool(_MATERIAL_GAP_RE.search(_wrapup_notes(data)))


def normalize_restart_activation(
    data: dict[str, str], *, suggested: bool, blocked: bool, sandbox: str | None,
) -> None:
    """Resolve only an explicitly declared, host-observed activation-only handoff."""
    if data.pop("activation", None) != restart_suggestion.STATUS or not suggested or blocked:
        return
    status = data.get("status")
    kind = data.get("blocker_kind")
    if (data.get("risk") or data.get("next") or has_material_gap(data)
            or verification_failed(data, sandbox=sandbox)):
        return
    if status == "partial" and kind in (None, "none", "human_gate"):
        if not verification_passed(data, sandbox=sandbox):
            return
        data.update(status="done", blocker_kind="none")
    elif status != "done" or kind not in (None, "none"):
        return
    data["activation"] = restart_suggestion.STATUS


def has_restart_activation(data: dict[str, str]) -> bool:
    return data.get("status") == "done" and data.get("activation") == restart_suggestion.STATUS


def has_async_wrapup(data: dict[str, Any], *, sandbox: str | None = None) -> bool:
    return (
        data.get("status") == "partial"
        and normalize_blocker_kind(data.get("blocker_kind")) in (None, "none")
        and not verification_failed(data, sandbox=sandbox)
        and not has_material_gap(data)
        and bool(_ASYNC_WRAPUP_RE.search(_wrapup_notes(data)))
    )


def _covers_risk(answer: str, risk: str) -> bool:
    note = re.sub(r"[^\w]", "", risk.casefold())
    if not note:
        return False
    critical = re.compile(r"\d+|尚未|未|不|失败|failed\b|\bnot\b", re.IGNORECASE)
    markers = critical.findall(risk.casefold())
    for sentence in re.split(r"[。！？；;\n]|(?<=[.!?])\s", answer):
        normalized = re.sub(r"[^\w]", "", sentence.casefold())
        if markers != critical.findall(sentence.casefold()):
            continue
        if note in normalized or (
            len(note) >= 10 and SequenceMatcher(None, note, normalized, autojunk=False).ratio() >= 0.82
        ):
            return True
    return False


def delivery_notice(
    data: dict[str, str], answer: str, *, task_status: str = "done", sandbox: str | None = None,
    error: str | None = None,
) -> str:
    status = task_status if task_status in _INCOMPLETE_LABELS else data.get("status", "done")
    risk = delivery_risk(data, task_status=task_status, sandbox=sandbox, error=error)
    if risk and _covers_risk(answer[:2000], risk):
        return ""
    if not risk and status not in _INCOMPLETE_LABELS:
        return ""
    pending_wrapup = status == "partial" and has_async_wrapup(data, sandbox=sandbox)
    label = "待收尾" if pending_wrapup else _INCOMPLETE_LABELS.get(
        status, "交付风险"
    )
    if not risk and pending_wrapup and _ASYNC_WRAPUP_RE.search(answer):
        return ""
    return f"> **{label}**：{risk}" if risk else f"> **{label}**"


def receipt_body(text: str) -> str:
    body, _, last = text.rpartition("\n\n")
    if (last or text).startswith(_NEXT_PREFIX):
        text = body
        body, _, last = text.rpartition("\n\n")
    return body if _RISK_NOTE_RE.fullmatch(last or text) else text


def _space_long_answer(answer: str) -> str:
    if len(answer) < 300 or "\n" in answer:
        return answer
    masked = _INLINE_MARKUP_RE.sub(lambda match: " " * len(match[0]), answer)
    ends = sorted(match.end() for pattern in (_SENTENCE_END_RE, _CLAUSE_END_RE)
                  for match in pattern.finditer(masked))
    paragraphs = []
    start = 0
    for end in ends:
        if end - start >= 85 and len(answer) - end >= 45:
            paragraphs.append(answer[start:end].strip())
            start = end
    return "\n\n".join([*paragraphs, answer[start:].strip()])


def format_closeout_receipt(
    closeout: dict[str, str],
    clean_result: str = "",
    *,
    has_report: bool = False,
    full: bool = False,
    task_status: str = "done",
    sandbox: str | None = None,
    error: str | None = None,
) -> str:
    """Format a user-facing chat receipt or full structured fallback for metadata-only results."""
    raw_answer = _clean_value(closeout.get("answer") or "", multiline=True)
    limit = REPORT_PREVIEW_CHARS if has_report else LONG_REPLY_REPORT_CHARS
    answer = ""
    if raw_answer and "[已隐藏" not in raw_answer and not is_process_only(raw_answer):
        answer = raw_answer
        if not full:
            if len(answer) > limit:
                answer = _excerpt(answer, limit=limit)
            spaced = _space_long_answer(answer)
            if not has_report or len(spaced) <= limit:
                answer = spaced
    did = _clean_value(closeout.get("did") or "")
    if did == "[已隐藏]":
        did = ""
    if not answer and has_report:
        answer = summarize_report(clean_result, limit=limit)
    if not answer and did and (full or not is_process_only(did)):
        prefix = "**结论**："
        if not full and has_report and len(prefix + did) > limit:
            did = _excerpt(did, limit=limit - len(prefix))
        if did and (full or len(did) <= limit):
            answer = prefix + did
    if not answer:
        answer = _GENERIC_REPORT_FALLBACK if has_report else (clean_result or did)

    lines = [answer] if answer else []
    if not full and (notice := delivery_notice(closeout, answer, task_status=task_status, sandbox=sandbox, error=error)):
        if has_report:
            # Keep risk/blocked notices even when the preview already fills the budget.
            room = max(0, REPORT_PREVIEW_CHARS - len(notice) - 2)
            if len(answer) > room:
                trimmed = _excerpt(answer, limit=room)
                lines = [trimmed] if trimmed else []
        lines.append(notice)
    if not full:
        if not has_report:
            next_step = _clean_value(closeout.get("next") or "")
            if next_step and next_step != "[已隐藏]":
                lines.append(_NEXT_PREFIX + next_step)
        return "\n\n".join(lines) or "后台任务已完成。"

    details: list[str] = []
    for key, label in (
        ("artifacts", "产物"),
        ("verified", "验证"),
        ("pitfalls", "遗留与踩坑"),
        ("risk", "交付风险"),
        ("next", "可选下一步"),
    ):
        val = _clean_value(closeout.get(key) or "")
        if val and val != "[已隐藏]":
            details.append(f"- **{label}**：{val}")

    if details:
        lines.append("\n".join(details))
    return "\n\n".join(lines) or "后台任务已完成。"

def delivery_reply(
    data: dict[str, str], result: str, *, report_path: str | None, task_status: str,
    sandbox: str | None, error: str | None = None,
) -> str:
    """Keep the delivered body when no archived report needs a receipt."""
    if report_path or (data and task_status != "done"):
        return format_closeout_receipt(
            data, result, has_report=bool(report_path), task_status=task_status, sandbox=sandbox, error=error,
        )
    notice = delivery_notice(data, result, task_status=task_status, sandbox=sandbox, error=error)
    return "\n\n".join(filter(None, (result, notice)))


def merge_closeouts(items: list[dict[str, str]]) -> dict[str, str]:
    """Merge multiple per-turn closeout dicts without dropping prior turn artifacts or findings."""
    valid = [item for item in items if isinstance(item, dict) and item]
    if not valid:
        return {}
    if len(valid) == 1:
        merged = dict(valid[0])
        declared = normalize_blocker_kind(merged.get("blocker_kind"))
        if declared:
            merged["blocker_kind"] = declared
        else:
            merged.pop("blocker_kind", None)
        if merged.get("status") == "done" and not declared:
            merged["blocker_kind"] = "none"
        return merged

    merged: dict[str, str] = {}
    status = None
    status_index = 0
    for index, item in enumerate(valid):
        st = (item.get("status") or "").strip().lower()
        if st in _VALID_STATUSES:
            status, status_index = st, index
    if status:
        merged["status"] = status

    # Answer: preserve primary answer and concisely append follow-up answer when both exist
    answers: list[str] = []
    for item in valid:
        ans = (item.get("answer") or "").strip()
        if ans and ans != "[已隐藏]" and ans not in answers:
            answers.append(ans)
    if answers:
        combined = answers[0]
        for extra in answers[1:]:
            candidate = f"{combined}\n\n补充：{extra}"
            if len(candidate) <= LONG_REPLY_REPORT_CHARS:
                combined = candidate
            else:
                combined = extra
        merged["answer"] = combined

    # Keep verification in order, including a failure that recurs after a passing turn.
    for key in ("did", "artifacts", "images", "verified", "pitfalls"):
        parts: list[str] = []
        for item in valid:
            val = (item.get(key) or "").strip()
            if val and val != "[已隐藏]" and (key == "verified" or val not in parts):
                parts.append(val)
        if parts:
            merged[key] = "；".join(parts)

    # A successful closeout resets earlier blockers and risks, not findings or evidence.
    current_turns = valid[status_index:] if status == "done" else valid
    for key in ("risk", "next"):
        for item in reversed(current_turns if key == "risk" else valid):
            val = (item.get(key) or "").strip()
            if val and val != "[已隐藏]":
                merged[key] = val
                break
    # Only the latest receipt can say activation is the sole remaining item.
    if activation := valid[-1].get("activation"):
        merged["activation"] = activation

    for item in reversed(current_turns):
        if declared := normalize_blocker_kind(item.get("blocker_kind")):
            merged["blocker_kind"] = declared
            break
    if status == "done" and "blocker_kind" not in merged:
        merged["blocker_kind"] = "none"

    return merged


def format_closeout_block(data: dict[str, str]) -> str:
    """Serialize a structured closeout dict back into a canonical <closeout> block."""
    if not data:
        return ""
    lines = ["<closeout>"]
    ordered_keys = (
        "status", "blocker_kind", "activation", "answer", "did", "artifacts",
        "images", "verified", "pitfalls", "risk", "next",
    )
    for key in ordered_keys:
        val = (data.get(key) or "").strip()
        if val:
            lines.append(f"{key}: {val}")
    lines.append("</closeout>")
    return "\n".join(lines)


def _normalize_workdir(workdir: str | None) -> str:
    raw = (workdir or "").strip()
    if not raw:
        return ""
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw.rstrip("/")


def _tokenize(text: str) -> set[str]:
    if not text:
        return set()
    tokens: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9_./-]{2,}", text.lower()):
        cleaned = word.strip("./-_")
        if len(cleaned) >= 2 and cleaned not in _STOPWORDS:
            tokens.add(cleaned)
            if "/" in cleaned:
                for seg in cleaned.split("/"):
                    if len(seg) >= 2 and seg not in _STOPWORDS:
                        tokens.add(seg)
    for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if len(phrase) <= 4:
            tokens.add(phrase)
        for idx in range(len(phrase) - 1):
            tokens.add(phrase[idx : idx + 2])
    return tokens


def recall_experience_digest(
    db: sqlite3.Connection,
    *,
    workdir: str | None,
    query: str,
    exclude_id: int | None = None,
    limit: int = 3,
    max_chars: int = 520,
    strict_workdir: bool = False,
    extra_secrets: tuple[str, ...] = (),
) -> str:
    """Silently recall recent, verified-local lessons matching workdir and task keywords."""
    from backend.plugins.secrets import redact

    target_dir = _normalize_workdir(workdir)
    query_tokens = _tokenize(query)
    if not target_dir and not query_tokens:
        return ""

    rows = db.execute(
        """SELECT id, title, workdir, owner, task_mode, runner_meta
           FROM subtasks
           WHERE owner='main' AND local_analysis=0 AND status IN ('done', 'failed')
             AND runner_meta IS NOT NULL
             AND (? IS NULL OR id != ?)
           ORDER BY id DESC
           LIMIT 40""",
        (exclude_id, exclude_id),
    ).fetchall()

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for rank, row in enumerate(rows):
        meta = taint_policy.subtask_meta(row)
        if taint_policy.subtask_is_externally_tainted(dict(row, runner_meta=meta)):
            continue
        co = meta.get("closeout")
        if not isinstance(co, dict):
            continue
        verified = (co.get("verified") or "").strip()
        pitfalls = (co.get("pitfalls") or "").strip()
        did = (co.get("did") or "").strip()
        answer = (co.get("answer") or "").strip()
        artifacts = (co.get("artifacts") or "").strip()
        if not (verified or pitfalls or did):
            continue
        # Only recall entries that carry actionable verification/pitfall or concrete artifact experience
        if not (verified or pitfalls) and not artifacts:
            continue

        row_dir = _normalize_workdir(row["workdir"] or meta.get("workdir"))
        if strict_workdir and not (target_dir and (row_dir == target_dir or row_dir.startswith(target_dir + "/"))):
            continue
        same_dir = bool(target_dir and row_dir and target_dir == row_dir)
        related_dir = bool(
            target_dir
            and row_dir
            and not same_dir
            and (
                row_dir.startswith(target_dir + "/")
                or target_dir.startswith(row_dir + "/")
            )
        )

        cand_text = " ".join(
            part for part in (row["title"], answer, did, artifacts, verified, pitfalls) if part
        )
        if SECRET.search(cand_text) or (strict_workdir and redact(cand_text, extra_secrets) != cand_text):
            continue
        overlap = len(query_tokens & _tokenize(cand_text)) if query_tokens else 0

        # Guard against injecting unrelated tasks
        if not same_dir and not related_dir and overlap < 2:
            continue
        if (same_dir or related_dir) and query_tokens and overlap == 0 and not pitfalls:
            # Same repo without keyword overlap: only include if it recorded a concrete pitfall/verification
            if not verified:
                continue

        score = (
            (3.0 if same_dir else (1.2 if related_dir else 0.0))
            + min(overlap, 10) * 0.9
            + (0.8 if pitfalls and pitfalls != "[已隐藏]" else 0.0)
            + (0.5 if verified and verified != "[已隐藏]" else 0.0)
            + max(0.0, 0.4 - rank * 0.01)
        )
        if strict_workdir:
            did, verified, pitfalls = (text.replace(target_dir, "[repo]") for text in (did, verified, pitfalls))
        title = (row["title"] or "").strip()
        scored.append(
            (
                score,
                row["id"],
                {
                    "id": row["id"],
                    "title": (title.replace(target_dir, "[repo]") if strict_workdir else title)[:36],
                    "did": did[:100],
                    "verified": verified[:120],
                    "pitfalls": pitfalls[:140],
                },
            )
        )

    if not scored:
        return ""

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    header = "## 近期相关子任务经验参考（静默召回，仅作参考，请以当前实测为准）"
    lines = [header]
    used = len(header)
    for _, _, item in scored[: max(1, limit)]:
        segs: list[str] = []
        if item["verified"] and item["verified"] != "[已隐藏]":
            segs.append(f"验证：{item['verified']}")
        if item["pitfalls"] and item["pitfalls"] != "[已隐藏]":
            segs.append(f"踩坑/遗留：{item['pitfalls']}")
        if not segs and item["did"]:
            segs.append(f"完成：{item['did']}")
        if not segs:
            continue
        line = f"- [#{item['id']} {item['title']}] " + "｜".join(segs)
        if used + 1 + len(line) > max_chars:
            if len(lines) == 1:
                budget = max_chars - used - 1
                if budget > 40:
                    lines.append(line[:budget].rstrip("｜：:,， "))
            break
        lines.append(line)
        used += 1 + len(line)

    return "\n".join(lines) if len(lines) > 1 else ""
