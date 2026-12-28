"""Reply purity sanitizer and main-chat long-reply Markdown archiving."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from backend.core import config, storage
from backend.runtime.step_summary import redact_sensitive

MAX_MAIN_REPORT_BYTES = 512 * 1024
MAIN_CHAT_REPORT_LIMIT = 4000
MAIN_CHAT_HEADING_REPORT_LIMIT = 2500
MAIN_CHAT_SUMMARY_EXPLICIT_LIMIT = 900
MAIN_CHAT_SUMMARY_LIMIT = 560

_CODE_FENCE_RE = re.compile(
    r"(?m)^[ \t]*(?P<fence>(?P<marker>`|~)(?P=marker){2,})[^\n]*\n"
    r"[\s\S]*?(?:^[ \t]*(?P=fence)(?P=marker)*[ \t]*$|\Z)"
)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)")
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
    body = (text or "").strip()
    if not body:
        return False
    if len(body) > MAIN_CHAT_REPORT_LIMIT:
        return True
    heading_count = len(re.findall(r"(?m)^#{2,3}\s+", body))
    if len(body) > MAIN_CHAT_HEADING_REPORT_LIMIT and heading_count >= 3:
        return True
    return False


def _trim_sentence_boundary(text: str, limit: int) -> str:
    clean = " ".join(text.split()).strip()
    if len(clean) <= limit:
        return clean
    # Sentence and clause cuts cannot land inside inline code or an HTML tag.
    boundaries = re.sub(r"`+[^`]+?`+|<[^>]*>", lambda m: " " * len(m[0]), clean)
    window = boundaries[:limit]
    matches = list(_SENTENCE_END_RE.finditer(window))
    if matches:
        return clean[: matches[-1].end()].strip()
    # Try clause boundary (semicolon/comma) only if sentence boundary isn't available within limit
    for punct in ("；", ";", "，", ","):
        idx = window.rfind(punct)
        if idx >= limit // 2:
            return clean[:idx].rstrip("，,；;：:") + "。"
    after = _SENTENCE_END_RE.search(boundaries, pos=limit)
    if after and after.end() <= int(limit * 1.45):
        return clean[: after.end()].strip()
    return ""


def _split_summary_units(body: str) -> list[tuple[str, str]]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", body) if part.strip()]
    units: list[tuple[str, str]] = []
    for p_idx, para in enumerate(paragraphs):
        lines = [line.rstrip() for line in para.splitlines() if line.strip()]
        if lines and _LIST_ITEM_RE.match(lines[0].lstrip()):
            items: list[str] = []
            for line in lines:
                if _LIST_ITEM_RE.match(line.lstrip()) or not items:
                    items.append(line.strip())
                else:
                    items[-1] = f"{items[-1]}\n{line.strip()}"
            for i_idx, item in enumerate(items):
                sep = "\n\n" if p_idx > 0 and i_idx == 0 else ("\n" if i_idx > 0 else "")
                units.append((sep, item))
        else:
            units.append(("\n\n" if p_idx > 0 else "", para))
    return units


def _trim_units(body: str, limit: int) -> str:
    body = body.strip()
    if len(body) <= limit:
        return body
    units = _split_summary_units(body)
    if not units:
        return "完整回复已保存为 Markdown 报告，点击下方卡片查看全文。"
    selected: list[str] = []
    total = 0
    for sep, unit in units:
        addition = (sep if selected else "") + unit
        if total + len(addition) <= limit:
            selected.append(addition)
            total += len(addition)
        else:
            if selected and selected[-1].rstrip().endswith((":", "：")):
                rem = limit - total - len(sep)
                if rem >= 30:
                    tail = _trim_sentence_boundary(unit, rem)
                    if tail and len(tail) <= rem:
                        selected.append(sep + tail)
            break
    if selected:
        out = "".join(selected).strip()
        if out.endswith((":", "：")):
            # Avoid leaving a dangling colon heading without an item
            parts = out.rsplit("\n", 1)
            if len(parts) == 2 and parts[0].strip():
                out = parts[0].strip()
        return out
    first = _trim_sentence_boundary(units[0][1], limit)
    return first or "完整回复已保存为 Markdown 报告，点击下方卡片查看全文。"


def _clean_heading_title(raw: str) -> str:
    title = re.sub(r"^#{1,4}\s+", "", raw.strip())
    title = re.sub(r"^\*+|\*+$", "", title).strip()
    title = re.sub(r"^[一二三四五六七八九十]+[、.．]\s*", "", title)
    title = re.sub(r"^\d+[、.．)](?!\d)\s*", "", title)
    return title.strip("：: ")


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


def _extract_section_takeaway(section_body: str, budget: int) -> str:
    """Extract crisp, complete-sentence highlights from a Markdown section."""
    lines = [line.strip() for line in section_body.splitlines() if line.strip()]
    if not lines:
        return ""
    # Prefer top-level numbered bold items (e.g. **1. 顶配上限队：`...`** or 1. **通用首选：`...`**)
    # over nested explanation bullets (e.g. - **琉音**是...).
    numbered_highlights: list[str] = []
    bullet_highlights: list[str] = []
    for line in lines:
        m_num = re.match(
            r"^(?:\d+[.、)]\s+\*\*([^*]{2,72})\*\*|\*\*\d+[.、)]\s*([^*]{2,72})\*\*)[：:\s]*(.*)$",
            line,
        )
        if m_num:
            head = (m_num.group(1) or m_num.group(2) or "").strip().rstrip("：:")
            if head and head not in numbered_highlights:
                numbered_highlights.append(head)
            continue
        m_bul = re.match(r"^[-*+]\s+\*\*([^*]{2,48})\*\*[：:\s]*(.*)$", line)
        if m_bul:
            head = m_bul.group(1).strip().rstrip("：:")
            if head and head not in bullet_highlights:
                bullet_highlights.append(head)
    highlights = (numbered_highlights or bullet_highlights)[:4]
    if highlights:
        joined = "；".join(highlights) + "。"
        if len(joined) <= budget:
            return joined
        # Fit as many complete highlights as possible
        kept: list[str] = []
        for h in highlights:
            cand = "；".join([*kept, h]) + "。"
            if len(cand) <= budget:
                kept.append(h)
            else:
                break
        if kept:
            return "；".join(kept) + "。"

    # Fallback: first non-code paragraph/list line at sentence boundary
    for line in lines:
        if line.startswith("|"):
            continue
        cleaned = _LIST_ITEM_RE.sub("", line).strip()
        if cleaned and not cleaned.endswith((":", "：")):
            takeaway = _trim_sentence_boundary(cleaned, budget)
            if takeaway:
                return takeaway
    return ""


def summarize_main_reply(text: str, limit: int = MAIN_CHAT_SUMMARY_LIMIT) -> str:
    """Build a structured, complete-sentence concise summary for an archived main-chat reply."""
    body = _summary_prose(text or "")
    if not body:
        return "完整回复已保存为 Markdown 报告，点击下方卡片查看全文。"

    # 1. Respect explicit summary heading if present
    explicit = re.search(
        r"(?ims)^#{1,3}\s*(?:核心结论摘要|结论摘要|摘要|执行摘要|概要)\s*$\n(.*?)(?=^#{1,3}\s|\Z)",
        body,
    )
    if explicit:
        sec = explicit.group(1).strip()
        if sec:
            return _trim_units(sec, MAIN_CHAT_SUMMARY_EXPLICIT_LIMIT)

    # 2. Structured Markdown with ## / ### sections (or standalone **1. ...** section titles)
    heading_matches = list(re.finditer(r"(?m)^#{2,3}\s+(.+)$", body))
    if len(heading_matches) < 2:
        bold_sections = list(re.finditer(r"(?m)^\*\*\d+[.、]\s*([^\n*]{2,40})\*\*\s*$", body))
        if len(bold_sections) >= 2:
            heading_matches = bold_sections
    if heading_matches:
        parts: list[str] = []
        lead_raw = body[: heading_matches[0].start()].strip()
        lead_raw = re.sub(r"(?m)^#\s+[^\n]+\n*", "", lead_raw).strip()
        if lead_raw:
            first_para = re.split(r"\n\s*\n", lead_raw, maxsplit=1)[0].strip()
            lead = _trim_sentence_boundary(first_para, 170)
            if lead:
                parts.append(lead)

        bullets: list[str] = []
        used = sum(len(p) for p in parts)
        for idx, match in enumerate(heading_matches[:5]):
            title = _clean_heading_title(match.group(1))
            if not title:
                continue
            start = match.end()
            end = heading_matches[idx + 1].start() if idx + 1 < len(heading_matches) else len(body)
            sec_body = body[start:end].strip()
            remaining = limit - used - (len("\n\n") if parts else 0) - len(bullets) - len(title) - 10
            if remaining < 24:
                break
            takeaway = _extract_section_takeaway(sec_body, min(180, remaining))
            bullet = f"- **{title}**：{takeaway}" if takeaway else f"- **{title}**"
            addition_len = len(bullet) + (1 if bullets else (2 if parts else 0))
            if used + addition_len <= limit:
                bullets.append(bullet)
                used += addition_len
            else:
                break

        if bullets:
            parts.append("\n".join(bullets))
        if parts:
            return "\n\n".join(parts).strip()

    # 3. Fallback: boundary-safe paragraph/item/sentence summary (never truncates mid-sentence or adds …)
    plain = re.sub(r"(?m)^#{1,3}\s+[^\n]+\n*", "", body).strip()
    return _trim_units(plain or body, limit)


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
