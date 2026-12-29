"""Session context compaction (/compact + auto-compact) and seamless model handoff."""

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from threading import Lock
from time import monotonic

import httpx

from backend.agent import deepseek
from backend.core import i18n, media, storage, telemetry
from backend.core.context_budget import MAX_SUMMARY_CHARS, complete_lines
from backend.runtime.provider_registry import registry as runtime_registry
from backend.safety.secret_detector import redact_secrets

logger = logging.getLogger(__name__)

AUTO_COMPACT_TURNS = int(os.getenv("AUTO_COMPACT_TURNS") or 16)
AUTO_COMPACT_CHARS = int(os.getenv("AUTO_COMPACT_CHARS") or 10000)
KEEP_RECENT_TURNS = max(1, int(os.getenv("COMPACT_KEEP_RECENT") or 4))

COMPACT_COMMAND = re.compile(r"^/(?:compact|压缩)(?:\s+(.*))?$", re.IGNORECASE)

PROVIDER_LABELS = {
    "auto": "智能自动",
    "agy": "AGY",
    "codex": "Codex",
    "claude": "Claude Code",
    "copilot": "GitHub Copilot",
    "dsh": "DSH",
    "deepseek": "DeepSeek",
    "ollama": "Ollama",
    "local": "本地规则",
}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def format_endpoint(provider: str, model: str = "") -> str:
    label = PROVIDER_LABELS.get(provider, provider)
    m = (model or "").strip()
    if not m or m in ("default", "本地规则"):
        return label
    return f"{label} · {m}"


def _clean_line(text: str, limit: int = 120) -> str:
    cleaned = " ".join(redact_secrets(text or "").split())
    if not cleaned or cleaned == "[已脱敏]":
        return ""
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


