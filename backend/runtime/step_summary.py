"""Structured, secret-redacting step summarization for background subtasks."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from backend.safety.secret_detector import (
    redact_peer_text,
    redact_secret_fields,
    redact_secrets,
)

MAIN_CHAT_STEP_BUDGET = 6


VALID_KINDS = frozenset({
    "thinking",
    "command",
    "file_read",
    "file_edit",
    "search",
    "mcp",
    "web",
    "plan",
    "message",
})

# URLs (may carry credentials user:pass@host or secret query params)
_URL_RE = re.compile(
    r"(?i)\b(?:https?|ftp|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|amqp|ssh)://[^\s'\"<>`]+"
)

# Emails and Chinese mobile numbers
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

# Local home paths (normalized workdir is stripped BEFORE this runs).
# Preserves Markdown link delimiters like ')' and ']' and replaces only the home prefix with '~'.
_PATH_STOP = r"\s'\"`,;)}\])）》，。；："
_HOME_PATH_RE = re.compile(
    rf"(?:/(?:home|Users)/[^{_PATH_STOP}/]+(?P<posix_rest>/[^{_PATH_STOP}]*)?"
    rf"|[A-Za-z]:[\\/]Users[\\/][^{_PATH_STOP}\\/]+(?P<win_rest>[\\/][^{_PATH_STOP}]*)?)"
)

# Candidate long standalone tokens (40+ chars); filtered by _looks_like_unlabeled_secret()
# so Git commit SHAs (40/64-char hex) and normal code identifiers are never misclassified.
_LONG_SECRET_RE = re.compile(r"(?<![/\w.-])[A-Za-z0-9_-]{40,}(?![/\w.-])")
_PURE_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_PURE_CREDENTIAL_LINE_RE = re.compile(
    r"(?i)^(?:(?:proxy-)?authorization\s*[:=]\s*)?(?:bearer|basic)\s+\[已隐藏\]$"
)

_SECRET_QUERY_KEY_RE = re.compile(
    r"(?i)(?:^|&)(?:token|access_token|api_key|apikey|key|secret|password|sig|signature|auth|credential)="
)

_FIRST_SENTENCE_RE = re.compile(r"^(.+?)(?:[。！？\n]|(?<!\d)[.!?](?=\s|$))")
_ANSI_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
)


def _workdir_variants(workdir: str) -> list[str]:
    candidates = [os.path.abspath(workdir)]
    stripped = workdir.strip()
    if stripped.startswith("/"):
        candidates.append(stripped)
    variants: list[str] = []
    for item in candidates:
        base = item.rstrip("/\\")
        if not base or base in ("/", "\\"):
            continue
        for variant in (base, base.replace("\\", "/")):
            if variant not in variants:
                variants.append(variant)
    return variants


def normalize_path(path: str, workdir: str | None = None) -> str:
    """Convert absolute paths under workdir into concise relative paths."""
    raw = (path or "").strip()
    if not raw:
        return ""
    if workdir:
        for base in _workdir_variants(workdir):
            if raw == base:
                return "."
            for sep in ("/", "\\"):
                prefix = base + sep
                if raw.startswith(prefix):
                    return raw[len(prefix):]
    return raw


def _replace_workdir_in_text(text: str, workdir: str | None = None) -> str:
    if not workdir or not text:
        return text
    out = text
    for base in _workdir_variants(workdir):
        # Replace `<workdir>/...` and `<workdir>\...` first, then standalone `<workdir>`
        for sep in ("/", "\\"):
            out = out.replace(base + sep, "")
        out = re.sub(rf"(?<![/\\\w.-]){re.escape(base)}(?![/\\\w.-])", ".", out)
    return out


def _split_url_trailing_delims(raw: str) -> tuple[str, str]:
    """Peel trailing punctuation and unbalanced closing brackets/parens from a matched URL."""
    core = raw
    suffix = ""
    pairs = {")": "(", "]": "[", "}": "{"}
    while core:
        last = core[-1]
        if last in ",.;!?，。；！？）":
            core = core[:-1]
            suffix = last + suffix
            continue
        if last in pairs and core.count(last) > core.count(pairs[last]):
            core = core[:-1]
            suffix = last + suffix
            continue
        break
    return core, suffix


def _redact_url(match: re.Match[str]) -> str:
    core, suffix = _split_url_trailing_delims(match.group(0))
    if not core:
        return suffix
    try:
        parts = urlsplit(core)
    except ValueError:
        return "[已隐藏]" + suffix
    netloc = parts.netloc
    if "@" in netloc:
        _, host = netloc.rsplit("@", 1)
        netloc = f"[已隐藏]@{host}"
    query = parts.query
    if query:
        redacted_params = []
        for param in query.split("&"):
            if _SECRET_QUERY_KEY_RE.search(param):
                k = param.split("=", 1)[0]
                redacted_params.append(f"{k}=[已隐藏]")
            else:
                redacted_params.append(param)
        query = "&".join(redacted_params)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment)) + suffix


def _redact_home_path(match: re.Match[str]) -> str:
    rest = match.group("posix_rest") or match.group("win_rest") or ""
    return f"~{rest}"


def _looks_like_unlabeled_secret(token: str) -> bool:
    """Distinguish real high-entropy secrets from Git SHAs and normal long identifiers."""
    if len(token) < 40:
        return False
    # Never misclassify pure hex hashes (40-char Git SHA-1, 64-char SHA-256, etc.)
    if _PURE_HEX_RE.fullmatch(token):
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_lower = any("a" <= ch <= "z" for ch in token)
    has_upper = any("A" <= ch <= "Z" for ch in token)
    if not (has_digit and (has_lower or has_upper)):
        return False
    # Normal multi-word snake_case / kebab-case code identifiers are not secrets
    if token.count("_") >= 3 or token.count("-") >= 3:
        parts = [p for p in re.split(r"[_-]+", token) if p]
        if len(parts) >= 4 and not (has_upper and has_lower):
            return False
    if has_lower and has_upper and has_digit:
        return True
    return len(token) >= 48 and "_" not in token and "-" not in token and len(set(token)) >= 18


def redact_sensitive(text: str | None, workdir: str | None = None) -> str:
    """Redact credentials, tokens, PII and local home prefixes while keeping Markdown & Git SHAs intact."""
    if not text:
        return ""
    from backend.plugins.secrets import redact

    text = _replace_workdir_in_text(redact(str(text)), workdir)
    text = redact_secrets(_URL_RE.sub(_redact_url, text), "[已隐藏]")
    lines = []
    for line in text.splitlines():
        line = _EMAIL_RE.sub("[已隐藏]", line)
        line = _PHONE_RE.sub("[已隐藏]", line)
        line = _HOME_PATH_RE.sub(_redact_home_path, line)
        line = _LONG_SECRET_RE.sub(
            lambda m: "[已隐藏]" if _looks_like_unlabeled_secret(m.group(0)) else m.group(0),
            line,
        )
        if _PURE_CREDENTIAL_LINE_RE.fullmatch(line.strip()):
            line = "[已隐藏]"
        lines.append(line)
    return "\n".join(lines)


def sanitize_peer_field(text: str, workdir: str | None = None) -> str:
    """Strip terminal formatting and invisible characters before matching peer credentials."""
    text = _ANSI_ESCAPE.sub("", text)
    if not text.isprintable():
        text = "".join(ch for ch in text.replace("\n", " ").replace("\t", " ") if ch.isprintable())
    return redact_sensitive(redact_peer_text(text), workdir)


def unwrap_shell(command: str) -> str:
    """Strip common `bash -lc` / `sh -c` / `zsh -lc` wrappers around a shell command."""
    raw = (command or "").strip()
    if not raw:
        return ""
    try:
        parts = shlex.split(raw[:4096])
        if (
            len(parts) >= 3
            and Path(parts[0]).name in {"sh", "bash", "zsh", "dash"}
            and parts[1] in {"-c", "-lc", "-cl"}
        ):
            inner = parts[2].strip()
            if inner:
                return inner
    except ValueError:
        m = re.match(
            r"""^(?:/[\w/.-]*/)?(?:ba|z|da)?sh\s+-[cl]{1,2}\s+(['"])(.*)\1\s*$""",
            raw,
            re.DOTALL,
        )
        if m:
            return m.group(2).strip()
    return raw


def _compact_one_line(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def tail_output(
    stdout: str | None = None,
    stderr: str | None = None,
    exit_code: int | None = None,
    workdir: str | None = None,
    max_lines: int = 3,
    max_chars: int = 600,
) -> str | None:
    """Return redacted tail lines of command/tool output, preferring stderr on failure."""
    err_lines = [ln.rstrip() for ln in (stderr or "").splitlines() if ln.strip()]
    out_lines = [ln.rstrip() for ln in (stdout or "").splitlines() if ln.strip()]
    if exit_code is not None and exit_code != 0 and err_lines:
        picked = err_lines[-max_lines:]
        if len(picked) < max_lines and out_lines:
            need = max_lines - len(picked)
            picked = out_lines[-need:] + picked
    elif out_lines:
        picked = out_lines[-max_lines:]
    elif err_lines:
        picked = err_lines[-max_lines:]
    else:
        return None
    cleaned = [
        _compact_one_line(redact_sensitive(ln, workdir), limit=200)
        for ln in picked
    ]
    joined = "\n".join(ln for ln in cleaned if ln)
    if not joined:
        return None
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
    return joined


def _extract_file_paths(item: dict[str, Any], workdir: str | None = None) -> list[str]:
    paths: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            norm = redact_sensitive(normalize_path(value, workdir), workdir)
            if norm and norm not in paths:
                paths.append(norm)

    for key in ("path", "file_path", "filePath", "target_file", "filename", "file"):
        add(item.get(key))
    inp = item.get("input")
    if isinstance(inp, dict):
        for key in ("path", "file_path", "filePath", "target_file", "filename", "file"):
            add(inp.get(key))
        if isinstance(inp.get("paths"), list):
            for p in inp["paths"]:
                add(p)
    changes = item.get("changes")
    if isinstance(changes, list):
        for ch in changes:
            if isinstance(ch, dict):
                add(ch.get("path") or ch.get("file_path") or ch.get("file"))
            elif isinstance(ch, str):
                add(ch)
    files = item.get("files")
    if isinstance(files, list):
        for f in files:
            if isinstance(f, dict):
                add(f.get("path") or f.get("file"))
            elif isinstance(f, str):
                add(f)
    return paths


def _format_file_list(paths: list[str], max_show: int = 3) -> str:
    if not paths:
        return ""
    shown = paths[:max_show]
    text = ", ".join(shown)
    if len(paths) > max_show:
        text += f" 等 {len(paths)} 个文件"
    return text


def _line_diff_stats(item: dict[str, Any]) -> tuple[int, int]:
    added = 0
    removed = 0
    for key in ("added", "additions", "lines_added"):
        if isinstance(item.get(key), int):
            added += item[key]
    for key in ("removed", "deletions", "lines_removed"):
        if isinstance(item.get(key), int):
            removed += item[key]
    changes = item.get("changes")
    if isinstance(changes, list) and not (added or removed):
        for ch in changes:
            if isinstance(ch, dict):
                diff = ch.get("diff") or ch.get("patch") or ""
                if isinstance(diff, str) and diff:
                    for line in diff.splitlines():
                        if line.startswith("+") and not line.startswith("+++"):
                            added += 1
                        elif line.startswith("-") and not line.startswith("---"):
                            removed += 1
    return added, removed


def _extract_first_sentence(text: str, limit: int = 140) -> str:
    clean = " ".join((text or "").split())
    if not clean:
        return ""
    m = _FIRST_SENTENCE_RE.match(clean)
    sentence = m.group(1).strip() if m else clean
    return _compact_one_line(sentence, limit=limit)


def _format_duration_brief(duration_ms: int | None) -> str:
    if duration_ms is None or duration_ms < 0:
        return ""
    if duration_ms < 1000:
        return f"{duration_ms}ms"
    sec = duration_ms / 1000
    if sec < 60:
        return f"{sec:.1f}s"
    mins = int(sec // 60)
    rem = int(round(sec % 60))
    return f"{mins}m{rem}s"


THINKING_LABELS = ("深度思考", "Deep thinking")
COMMAND_PREFIXES = ("正在执行命令：", "正在执行命令:", "Running command:")
_PROGRESS_PLACEHOLDERS = {"执行中", "检索中", "联网中", "调用中", "推理摘要"}


def summarize_step(
    kind: str,
    item: dict[str, Any],
    workdir: str | None = None,
    *,
    status: str | None = None,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    """Produce a normalized, redacted step dictionary for storage and UI rendering."""
    norm_kind = kind if kind in VALID_KINDS else "message"
    item_id = item.get("id") or item.get("item_id") or item.get("tool_use_id") or item.get("step_id")
    item_id_str = str(item_id) if item_id is not None and str(item_id).strip() else None

    raw_status = status or item.get("status") or "running"
    if raw_status in ("completed", "done", "ok", "success"):
        norm_status = "done"
    elif raw_status in ("failed", "error"):
        norm_status = "failed"
    else:
        norm_status = "running"

    dur = duration_ms
    if dur is None:
        raw_dur = item.get("durationMs", item.get("duration_ms"))
        if isinstance(raw_dur, int) and raw_dur >= 0:
            dur = raw_dur

    inp = item.get("input") if isinstance(item.get("input"), dict) else {}
    title = ""
    summary = ""
    output_preview: str | None = None
    files: list[str] = []

    if norm_kind == "command":
        raw_cmd = (
            item.get("command")
            or inp.get("command")
            or inp.get("cmd")
            or item.get("cmd")
            or ""
        )
        if isinstance(raw_cmd, list):
            raw_cmd = " ".join(str(x) for x in raw_cmd)
        unwrapped = unwrap_shell(str(raw_cmd))
        redacted_cmd = _compact_one_line(redact_sensitive(unwrapped, workdir), limit=120)
        title = redacted_cmd or "执行命令"

        exit_code = item.get("exitCode", item.get("exit_code"))
        if not isinstance(exit_code, int):
            exit_code = None
        if exit_code is not None and exit_code != 0:
            norm_status = "failed"

        parts: list[str] = []
        if norm_status == "running":
            parts.append("执行中")
        else:
            if exit_code is not None:
                parts.append(f"退出码 {exit_code}")
            elif norm_status == "failed":
                parts.append("执行失败")
            else:
                parts.append("完成")
            if dur is not None:
                parts.append(_format_duration_brief(dur))
        summary = " · ".join(p for p in parts if p)

        stdout = (
            item.get("stdout")
            or item.get("aggregatedOutput")
            or item.get("aggregated_output")
            or item.get("output")
        )
        stderr = item.get("stderr")
        if norm_status != "running":
            output_preview = tail_output(
                stdout if isinstance(stdout, str) else None,
                stderr if isinstance(stderr, str) else None,
                exit_code,
                workdir=workdir,
            )

    elif norm_kind in ("file_edit", "file_read"):
        files = _extract_file_paths(item, workdir)
        file_str = _format_file_list(files)
        verb = "读取" if norm_kind == "file_read" else "编辑"
        if norm_kind == "file_edit":
            changes = item.get("changes")
            if isinstance(changes, list) and len(changes) == 1 and isinstance(changes[0], dict):
                kind_hint = str(changes[0].get("kind") or changes[0].get("action") or "").lower()
                if kind_hint in ("add", "create", "new"):
                    verb = "新建"
                elif kind_hint in ("delete", "remove"):
                    verb = "删除"
        title = f"{verb} {file_str}" if file_str else f"{verb}文件"
        added, removed = _line_diff_stats(item) if norm_kind == "file_edit" else (0, 0)
        parts = []
        if added or removed:
            parts.append(f"+{added}/-{removed}")
        elif files and len(files) > 1:
            parts.append(f"{len(files)} 个文件")
        if norm_status == "failed":
            parts.append("失败")
        elif norm_status == "done" and dur is not None:
            parts.append(_format_duration_brief(dur))
        summary = " · ".join(p for p in parts if p)
        raw_out = item.get("output") or item.get("error")
        if norm_status != "running" and isinstance(raw_out, str) and raw_out.strip():
            output_preview = tail_output(
                raw_out if norm_status == "done" else None,
                raw_out if norm_status == "failed" else None,
                1 if norm_status == "failed" else 0,
                workdir=workdir,
            )

    elif norm_kind == "search":
        query = (
            item.get("query")
            or item.get("pattern")
            or inp.get("pattern")
            or inp.get("query")
            or inp.get("glob")
            or ""
        )
        scope = item.get("path") or inp.get("path") or ""
        q_clean = _compact_one_line(redact_sensitive(str(query), workdir), limit=80)
        s_clean = _compact_one_line(redact_sensitive(normalize_path(str(scope), workdir), workdir), limit=48)
        if q_clean and s_clean:
            title = f'检索 "{q_clean}" · {s_clean}'
        elif q_clean:
            title = f'检索 "{q_clean}"'
        elif s_clean:
            title = f"检索 {s_clean}"
        else:
            title = "代码检索"
        summary = _format_duration_brief(dur) if norm_status == "done" else ("失败" if norm_status == "failed" else "检索中")
        raw_out = item.get("output")
        if norm_status != "running" and isinstance(raw_out, str) and raw_out.strip():
            output_preview = tail_output(raw_out, None, 0 if norm_status == "done" else 1, workdir=workdir)

    elif norm_kind == "web":
        query = item.get("query") or inp.get("query") or ""
        url = item.get("url") or inp.get("url") or ""
        if query:
            title = f'联网检索 "{_compact_one_line(redact_sensitive(str(query), workdir), limit=90)}"'
        elif url:
            safe_url = redact_sensitive(str(url), workdir)
            try:
                host = urlsplit(safe_url).netloc or safe_url
            except ValueError:
                host = safe_url
            title = f"访问 {_compact_one_line(host, limit=90)}"
        else:
            title = "联网检索"
        summary = _format_duration_brief(dur) if norm_status == "done" else ("失败" if norm_status == "failed" else "联网中")
        raw_out = item.get("output")
        if norm_status != "running" and isinstance(raw_out, str) and raw_out.strip():
            output_preview = tail_output(raw_out, None, 0 if norm_status == "done" else 1, workdir=workdir)

    elif norm_kind == "mcp":
        def clean_field(value: Any) -> str:
            return sanitize_peer_field(str(value), workdir)

        server = clean_field(item.get("server") or item.get("namespace") or "")
        tool_name = clean_field(item.get("tool") or item.get("name") or inp.get("tool") or "") or "MCP 工具"
        label = redact_peer_text(f"{server}.{tool_name}") if server and server not in tool_name else tool_name
        args = item.get("arguments", item.get("args"))
        safe_args = redact_secret_fields(
            args if isinstance(args, dict) else inp, redact_text=clean_field, mask_labeled=True,
        )
        arg_bits = []
        for key, value in list(safe_args.items())[:3]:
            if not isinstance(value, str):
                value = clean_field(value)
            arg_bits.append(f"{key}={_compact_one_line(value, limit=36)}")
        title = f"MCP · {label}" + (f" ({', '.join(arg_bits)})" if arg_bits else "")
        title = _compact_one_line(title, limit=120)
        summary = _format_duration_brief(dur) if norm_status == "done" else ("失败" if norm_status == "failed" else "调用中")
        raw_out = item.get("output") or item.get("result") or item.get("error")
        if norm_status != "running" and isinstance(raw_out, str) and raw_out.strip():
            output_preview = tail_output(
                raw_out if norm_status == "done" else None,
                raw_out if norm_status == "failed" else None,
                1 if norm_status == "failed" else 0,
                workdir=workdir,
            )

    elif norm_kind == "thinking":
        raw_summary = item.get("summary") or item.get("reasoning_summary") or item.get("thinking") or ""
        if isinstance(raw_summary, list):
            parts_txt = []
            for entry in raw_summary:
                if isinstance(entry, str):
                    parts_txt.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("text"), str):
                    parts_txt.append(entry["text"])
            raw_summary = " ".join(parts_txt)
        first = _extract_first_sentence(redact_sensitive(str(raw_summary), workdir), limit=130)
        if first:
            title = first
            summary = _format_duration_brief(dur) if dur is not None else "推理摘要"
        else:
            title = THINKING_LABELS[0]
            summary = ""  # Empty summary marks coalescable no-summary thinking

    elif norm_kind == "plan":
        items_list = item.get("items") or inp.get("todos") or item.get("todos")
        if isinstance(items_list, list) and items_list:
            done_cnt = sum(
                1 for x in items_list
                if isinstance(x, dict) and (x.get("completed") or x.get("status") == "completed")
            )
            title = f"更新计划 · {done_cnt}/{len(items_list)} 项"
        else:
            title = _compact_one_line(redact_sensitive(str(item.get("text") or "梳理计划"), workdir), limit=100)
        summary = _format_duration_brief(dur) if dur is not None else ""

    else:
        raw_msg = item.get("title") or item.get("text") or item.get("detail") or "处理中"
        title = _compact_one_line(redact_sensitive(str(raw_msg), workdir), limit=140)
        summary = _compact_one_line(redact_sensitive(str(item.get("summary") or ""), workdir), limit=80)

    detail = title
    if summary and summary not in title and summary not in _PROGRESS_PLACEHOLDERS:
        detail = f"{title} · {summary}"
    detail = _compact_one_line(detail, limit=240)

    return {
        "item_id": item_id_str,
        "kind": norm_kind,
        "status": norm_status,
        "title": title,
        "summary": summary,
        "output_preview": output_preview,
        "duration_ms": dur,
        "detail": detail,
        "files": files,
    }


def completed_tool_step(step: dict) -> bool:
    return step.get("kind") in {"command", "file_read", "file_edit", "mcp", "search", "web"} and (
        step.get("status") in {"done", "failed"}
    )


def is_decision_card_tool(name: Any, *, server: Any = None, arguments: Any = None) -> bool:
    """Recognize direct and routed host MCP calls, not display labels."""
    from backend.runtime.app_mcp import APP_MCP_NAME

    if not isinstance(name, str) or server not in (None, "", APP_MCP_NAME):
        return False
    prefixes = (f"mcp__{APP_MCP_NAME}__", f"mcp_{APP_MCP_NAME}_", f"{APP_MCP_NAME}__", f"{APP_MCP_NAME}-")
    prefix = next((prefix for prefix in prefixes if name.startswith(prefix)), "")
    if not prefix and server != APP_MCP_NAME:
        return False
    name = name.removeprefix(prefix)
    if name == "invoke_app_tool" and isinstance(arguments, dict):
        name = arguments.get("name")
    return name == "present_options"


def counts_for_main_chat_budget(step: dict, meta: dict) -> bool:
    return not meta.get("decision_card_tool") and completed_tool_step(step)

def format_progress_line(step: dict[str, Any]) -> str:
    """Format a compact single-line progress indicator for task cards and dock."""
    kind = step.get("kind") or "message"
    title = step.get("title") or step.get("detail") or "执行分析中…"
    prefix = {
        "command": "▶ ",
        "file_edit": "✎ ",
        "file_read": "📖 ",
        "search": "⌕ ",
        "web": "🌐 ",
        "mcp": "⚙ ",
        "thinking": "💭 ",
        "plan": "☑ ",
        "message": "",
    }.get(kind, "")
    return _compact_one_line(f"{prefix}{title}", limit=200)
