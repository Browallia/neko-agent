"""Reply purity sanitizer and main-chat long-reply Markdown archiving."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from backend.core import config, i18n, storage
from backend.core.reply_limits import LONG_REPLY_REPORT_CHARS, REPORT_PREVIEW_CHARS
from backend.runtime.step_summary import redact_sensitive

MAX_MAIN_REPORT_BYTES = 512 * 1024

_CODE_FENCE_RE = re.compile(
    r"(?m)^[ \t]*(?P<fence>(?P<marker>`|~)(?P=marker){2,})[^\n]*\n"
    r"[\s\S]*?(?:^[ \t]*(?P=fence)(?P=marker)*[ \t]*$|\Z)"
)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
_PREVIEW_HEADING_RE = re.compile(r"^#{1,6}(?:\s|$)|^\*\*\S.*?\*\*[：:]?$|[：:]$")
_SUMMARY_TITLE_RE = re.compile(
    r"(?:核心结论摘要|结论摘要|结论|摘要|执行摘要|概要|(?:executive )?summary|conclusion|bottom line)",
    re.IGNORECASE,
)
_SENTENCE_END_RE = re.compile(r"(?:[。！？]|(?<!\d)[.!?](?=\s|$))(?:[”’」』）)\]]*)")

# Unmistakable internal-monologue cues (used to validate mid-stream handoff pivots).
_META_CONTEXT_CUES = re.compile(
    r"先看一下归类|来组织回复内容|检查格式规则|应用工具(?:调用)?协议|assign_space"
    r"|不需要调用(?:其他|任何|额外的?)?(?:应用)?工具|无需调用(?:其他|任何|额外的?)?(?:应用)?工具"
    r"|核验过的一手信息|直接回复用户|最后温柔问一句|不要用\s*emoji|em\s*dash"
    r"|整理后(?:直接)?回复用户|组织(?:一下)?回复"
    r"|let(?:'s| me) (?:organize|structure|draft)[^.\n]{0,40}(?:reply|response|answer)"
    r"|reply(?:ing)? directly to the user|no (?:more )?(?:application )?tools? needed"
    r"|checking formatting rules",
    re.IGNORECASE,
)

# Mid-stream handoff pivots where the model finishes internal drafting/self-check and starts the actual user reply.
_STRONG_PIVOT_PATTERNS = (
    # Always unmistakable agent-protocol handoffs (valid even without extra cues before them)
    (
        True,
        re.compile(
            r"检查格式规则[^\n]*?[。！!]?\s*(?:好了[，,！!]?\s*)?(?:现在)?(?:直接输出|开始输出|直接回复(?:用户)?)[。！!：:\s]*"
        ),
    ),
    (
        True,
        re.compile(
            r"(?:不需要|无需|不用)调用(?:其他|任何|额外的?)?(?:应用)?工具[，,。；;！!]?\s*"
            r"(?:现在|这里)?直接(?:用[^。！!\n]{0,36})?(?:回复(?:用户)?|输出(?:最终答复|回答|正文)?|给出(?:最终)?(?:回复|答复))[。！!：:\s]*"
        ),
    ),
    (
        True,
        re.compile(
            r"(?:No (?:more )?(?:application )?tools? (?:calls? )?(?:are )?needed|Checking formatting rules[^.\n]*)[.,!]?\s*"
            r"(?:Now\s+)?(?:reply(?:ing)? directly to the user|output(?:ting)? (?:the )?final (?:answer|response))[.:!\s]*",
            re.IGNORECASE,
        ),
    ),
    # Contextual handoffs (only trigger if preceding text contains clear meta-monologue cues)
    (
        False,
        re.compile(
            r"(?:^|\n|[。！？!])(?:\s*)(?:好了|行了|可以了|没问题了)[，,！!]\s*"
            r"(?:现在|下面|这里)?(?:直接输出|开始输出|直接回复(?:用户)?|开始回复)[。！!：:\s]*"
        ),
    ),
    (
        False,
        re.compile(
            r"(?:^|\n)(?:为了避免[^。\n]{0,32}(?:延迟|绕路)[，,]?)?(?:这里|现在)?直接"
            r"(?:给出|输出)[^。！!\n]{0,24}(?:中文)?(?:回复|答复)(?:就好|即可)?[。！!：:\s]*"
        ),
    ),
)

# Strict leading meta-monologue paragraph/line openers.
# Designed so normal assistant-to-user prose (addressing "你/您" or "帮你") is never matched.
_LEADING_META_BLOCK_RE = re.compile(
    r"^(?:"
    # "非常清晰完整了！我们来把所有核验过的一手信息做个干净利落的整理，直接回复用户："
    r"(?:非常清晰完整了|非常清晰了|信息已经?(?:非常)?清晰|已经?核验完成|核实完毕|都查清楚了)[！!。，,\s]*"
    r"(?:(?:我们来|我来|下面|现在|接下来)[^\n]{0,80})?(?:直接回复用户|回复用户|直接输出|直接给出(?:最终)?(?:回复|答复))[：:。！!]*"
    r"|(?:好的|嗯|行|明白了|清楚了)[，,！!。]\s*(?:信息已经?[^\n]{0,40}[，,。]\s*)?"
    r"(?:下面|现在|接下来)?(?:我们来|我来)?[^\n]{0,60}(?:直接)?(?:回复|回答)用户[：:。！!]*"
    r"|(?:我们来|我来|下面我来|下面来|现在来|接下来)?(?:把[^\n]{0,50})?(?:做个[^\n]{0,20})?"
    r"(?:整理|组织|汇总|总结|梳理)[^\n]{0,40}(?:直接)?(?:回复|回答|呈现给)用户[：:。！!]*"
    r"|(?:先|下面|接下来|现在)?(?:来)?(?:看一下|看看|考虑一下|判断一下|确认一下)"
    r"(?:空间)?(?:归类|是否需要调用(?:应用)?工具|工具调用)[：:，,。]?[^\n]*"
    r"|(?:来|现在来|下面来|我们来)?(?:组织|构思|起草|规划)(?:一下)?(?:回复|答复|回答)(?:内容|结构|正文)[^\n]*"
    r"|(?:检查|核对)(?:一下)?(?:格式|排版|回复|输出)规则[：:，,]?[^\n]*"
    r"|(?:不需要|无需|不用)调用(?:其他|任何|额外的?)?(?:应用)?工具[^\n]*"
    r"|(?:好了|行了|可以了)[，,！!]\s*(?:现在|下面)?(?:直接输出|直接回复(?:用户)?)[。！!：:]*"
    r"|(?:为了避免[^。\n]{0,32}(?:延迟|多绕一轮)[，,]?)\s*(?:这里|现在)?直接(?:给出|输出)[^\n]{0,30}(?:回复|答复)[^\n]*"
    r"|(?:Everything is (?:clear|ready|verified)[^.\n]{0,40}[.,!]?\s*)?"
    r"Let(?:'s| me) (?:organize|structure|compile|draft|summarize)[^\n]{0,80}(?:reply|respond|answer|output)(?: directly)? to the user[.:!]*"
    r"|No (?:more )?(?:application )?tools? (?:calls? )?(?:are )?needed[^\n]*"
    r"|Checking formatting rules[^\n]*"
    r")$",
    re.IGNORECASE,
)

# Inline sentence prefix on the very first line (when model didn't insert a newline after self-talk).
_LEADING_INLINE_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:检查格式规则[^。\n]{0,120}[。！!]\s*)?(?:好了|行了)[，,！!]\s*(?:直接输出|直接回复(?:用户)?)[。！!：:\s]+"
    r"|(?:不需要|无需|不用)调用(?:其他|任何|额外的?)?(?:应用)?工具[，,。]?\s*"
    r"(?:直接(?:用[^。！!\n]{0,32})?(?:回复(?:用户)?|输出(?:最终答复|正文)?))[。！!：:\s]+"
    r"|(?:非常清晰完整了|已经核验完成)[！!。，,\s]*(?:我们来|我来)?[^。\n]{0,70}直接回复用户[：:。！!\s]+"
    r"|直接回复用户[：:]\s*"
    r"|(?:No (?:more )?(?:application )?tools? needed[.,]?\s*)?(?:Replying|Respond(?:ing)?) directly to the user[.:!\s]+"
    r")",
    re.IGNORECASE,
)

_TRAILING_META_BLOCK_RE = re.compile(
    r"^(?:检查格式规则|格式自检|Checking formatting rules)[：:，,\s].*$",
    re.IGNORECASE | re.DOTALL,
)


# Require a drafting directive or a decision about this turn, rather than a tool-name mention.
_RESEARCH_SELF_TALK_RE = re.compile(
    r"(?:完全看明白了[！!]\s*)(?:非常简洁干净[。！!]\s*)?"
    r"(?=(?:信息已|(?:现在|接下来)?直接[^。！？\n]{0,24}回复用户))"
    r"|完全看明白了[！!]\s*[^。！？\n]{0,48}直接[^。！？\n]{0,24}回复用户[。！？：:]"
    r"|(?:信息|资料|结论)(?:都)?已(?:经)?[^。！？\n]{0,32}(?:核实|查清|核验)"
    r"[^。！？\n]{0,48}直接[^。！？\n]{0,24}回复用户[^。！？\n]*[。！？]"
    r"|(?:现在|这里)(?:只需)?(?:简洁|简明|直接)(?:地)?回复用户(?:即可|就好)[。！？](?=\s*\S)"
    r"|(?:现在|接下来)直接(?:简明利落地|简洁地)?回复用户[：:。！？]"
    r"|直接(?:简明利落地|简洁地)回复用户(?=[，,：:。！？])[^。！？\n]*[。！？]"
)
_SELF_TALK_STYLE_RE = re.compile(
    r"用自然[、，, ]?简洁的中文总结(?:即可|就好)[^。！？\n]*[。！？]"
)

_TOOL_SELF_CHECK_RE = re.compile(
    r"按照系统规则[，,]\s*(?:这里|本轮)\s*(?:不需要|不用|无需)"
    r"(?:弹出?|调用)\s*`?(?:present_options|dispatch_subtask)`?"
    r"(?=[（(，,。！？\s]|$)[^。！？\n]*[。！？]"
)
_QUOTED_EXAMPLE_RE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|`+[^`\n]+`+")
_RESEARCH_SELF_TALK_START_RE = re.compile(r"(?m)(?:^|(?<=[。！？]))[ \t]*")


def _strip_research_self_talk(text: str) -> str:
    ranges = _code_ranges(text)
    ranges.extend((m.start(), m.end()) for m in _QUOTED_EXAMPLE_RE.finditer(text))
    for start in _RESEARCH_SELF_TALK_START_RE.finditer(text):
        if _in_ranges(start.end(), ranges):
            continue
        match = _RESEARCH_SELF_TALK_RE.match(text, start.end())
        if match is None:
            tool_check = _TOOL_SELF_CHECK_RE.match(text, start.end())
            if tool_check is None or not re.search(
                r"用户只是问|用自然[、，, ]?简洁的中文总结", tool_check[0]
            ):
                continue
            match = tool_check
        end = match.end()
        while True:
            next_start = len(text) - len(text[end:].lstrip())
            next_match = (
                _RESEARCH_SELF_TALK_RE.match(text, next_start)
                or _TOOL_SELF_CHECK_RE.match(text, next_start)
                or _SELF_TALK_STYLE_RE.match(text, next_start)
            )
            if next_match is None:
                break
            end = next_match.end()
        candidate = text[end:].lstrip()
        if candidate:
            return candidate
        prefix = text[:start.start()].rstrip()
        return "" if prefix.startswith("完全看明白了") else prefix
    return text


def _code_ranges(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _CODE_FENCE_RE.finditer(text)]


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in ranges)


def _apply_handoff_pivot(text: str) -> str:
    """If the text contains an internal draft followed by an explicit handoff pivot, slice to the actual reply."""
    ranges = _code_ranges(text)
    best_cut = -1
    for always_strong, pattern in _STRONG_PIVOT_PATTERNS:
        for match in pattern.finditer(text):
            if _in_ranges(match.start(), ranges):
                continue
            prefix = text[: match.start()]
            suffix = text[match.end() :].lstrip()
            if len(suffix) < 12:
                continue
            # Preserve punctuation captured by contextual lookbehind-like group
            if not always_strong and not _META_CONTEXT_CUES.search(prefix):
                continue
            if match.end() > best_cut:
                best_cut = match.end()
    if best_cut > 0:
        candidate = text[best_cut:].lstrip()
        if candidate:
            return candidate
    return text


def _strip_leading_meta(text: str) -> str:
    current = text.lstrip()
    for _ in range(6):
        # 1. Check inline prefix on the first line (e.g. "好了，直接输出。正文...")
        inline = _LEADING_INLINE_PREFIX_RE.match(current)
        if inline:
            rest = current[inline.end() :].lstrip()
            if rest:
                current = rest
                continue

        # 2. Check full leading paragraph (up to blank line) or single first line
        split_para = re.split(r"\n\s*\n", current, maxsplit=1)
        first_para = split_para[0].strip()
        if len(split_para) == 2 and first_para and not first_para.startswith("```"):
            # Only test concise single-paragraph meta blocks (avoid eating long real content)
            if len(first_para) <= 450 and _LEADING_META_BLOCK_RE.match(
                " ".join(first_para.splitlines()).strip()
            ):
                rest = split_para[1].lstrip()
                if rest:
                    current = rest
                    continue

        first_nl = current.find("\n")
        if first_nl != -1:
            first_line = current[:first_nl].strip()
            if (
                first_line
                and len(first_line) <= 220
                and not first_line.startswith("```")
                and _LEADING_META_BLOCK_RE.match(first_line)
            ):
                rest = current[first_nl + 1 :].lstrip()
                if rest:
                    current = rest
                    continue
        break
    return current


def _strip_trailing_meta(text: str) -> str:
    parts = re.split(r"\n\s*\n", text.strip())
    if len(parts) >= 2:
        last = parts[-1].strip()
        if len(last) <= 260 and not last.startswith("```") and _TRAILING_META_BLOCK_RE.match(last):
            candidate = "\n\n".join(parts[:-1]).strip()
            if candidate:
                return candidate
    return text


def sanitize_reply(text: str | None) -> str:
    """Remove leaked model self-talk / draft-handoff monologues without harming normal replies."""
    if not text or not text.strip():
        return text or ""
    original = text.strip()
    cleaned = _strip_research_self_talk(original)
    if not cleaned:
        return ""
    cleaned = _apply_handoff_pivot(cleaned)
    cleaned = _strip_leading_meta(cleaned)
    cleaned = _strip_trailing_meta(cleaned)
    cleaned = cleaned.strip()
    return cleaned


def should_archive_main_reply(text: str | None) -> bool:
    """Return True when a main-chat reply is long enough to archive to memory/reports/."""
    return len((text or "").strip()) > LONG_REPLY_REPORT_CHARS


def _is_preview_heading(line: str) -> bool:
    return bool(_PREVIEW_HEADING_RE.search(_LIST_ITEM_RE.sub("", line.strip())))


def _preview_blocks(body: str) -> list[tuple[str, str, bool]]:
    """Split at headings, paragraphs and list items, preserving Markdown separators."""
    blocks: list[tuple[str, list[str], bool]] = []
    blank = True
    for line in body.splitlines():
        if not line.strip():
            blank = True
            continue
        heading = _is_preview_heading(line)
        if blank or heading or blocks[-1][2] or _LIST_ITEM_RE.match(line.lstrip()):
            blocks.append(("\n\n" if blank else "\n", [], heading))
        blocks[-1][1].append(line.rstrip())
        blank = False
    return [(sep, "\n".join(lines), heading) for sep, lines, heading in blocks]


def _summary_prose(markdown: str) -> str:
    """Remove code before looking for headings, paragraphs or list items."""
    lines = []
    for line in _CODE_FENCE_RE.sub("\n", markdown).splitlines():
        content = _LIST_ITEM_RE.sub("", line.strip())
        if content and (
            not any(char.isalnum() for char in content)
            or content.startswith(("{", "}", "]", "<"))
            or re.match(r'^\[(?![^\]]*\]\()\s*(?:[{"\d]|\[|true\b|false\b|null\b)', content)
            or re.match(r'^"[^"]+"\s*:', content)
        ):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _sentence_prefix(text: str, limit: int) -> str:
    # Don't slice through inline Markdown or cut a structural block mid-item.
    if re.search(r"[`*_~\[\]<>|\\]|(?m:^\s*(?:>|[-+] |\d+[.)] ))", text):
        return ""
    end = 0
    for match in _SENTENCE_END_RE.finditer(text):
        if match.end() > limit:
            break
        end = match.end()
    return text[:end].rstrip()


def summarize_main_reply(
    text: str | None, limit: int = REPORT_PREVIEW_CHARS, *, language: str = i18n.DEFAULT_LANGUAGE,
) -> str:
    """Prefer a lead/summary; otherwise fit whole heading + first-body groups."""
    body = _summary_prose(text or "")
    blocks = _preview_blocks(body)
    omitted = body != (text or "").strip()
    note = i18n.t("chat.report_preview_more", language)
    budget = limit - len(note) - 2  # reserve a paragraph break and a clear ending

    for index, (_, block, heading) in enumerate(blocks[:-1]):
        title = _LIST_ITEM_RE.sub("", block.strip()).strip("# *：:")
        if heading and _SUMMARY_TITLE_RE.fullmatch(title) and not blocks[index + 1][2]:
            omitted = omitted or index != 0 or index + 2 < len(blocks)
            blocks = [blocks[index + 1]]
            break
    else:
        if len(blocks) > 1 and not blocks[0][2]:
            lead = blocks[0][1]
            # A prose introduction is more useful than a list of section labels.
            if not (lead.startswith(("|", ">")) or _LIST_ITEM_RE.match(lead)) and (
                len(lead) <= budget or _sentence_prefix(lead, budget)
            ):
                omitted = True
                blocks = blocks[:1]

    groups: list[tuple[str, str]] = []
    pending: list[str] = []
    for sep, block, heading in blocks:
        pending.extend((sep, block))
        if not heading:
            groups.append((pending[0], "".join(pending[1:])))
            pending.clear()
    full = "".join(sep + group for sep, group in groups).strip()
    if full and not (omitted or pending) and len(full) <= limit:
        return full

    preview = ""
    for sep, group in groups:
        addition = (sep if preview else "") + group
        if len(preview) + len(addition) > budget:
            break
        preview += addition
    if not preview and blocks and not blocks[0][2] and budget > 0:
        preview = _sentence_prefix(blocks[0][1], budget)
    return f"{preview}\n\n{note}" if preview else (note if len(note) <= limit else "…" if limit > 0 else "")


def reports_dir() -> Path:
    return config.ROOT / "memory" / "reports"


def save_main_report(mid: int, text: str) -> str:
    """Persist full main-chat Markdown reply under ROOT/memory/reports/ safely."""
    filename = f"message-{mid}-report.md"
    folder = reports_dir()
    mem_dir = config.ROOT / "memory"
    if mem_dir.is_symlink() or folder.is_symlink():
        raise OSError("报告目录不能是符号链接")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    storage.write(folder / filename, text)
    return filename


def read_main_report(mid: int, filename: str) -> tuple[Path, str] | None:
    """Safely read a persisted main-chat Markdown report, blocking traversal and symlinks."""
    if not filename or not re.fullmatch(rf"message-{mid}-report\.md", filename):
        return None
    relative = Path("memory", "reports", filename)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        directory = os.open(config.ROOT, directory_flags)
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, directory_flags, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(filename, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    return None
                data = file.read(MAX_MAIN_REPORT_BYTES + 1)
        finally:
            os.close(directory)
        if len(data) > MAX_MAIN_REPORT_BYTES:
            return None
        content = data.decode("utf-8")
    except (OSError, UnicodeError):
        return None
    safe_content = redact_sensitive(content, str(config.ROOT))
    return relative, safe_content + ("\n" if content.endswith(("\r", "\n")) else "")