def _latest_compaction(db) -> dict | None:
    row = db.execute(
        "SELECT * FROM session_compactions WHERE status='active' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def session_epoch(db) -> int:
    row = db.execute("SELECT value FROM settings WHERE key='main_context_epoch'").fetchone()
    return int(row[0]) if row else 0


def _staged(db, epoch) -> dict | None:
    row = db.execute(
        "SELECT * FROM session_compactions WHERE status='staged' AND session_epoch=?",
        (epoch,),
    ).fetchone()
    return dict(row) if row else None


def _advance_epoch(db, epoch):
    storage.write_settings(db, {
        "main_context_epoch": epoch + 1,
        "main_context_trace_floor": db.execute("SELECT coalesce(max(id),0) FROM runtime_traces").fetchone()[0],
        **{
            f"{provider}_main_thread_{field}": ""
            for provider in storage.NATIVE_PROVIDERS for field in storage.NATIVE_SESSION_FIELDS
        },
    })
    db.execute("UPDATE settings SET value='' WHERE key GLOB 'provider_thread:*'")
    db.execute("UPDATE session_compactions SET status='superseded' WHERE status='staged'")


def _latest_handoff(db, unconsumed_only: bool = False) -> dict | None:
    row = db.execute(
        """SELECT id, from_provider, from_model, to_provider, to_model,
                   at_message_id, compaction_id, consumed, created_at
            FROM model_handoffs ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    if unconsumed_only and row and row["consumed"]:
        return None
    return dict(row) if row else None


def _estimate_tokens(chars: int) -> int:
    # Mixed Chinese/English heuristic (~1.6 chars per token)
    return max(0, round(chars / 1.6))


def context_window(provider: str, model: str) -> int:
    configured = os.getenv(f"{provider.upper()}_CONTEXT_WINDOW", "")
    if configured.isdecimal() and int(configured) >= 4096:
        return int(configured)
    descriptor = runtime_registry.model(provider, model)
    if descriptor and descriptor.context_window:
        return descriptor.context_window
    if provider == "codex":
        from backend.runtime.codex_catalog import context_window as catalog_window

        if window := catalog_window(model):
            return window
    return {
        "ollama": 8192, "agy": 128_000, "codex": 128_000,
        "claude": 200_000, "copilot": 128_000, "dsh": 128_000, "deepseek": 128_000,
    }.get(provider, 128_000 if runtime_registry.get(provider) else 8192)


def context_v2_enabled() -> bool:
    return os.getenv("NEKO_CONTEXT_V2") != "0"


def _legacy_native_limit(window: int) -> int:
    return min(window * 45 // 100, int(os.getenv("NATIVE_THREAD_MAX_TOKENS") or 64_000))


def is_native(provider):
    if provider == "agy":
        from backend.runtime.adapters import agy_resident

        return agy_resident.selected()
    return provider in storage.NATIVE_PROVIDERS or runtime_registry.is_profile(provider)


def effective_rotate_tokens(provider: str, model: str, settings: dict) -> int:
    window = context_window(provider, model)
    limits = [window * 70 // 100]
    # A valid environment override takes precedence over the saved cap.
    for value in (os.getenv("NEKO_CONTEXT_ROTATE_MAX_TOKENS"), settings.get("context_rotate_max_tokens")):
        raw = str(value).strip()
        if raw.isdecimal() and (maximum := int(raw)) > 0:
            limits.append(maximum)
            break
    if is_native(provider):
        cli = "codex" if runtime_registry.is_profile(provider) else provider
        cli_limit = os.getenv(f"{cli.upper()}_CODE_AUTO_COMPACT_WINDOW", "")
        if cli_limit.isdecimal() and int(cli_limit) > 0:
            limits.append(int(cli_limit) * 90 // 100)
    return max(1, min(limits))


def latest_context_tokens(db, provider: str, model: str = "", *, settings=None, before_id=None, legacy=False) -> int:
    settings = settings if settings is not None else storage.get_settings(db)
    filters = []
    args = [int(settings["main_context_trace_floor"] or 0), provider,
            int(settings["main_context_epoch"] or 0), before_id, before_id]
    if is_native(provider):
        if not settings.get(storage.native_thread_key(provider, "id")):
            return 0
        last_mid = settings.get(storage.native_thread_key(provider, "last_mid"), "")
        if last_mid.isdecimal() and int(last_mid) > 0:
            filters.append("AND (turn_id IS NULL OR turn_id = ?)")
            args.append(int(last_mid))
    if model:
        filters.append("AND model = ?")
        args.append(model)
    column = "input_tokens" if legacy else "coalesce(context_tokens, input_tokens)"
    row = db.execute(
        f"""SELECT {column} FROM runtime_traces
            WHERE id > ? AND provider = ? AND subtask_id IS NULL AND outcome = 'ok'
              AND (session_epoch IS NULL OR session_epoch = ?)
              AND (? IS NULL OR turn_id IS NULL OR turn_id < ?) AND {column} IS NOT NULL
              {' '.join(filters)}
            ORDER BY id DESC LIMIT 1""",
        args,
    ).fetchone()
    return row[0] if row else 0


def prompt_budget(provider: str, model: str) -> tuple[int, int, int]:
    window = context_window(provider, model)
    return min(40, max(8 if context_v2_enabled() else 4, window // 1800)), min(3600, max(600, window // 8)), min(12000, window // 3)


def _context_route(provider, model, settings):
    if provider in ("", "auto"):
        from backend.api.settings import resolved_model, selection
        from backend.runtime.adapters import resolve_auto_provider

        selected, override = selection()
        provider = (resolve_auto_provider() or "local") if selected == "auto" else selected
        model = resolved_model(provider, "" if selected == "auto" else override, settings)
    return provider, model


def _threshold(
    db, provider, model, chars, rows, summary_chars=0, input_chars=0, *, before_id=None, measured=None,
):
    from backend.agent import harness
    from backend.agent.tool_schemas import TOOLS

    settings = storage.get_settings(db)
    provider, model = _context_route(provider, model, settings)
    window = context_window(provider, model)
    native = is_native(provider)
    legacy = not context_v2_enabled()
    if measured is None:
        measured = latest_context_tokens(db, provider, model, settings=settings, before_id=before_id, legacy=legacy)
    base = tool_chars = estimated = 0
    if not native or not measured or legacy:
        tool_chars = len(json.dumps(TOOLS, ensure_ascii=False)) if provider != "local" else 0
        if provider == "ollama":
            from backend.agent.tool_schemas import LOCAL_TOOLS

            tool_chars = len(json.dumps([
                schema for schema in TOOLS if schema["function"]["name"] in LOCAL_TOOLS
            ], ensure_ascii=False))
        base = 750 if provider in ("ollama", "local") else len(harness.build_static_prefix(db)) + 2200
        if provider == "ollama" or settings.get("include_profile_in_cloud") == "true":
            base += min(len(storage.read_profile()), prompt_budget(provider, model)[2])
        estimated = _estimate_tokens(chars + summary_chars + tool_chars + base + input_chars)
    if measured and not legacy:
        measured += _estimate_tokens(input_chars)
    tokens = (measured or estimated) if native and not legacy else max(estimated, measured)
    target = effective_rotate_tokens(provider, model, settings)
    turns = 0 if native else prompt_budget(provider, model)[0]
    char_cap = max(0, int(target * 1.6) - base - tool_chars)
    needs = rows > 0 and (tokens >= target or bool(turns and rows >= turns))
    if legacy:
        target = _legacy_native_limit(window) if native else int(window * 0.72)
        turns = int(os.getenv("AUTO_COMPACT_TURNS") or max(KEEP_RECENT_TURNS + 1, AUTO_COMPACT_TURNS * window // 8192))
        char_cap = int(os.getenv("AUTO_COMPACT_CHARS") or max(AUTO_COMPACT_CHARS, int(window * 0.72 * 1.6) - base - tool_chars))
        needs = (native and rows >= 1 and measured >= target) or (
            rows > KEEP_RECENT_TURNS and (rows >= turns or chars >= char_cap or tokens >= int(window * 0.72))
        )
    return {
        "context_tokens": tokens,
        "recent_turns": rows,
        "rotate_limit_tokens": target,
        "soft_limit_tokens": (target * 75 + 99) // 100,
        "context_window": window,
        "usage_pct": min(100, round(tokens * 100 / target)),
        "token_source": "measured" if measured > 0 and measured == tokens else "estimated",
        "session_mode": "native_thread" if native else "stateless_window",
        "estimated_tokens": tokens,
        "auto_compact_turns": turns,
        "auto_compact_chars": char_cap,
        "needs_compact": needs,
    }


def _turn_counts(db, upto=0, before_id=None):
    return db.execute(
        f"""SELECT count(*) AS total,
                   count(*) FILTER (WHERE id > ?) AS recent,
                   coalesce(sum(length(content) + length(reply) + length(coalesce(tool_calls,'')))
                            FILTER (WHERE id > ?), 0) AS chars
            FROM messages WHERE {storage.CONTEXT_TURN_FILTER}
              AND (? IS NULL OR (id < ? AND merged_into_id IS NOT ?))""",
        (upto, upto, before_id, before_id, before_id),
    ).fetchone()


def _recent_counts(db, upto, before_id=None):
    return db.execute(
        f"""SELECT count(*) AS recent,
                   coalesce(sum(length(content) + length(reply) + length(coalesce(tool_calls,''))), 0) AS chars
            FROM messages WHERE id > ? AND id < ? AND (? IS NULL OR merged_into_id IS NOT ?)
              AND {storage.CONTEXT_TURN_FILTER}""",
        (upto, before_id if before_id is not None else 2**63 - 1, before_id, before_id),
    ).fetchone()


def turn_waterline(db, provider, model, *, before_id=None, input_chars=0) -> dict:
    comp = _latest_compaction(db)
    if is_native(provider) and context_v2_enabled():
        measured = latest_context_tokens(db, provider, model, before_id=before_id)
        if measured:
            return _threshold(db, provider, model, 0, 1, input_chars=input_chars, before_id=before_id, measured=measured)
    counts = _recent_counts(db, comp["upto_message_id"] if comp else 0, before_id)
    return _threshold(
        db, provider, model, counts["chars"], counts["recent"], len(comp["summary"]) if comp else 0,
        input_chars, before_id=before_id,
    )


def context_state(db=None) -> dict:
    """Return current session context health, latest compaction summary, and active handoff."""

    def _compute(conn):
        comp = _latest_compaction(conn)
        upto = comp["upto_message_id"] if comp else 0
        counts = _turn_counts(conn, upto)
        staged = _staged(conn, session_epoch(conn)) if async_precompute_enabled() else None
        current_epoch = session_epoch(conn)
        with _precompute_lock:
            pending = (storage.ROOT, current_epoch) in _precomputing
        return {
            "active_turns": counts["total"],
            "uncompacted_turns": counts["recent"],
            "uncompacted_chars": counts["chars"],
            "keep_recent_turns": KEEP_RECENT_TURNS,
            **_threshold(conn, "", "", counts["chars"], counts["recent"], len(comp["summary"]) if comp else 0),
            "rotation_state": "precomputing" if pending else "ready_to_rotate" if staged else "idle",
            "pending_summary": (
                {key: staged[key] for key in ("upto_message_id", "quality", "created_at")} | {"ready": True}
                if staged else None
            ),
            "compaction": comp,
            "handoff": _latest_handoff(conn),
        }

    if db is not None:
        return _compute(db)
    with storage.database() as conn:
        return _compute(conn)


def _parse_existing_sections(summary: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {
        "goals": [],
        "facts": [],
        "decisions": [],
        "todos": [],
    }
    if not summary:
        return sections
    english = dict(zip(deepseek.SUMMARY_HEADINGS["en"], sections, strict=True))
    current = None
    for line in redact_secrets(summary).splitlines():
        stripped = line.strip()
        if stripped.startswith("###"):
            if stripped[3:].strip() in english:
                current = english[stripped[3:].strip()]
            elif "目标" in stripped or "话题" in stripped:
                current = "goals"
            elif "事实" in stripped or "信息" in stripped:
                current = "facts"
            elif "决策" in stripped or "偏好" in stripped:
                current = "decisions"
            elif "未完" in stripped or "待" in stripped:
                current = "todos"
            else:
                current = None
        elif current and stripped.startswith(("- ", "· ", "* ")):
            item = stripped[2:].strip()
            if item and item not in ("暂无", "[已脱敏]"):
                sections[current].append(item)
    return sections


def _dedup_tail(items: list[str], limit: int) -> list[str]:
    seen = set()
    ordered = []
    for item in reversed(items):
        key = item.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(item)
        if len(ordered) >= limit:
            break
    ordered.reverse()
    return ordered


def _deterministic_summary(
    db,
    previous_summary: str,
    rows: list,
    instructions_text: str = "",
) -> str:
    """Fast, zero-network structured distiller preserving goals, facts, decisions, and open items."""
    language = i18n.output_language(db)
    en = language == "en"
    headings = deepseek.SUMMARY_HEADINGS[language]
    names = storage.labels(db)
    buckets = _parse_existing_sections(previous_summary)

    done = {row[0] for row in db.execute("SELECT title FROM space_topics WHERE status='done'")}
    buckets["goals"] = [item for item in buckets["goals"] if re.split(r"（| \(", item, maxsplit=1)[0] not in done]
    buckets["facts"] = [item for item in buckets["facts"] if not re.search(r"(?:^|\] )选择[：:]", item)]
    from backend.knowledge.topics import private_turn

    for row in rows:
        if private_turn(row):
            continue
        content = _clean_line(_strip_choice_noise(row["content"]), 160)
        reply = _clean_line(row["reply"], 130)
        if isinstance(row, dict) and row.get("image_hint"):
            buckets["facts"].extend(row["image_hint"].splitlines())
        topic_raw = row["topic"]
        topic = None
        if isinstance(topic_raw, str) and topic_raw:
            try:
                topic = json.loads(topic_raw)
            except json.JSONDecodeError:
                topic = None

        if topic and isinstance(topic, dict):
            title = _clean_line(topic.get("title") or "", 60)
            progress = _clean_line(topic.get("progress") or "", 70)
            conclusion = _clean_line(topic.get("conclusion") or "", 90)
            if title and title not in done and topic.get("status") != "done":
                entry = (f"{title} ({progress})" if en else f"{title}（{progress}）") if progress else title
                buckets["goals"].append(entry)
            if conclusion:
                buckets["decisions"].append(
                    (f"{title}: {conclusion}" if en else f"{title}：{conclusion}") if title else conclusion
                )

        if content:
            domain_label = names.get(row["domain"], row["domain"]) or ("Chat" if en else "仅聊天")
            if (
                row["archived"]
                or re.search(r"\d|花了|预算|计划|架构|调研|股票|项目|方案", content)
                or len(buckets["facts"]) < 4
            ):
                buckets["facts"].append(f"[{domain_label}] {content}")

            if re.search(r"决定|改用|设为|以后|默认|优先|确认|同意|选定|采用", content):
                buckets["decisions"].append(content)

        if reply and re.search(r"结论|建议|已更新|已完成|已派发|已记录", reply):
            buckets["decisions"].append(reply[:100])

    # L0 already carries behavior.md and global routing. Drop legacy copies on re-compaction.
    buckets["decisions"] = [x for x in buckets["decisions"] if not x.startswith("路由规则：")]

    # Open todos and active subtasks are injected live via Active Ledger (never frozen here).
    goals = _dedup_tail(buckets["goals"], 4) or ["Ongoing chat and memory organization" if en else "持续中的主会话协助与个人记忆整理"]
    facts = _dedup_tail(buckets["facts"], 6) or ["No new facts" if en else "暂无额外新增事实"]
    decisions = _dedup_tail(buckets["decisions"], 5) or ["No new decisions" if en else "暂无显式新增决策"]

    md = "\n".join(
        [
            f"### {headings[0]}",
            *(f"- {x}" for x in goals),
            "",
            f"### {headings[1]}",
            *(f"- {x}" for x in facts),
            "",
            f"### {headings[2]}",
            *(f"- {x}" for x in decisions),
        ]
    )
    return complete_lines(md, MAX_SUMMARY_CHARS)


def _strip_choice_noise(text):
    return "\n".join(line for line in (text or "").splitlines() if not re.match(r"\s*选择[：:]", line))


def _format_turns_for_llm(rows: list) -> str:
    lines = []
    for row in rows:
        content = _clean_line(_strip_choice_noise(row["content"]), 320)
        reply = _clean_line(row["reply"], 360)
        if content == "" and re.match(r"\s*选择[：:]", row["content"] or ""):
            reply = ""
        image_hint = row.get("image_hint", "") if isinstance(row, dict) else ""
        if not content and not reply and not image_hint:
            continue
        if content:
            lines.append(f"[#{row['id']} {row['domain'] or 'chat'}] User: {content}")
        else:
            lines.append(f"[#{row['id']}]")
        if reply:
            lines.append(f"Assistant: {reply}")
        if image_hint:
            lines.append(image_hint)
    return "\n".join(lines)


def _write_summary_mirror(comp: dict) -> None:
    try:
        storage.MEM.mkdir(parents=True, exist_ok=True)
        body = (
            f"# 会话上下文摘要\n\n"
            f"- 覆盖至消息：#{comp['upto_message_id']}\n"
            f"- 压缩轮数：{comp['source_count']} 轮\n"
            f"- 触发方式：{comp['mode']}\n"
            f"- 更新时间：{comp['created_at']}\n\n"
            f"{comp['summary'].strip()}\n"
        )
        storage.write(storage.MEM / "session_summary.md", body)
    except OSError as exc:
        logger.warning("写入 session_summary.md 失败 (%s)", exc)


def _refresh_summary_mirror():
    # A newer commit may have won the race. Serialize publication with writers.
    try:
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if latest := _latest_compaction(db):
                _write_summary_mirror(latest)
    except sqlite3.Error:
        logger.exception("刷新会话摘要镜像失败")


def _source_rows(db, upto, before_id, *, through_id=None):
    # Only a real current turn excludes its merged inputs, not a historical cutoff.
    end = through_id + 1 if through_id is not None else before_id
    return db.execute(
        f"""SELECT id, domain, content, reply, archived, topic, tool_calls
            FROM messages
            WHERE id > ? AND id < ? AND (? IS NULL OR merged_into_id IS NOT ?)
              AND {storage.CONTEXT_TURN_FILTER}
              AND NOT EXISTS (
                SELECT 1 FROM messages pending
                WHERE pending.steer_status IN ('queued','running')
                  AND pending.id <= max(messages.id, coalesce(messages.merged_into_id, messages.id))
              )
            ORDER BY id""",
        (upto, end if end is not None else 2**63 - 1, before_id, before_id),
    ).fetchall()


def _summary_input(db, rows):
    images = media.by_message(db, [row["id"] for row in rows])
    return [dict(row, image_hint=media.context_lines(images.get(row["id"], ()))) for row in rows]


def _metadata(prev, rows):
    return {
        "upto_message_id": rows[-1]["id"],
        "source_count": (prev["source_count"] if prev else 0) + len(rows),
        "char_count_before": sum(len(row["content"] or "") + len(row["reply"] or "") for row in rows),
    }


def _insert_summary(db, epoch, metadata, summary, *, mode, quality, reason, status="active"):
    comp = {
        **metadata, "summary": summary, "mode": mode, "created_at": _now(),
        "status": status, "quality": quality, "trigger_reason": reason, "session_epoch": epoch,
    }
    cursor = db.execute(
        """INSERT INTO session_compactions(
               upto_message_id,source_count,char_count_before,summary,mode,created_at,
               status,quality,trigger_reason,session_epoch)
           VALUES(:upto_message_id,:source_count,:char_count_before,:summary,:mode,:created_at,
                  :status,:quality,:trigger_reason,:session_epoch)""",
        comp,
    )
    return dict(comp, id=cursor.lastrowid)


def _llm_summary(previous, rows, *, staged=False):
    from backend.knowledge.topics import private_turn

    turns_text = _format_turns_for_llm([row for row in rows if not private_turn(row)])
    if not turns_text:
        return ""
    try:
        # Preserve the three-argument summarizer contract without sending L0 rules.
        args = (redact_secrets(previous), turns_text, "")
        candidate = deepseek.summarize_context(*args, timeout=20) if staged else deepseek.summarize_context(*args)
        return complete_lines(redact_secrets(candidate or ""))
    except (OSError, TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("LLM 上下文压缩未生成摘要 (%s)", type(exc).__name__)
        return ""


def compact_session(
    mode: str = "manual",
    *,
    force: bool = False,
    use_llm: bool = True,
    before_id: int | None = None,
) -> dict:
    """Compact older uncompacted turns into a persistent structured context summary."""
    with storage.database() as db:
        db.execute("BEGIN")
        epoch = session_epoch(db)
        prev = _latest_compaction(db)
        rows = _source_rows(db, prev["upto_message_id"] if prev else 0, before_id)
        if len(rows) > KEEP_RECENT_TURNS:
            rows = rows[:-KEEP_RECENT_TURNS]
        elif force:
            if not rows and prev:
                rows = _source_rows(db, 0, before_id)
                if len(rows) > KEEP_RECENT_TURNS:
                    rows = rows[:-KEEP_RECENT_TURNS]
                prev = None
            elif len(rows) >= 2:
                rows = rows[:-1]
        else:
            rows = []
        if not rows:
            return {
                "compacted": False,
                "message": "当前上下文已经足够精简，无需重复压缩",
                "state": context_state(db),
            }
        rows = _summary_input(db, rows)
    previous = prev["summary"] if prev else ""
    summary = _llm_summary(previous, rows) if use_llm else ""
    quality = "llm" if summary else "rule"
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if session_epoch(db) != epoch:
            return {
                "compacted": False,
                "message": "其他请求已更新上下文摘要",
                "state": context_state(db),
            }
        summary = summary or _deterministic_summary(db, previous, rows)
        comp = _insert_summary(db, epoch + 1, _metadata(prev, rows), summary, mode=mode, quality=quality, reason=mode)
        _advance_epoch(db, epoch)
    _refresh_summary_mirror()
    # Codex rotates the thread in the same process: _advance_epoch clears
    # persisted native IDs. ACP still requires a full retirement.
    from backend.runtime.adapters import agy_resident, claude_resident, dsh_acp
    from backend.runtime.adapters import copilot as copilot_acp

    dsh_acp.retire_main_session()
    copilot_acp.retire_main_session()
    claude_resident.retire_main_session()
    agy_resident.retire_main_session()
    return {
        "compacted": True,
        "message": f"已压缩 {len(rows)} 轮对话（累计覆盖 {comp['source_count']} 轮）",
        "compaction": comp,
        "state": context_state(),
    }


def async_precompute_enabled():
    return context_v2_enabled() and os.getenv("NEKO_ASYNC_PRECOMPUTE") != "0"


def _idle_ready(settings, provider, staged):
    if not staged or staged["quality"] != "llm":
        return False
    key = storage.native_thread_key(provider, "")
    if not settings.get(key + "id"):
        return False
    hours = os.getenv("NEKO_IDLE_ROTATE_HOURS", settings["context_idle_rotate_hours"])
    last = settings.get(key + "last_active_at")
    if not last or not hours.isdecimal() or int(hours) <= 0:
        return False
    try:
        return datetime.now().astimezone() - datetime.fromisoformat(last).astimezone() >= timedelta(hours=int(hours))
    except (ValueError, OverflowError):
        return False


def _staged_fits(db, staged, before_id, keep):
    if not staged or (before_id is not None and staged["upto_message_id"] >= before_id):
        return False
    # A staged summary may be several turns old. Its uncovered tail must fit the next prompt.
    return not db.execute(
        f"""SELECT 1 FROM messages WHERE id > ? AND id < ? AND (? IS NULL OR merged_into_id IS NOT ?)
               AND {storage.CONTEXT_TURN_FILTER}
             LIMIT 1 OFFSET ?""",
        (staged["upto_message_id"], before_id if before_id is not None else 2**63 - 1,
         before_id, before_id, keep),
    ).fetchone()


def _protected_turn(db, before_id, choice):
    return choice or db.execute(
        """SELECT
            EXISTS(SELECT 1 FROM approvals WHERE scope_type='main_chat' AND status='pending')
            OR EXISTS(SELECT 1 FROM messages
                      WHERE id < ? AND steer_status IN ('queued','running')
                        AND (? IS NULL OR merged_into_id IS NOT ?))""",
        (before_id if before_id is not None else 2**63 - 1, before_id, before_id),
    ).fetchone()[0]


def prepare_turn_rotation(
    before_id=None, *, provider="", model="", input_chars=0, preference_choice=False,
) -> dict | None:
    """Consume a prepared summary in a short SQLite transaction before starting the next turn."""
    if not context_v2_enabled():
        return _legacy_auto_compact(before_id, provider=provider, model=model, input_chars=input_chars)

    with storage.database() as db:
        db.execute("BEGIN")
        epoch = session_epoch(db)
        settings = storage.get_settings(db)
        provider, model = _context_route(provider, model, settings)
        waterline = turn_waterline(db, provider, model, before_id=before_id, input_chars=input_chars)
        staged = _staged(db, epoch) if async_precompute_enabled() else None
        idle = _idle_ready(settings, provider, staged)
        if not waterline["needs_compact"] and not idle:
            return None
        native = waterline["session_mode"] == "native_thread"
        keep = KEEP_RECENT_TURNS if native else waterline["auto_compact_turns"]
        ready = _staged_fits(db, staged, before_id, keep)
        if not waterline["needs_compact"] and not ready:
            return None
        comp = _latest_compaction(db)
        at_turn_limit = not native and bool(db.execute(
            f"""SELECT 1 FROM messages WHERE id > ? AND id < ? AND (? IS NULL OR merged_into_id IS NOT ?)
                   AND {storage.CONTEXT_TURN_FILTER} LIMIT 1 OFFSET ?""",
            (comp["upto_message_id"] if comp else 0, before_id or 2**63 - 1,
             before_id, before_id, keep - 1),
        ).fetchone())
        if (not at_turn_limit and waterline["context_tokens"] * 100 < waterline["rotate_limit_tokens"] * 115
                and _protected_turn(db, before_id, preference_choice)):
            return None

    reason = "turn_limit" if at_turn_limit else "hard_limit" if waterline["needs_compact"] else "idle"
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if session_epoch(db) != epoch:
            return None
        # Re-read under the writer lock because a background completion can replace the draft.
        staged = _staged(db, epoch) if async_precompute_enabled() else None
        if _staged_fits(db, staged, before_id, keep if native else keep - 1):
            db.execute(
                """UPDATE session_compactions SET status='active', trigger_reason=?, session_epoch=?
                   WHERE id=?""", (reason, epoch + 1, staged["id"]),
            )
            result = dict(staged, status="active", trigger_reason=reason, session_epoch=epoch + 1)
            telemetry.record_event("summary_staged_adopted", db)
        elif reason == "idle":
            return None
        else:
            future_draft = staged and before_id is not None and staged["upto_message_id"] >= before_id
            base = comp if future_draft else staged or comp
            rows = _source_rows(db, base["upto_message_id"] if base else 0, before_id)
            if len(rows) > KEEP_RECENT_TURNS:
                rows = rows[:-KEEP_RECENT_TURNS]
            elif len(rows) > 1:
                rows = rows[:-1]
            elif future_draft:
                # An older/replayed turn must not discard a newer draft for a single row.
                return None
            result = None
            if rows:
                rows = _summary_input(db, rows)
                summary = _deterministic_summary(db, base["summary"] if base else "", rows)
                result = _insert_summary(
                    db, epoch + 1, _metadata(base, rows), summary, mode="auto", quality="rule", reason=reason,
                )
                telemetry.record_event("summary_rule_fallback", db)
            # Filtered or pending turns may leave no safe summary source. Retire
            # the overfull thread without advancing the history boundary.
            if not result and not (native and settings.get(storage.native_thread_key(provider, "id"))):
                return None
        _advance_epoch(db, epoch)
        telemetry.record_event(f"context_rotated_{reason}", db)
    if result:
        _refresh_summary_mirror()
    # Codex rotates the thread in the same process: _advance_epoch clears
    # persisted native IDs. ACP still requires a full retirement.
    from backend.runtime.adapters import agy_resident, claude_resident, dsh_acp
    from backend.runtime.adapters import copilot as copilot_acp

    dsh_acp.retire_main_session()
    copilot_acp.retire_main_session()
    claude_resident.retire_main_session()
    agy_resident.retire_main_session()
    return {"compacted": bool(result), "compaction": result}


def maybe_auto_compact(before_id=None, *, provider="", model="", input_chars=0) -> dict | None:
    return prepare_turn_rotation(before_id, provider=provider, model=model, input_chars=input_chars)


def _legacy_auto_compact(before_id, *, provider, model, input_chars):
    with storage.database() as db:
        comp = _latest_compaction(db)
        counts = _recent_counts(db, comp["upto_message_id"] if comp else 0, before_id)
        waterline = _threshold(
            db, provider, model, counts["chars"], counts["recent"], len(comp["summary"]) if comp else 0,
            input_chars, before_id=before_id,
        )
    if not waterline["needs_compact"]:
        return None
    result = compact_session(mode="auto", force=counts["recent"] <= KEEP_RECENT_TURNS, use_llm=False, before_id=before_id)
    return result if result.get("compacted") else None


_precompute_lock = Lock()
_failures = {}


def _prewrite_failed(key):
    with _precompute_lock:
        count = _failures.get(key, (0, 0))[0] + 1
        _failures[key] = (count, monotonic() + min(900, 30 * 2 ** min(count - 1, 5)))
    telemetry.record_event("summary_prewrite_failed")
    if count == 2:
        telemetry.record_event("summary_prewrite_circuit_open")


def _blocked(key, repair):
    count, deadline = _failures.get(key, (0, 0))
    return monotonic() < deadline or (repair and count >= 2)


_precomputing = set()
_last_attempt = {}


def _prewrite_interval(state, staged):
    if not staged:
        return 1
    # Leave one eligible row of slack for the async writer. The staged tail
    # must still fit even if the next turn starts before this draft is ready.
    keep = KEEP_RECENT_TURNS
    if state["session_mode"] != "native_thread":
        keep = min(keep, max(1, state["auto_compact_turns"] - 1))
        if state.get("recent_turns", 0) >= state["auto_compact_turns"] - 1:
            return 1
    if state["context_tokens"] * 10 >= state["rotate_limit_tokens"] * 9:
        return 1
    return max(1, keep - 1)


def maybe_schedule_precompute(provider, model, epoch, mid):
    """Called by the completion pipeline after the turn and its telemetry are committed."""
    from backend.knowledge.organizer import submit_context
    from backend.runtime import aux_llm

    if not async_precompute_enabled():
        return False
    with storage.database() as db:
        db.execute("BEGIN")
        if session_epoch(db) != epoch:
            return False
        comp = _latest_compaction(db)
        staged = _staged(db, epoch)
        repair = bool(comp and comp["quality"] == "rule" and comp["mode"] == "auto" and comp["session_epoch"] == epoch)
        state = turn_waterline(db, provider, model)
        active_upto = comp["upto_message_id"] if comp else 0
        count = _recent_counts(db, staged["upto_message_id"] if staged else active_upto, mid + 1)["recent"]
        above_soft = state["context_tokens"] >= state["soft_limit_tokens"] or (
            state["session_mode"] == "stateless_window"
            and state["recent_turns"] * 4 >= state["auto_compact_turns"] * 3
        )
    if not repair and (not above_soft or count < _prewrite_interval(state, staged)):
        return False
    if not aux_llm.routes():
        logger.debug("上下文摘要预写跳过：没有可用的 HTTP 辅助模型")
        return False
    key = (storage.ROOT, epoch)
    with _precompute_lock:
        for stale in [k for k in _failures if k[0] == key[0] and k[1] < epoch]:
            del _failures[stale]
        if _blocked(key, repair) or key in _precomputing or _last_attempt.get(storage.ROOT) == (epoch, mid):
            return False
        _precomputing.add(key)
        _last_attempt[storage.ROOT] = (epoch, mid)

    if submit_context(_precompute, key, mid, repair):
        telemetry.record_event("summary_prewrite_scheduled")
        return True
    with _precompute_lock:
        _precomputing.discard(key)
        _last_attempt.pop(storage.ROOT, None)
    return False


def _precompute(key, mid, repair):
    root, epoch = key
    try:
        with storage.database() as db:
            db.execute("BEGIN")
            if storage.ROOT != root or session_epoch(db) != epoch:
                return
            prev = _latest_compaction(db)
            if not repair:
                prev = _staged(db, epoch) or prev
            if repair:
                target = prev
                row = db.execute("""SELECT * FROM session_compactions
                    WHERE status='active' AND id < ? AND upto_message_id < ? ORDER BY id DESC LIMIT 1""",
                    (target["id"], target["upto_message_id"]),
                ).fetchone()
                prev = dict(row) if row else None
                mid = target["upto_message_id"]
            rows = _source_rows(db, prev["upto_message_id"] if prev else 0, None, through_id=mid)
            if not rows:
                return
            rows = _summary_input(db, rows)
        summary = _llm_summary(prev["summary"] if prev else "", rows, staged=True)
        if not summary:
            _prewrite_failed(key)
            return
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if storage.ROOT != root or session_epoch(db) != epoch:
                return
            if repair:
                db.execute("UPDATE session_compactions SET summary=?, quality='llm' WHERE id=?", (summary, target["id"]))
            else:
                db.execute("UPDATE session_compactions SET status='superseded' WHERE status='staged' AND session_epoch=?", (epoch,))
                _insert_summary(
                    db, epoch, _metadata(prev, rows), summary, mode="auto", quality="llm", reason="soft_limit", status="staged",
                )
                telemetry.record_event("summary_staged_ready", db)
        with _precompute_lock:
            _failures.pop(key, None)
        if repair:
            _refresh_summary_mirror()
    except Exception:
        _prewrite_failed(key)
        logger.exception("后台上下文摘要预写失败")
    finally:
        with _precompute_lock:
            _precomputing.discard(key)


def prepare_handoff(from_provider, from_model, to_provider, to_model, db=None) -> dict | None:
    """Record a model switch and invalidate all thread/summary work from the previous epoch."""
    if (from_provider, from_model) == (to_provider, to_model):
        return None
    if db is None:
        with storage.database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = prepare_handoff(from_provider, from_model, to_provider, to_model, conn)
        finish_handoff()
        return result

    db.execute("UPDATE model_handoffs SET consumed=1 WHERE consumed=0")
    epoch = session_epoch(db)
    comp = _latest_compaction(db)
    staged = _staged(db, epoch) if async_precompute_enabled() else None
    max_id = db.execute("SELECT coalesce(max(id), 0) FROM messages WHERE " + storage.CONTEXT_TURN_FILTER).fetchone()[0]
    if _staged_fits(db, staged, None, KEEP_RECENT_TURNS):
        db.execute(
            "UPDATE session_compactions SET status='active', mode='handoff', trigger_reason='handoff', session_epoch=? WHERE id=?",
            (epoch + 1, staged["id"]),
        )
        comp = dict(staged, status="active", mode="handoff", trigger_reason="handoff", session_epoch=epoch + 1)
        telemetry.record_event("summary_staged_adopted", db)
    else:
        rows = _source_rows(db, comp["upto_message_id"] if comp else 0, None)
        if len(rows) > KEEP_RECENT_TURNS or (not comp and len(rows) >= 2):
            rows = rows[:-KEEP_RECENT_TURNS] if len(rows) > KEEP_RECENT_TURNS else rows[:-1]
            rows = _summary_input(db, rows)
            summary = _deterministic_summary(db, comp["summary"] if comp else "", rows)
            comp = _insert_summary(
                db, epoch + 1, _metadata(comp, rows), summary, mode="handoff", quality="rule", reason="handoff",
            )
            telemetry.record_event("summary_rule_fallback", db)
    _advance_epoch(db, epoch)
    telemetry.record_event("context_rotated_model", db)
    handoff = None
    if max_id:
        handoff = {
            "from_provider": from_provider, "from_model": from_model or "",
            "to_provider": to_provider, "to_model": to_model or "",
            "at_message_id": max_id, "compaction_id": comp["id"] if comp else None,
            "consumed": 0, "created_at": _now(),
        }
        cur = db.execute(
            """INSERT INTO model_handoffs
               (from_provider, from_model, to_provider, to_model, at_message_id, compaction_id, consumed, created_at)
               VALUES (:from_provider,:from_model,:to_provider,:to_model,:at_message_id,:compaction_id,:consumed,:created_at)""",
            handoff,
        )
        handoff = dict(handoff, id=cur.lastrowid)
    return handoff


def finish_handoff():
    from backend.runtime.adapters import (
        agy_resident,
        claude_resident,
        codex_resident,
        dsh_acp,
    )
    from backend.runtime.adapters import copilot as copilot_acp

    dsh_acp.retire_main_session()
    copilot_acp.retire_main_session()
    codex_resident.retire_main_session()
    claude_resident.retire_main_session()
    agy_resident.retire_main_session()
    _refresh_summary_mirror()


def pending_handoff_for_prompt(db, provider: str) -> tuple[int | None, str | None]:
    """Build a concise handoff note if an unconsumed model switch is pending."""
    handoff = _latest_handoff(db, unconsumed_only=True)
    if not handoff:
        return None, None
    # Allow matching exact target or auto-resolved target
    if handoff["to_provider"] not in (provider, "auto"):
        return None, None
    from_label = format_endpoint(handoff["from_provider"], handoff["from_model"])
    to_label = format_endpoint(handoff["to_provider"], handoff["to_model"])
    note = (
        f"## Model Handoff: {from_label} to {to_label}\n"
        "Continue from the supplied summary, recent dialogue and task state. "
        "Do not ask the user to repeat background already provided."
    )
    return handoff["id"], note


def mark_handoff_consumed(handoff_id: int | None) -> None:
    if not handoff_id:
        return
    with storage.database() as db:
        db.execute("UPDATE model_handoffs SET consumed=1 WHERE id=? AND consumed=0", (handoff_id,))
