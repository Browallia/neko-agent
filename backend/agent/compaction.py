"""Session context compaction (/compact + auto-compact) and seamless model handoff."""

import json
import logging
import os
import re
from datetime import datetime

import httpx

from backend.agent import deepseek, preferences
from backend.core import media, storage
from backend.runtime.provider_registry import registry as runtime_registry
from backend.safety.secret_detector import redact_secrets

logger = logging.getLogger(__name__)

AUTO_COMPACT_TURNS = int(os.getenv("AUTO_COMPACT_TURNS") or 16)
AUTO_COMPACT_CHARS = int(os.getenv("AUTO_COMPACT_CHARS") or 10000)
KEEP_RECENT_TURNS = int(os.getenv("COMPACT_KEEP_RECENT") or 4)
MAX_SUMMARY_CHARS = 2000

COMPACT_COMMAND = re.compile(r"^/(?:compact|压缩)(?:\s+(.*))?$", re.IGNORECASE)

PROVIDER_LABELS = {
    "auto": "智能自动",
    "agy": "AGY",
    "codex": "Codex",
    "claude": "Claude Code",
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
        """SELECT id, upto_message_id, source_count, char_count_before, summary, mode, created_at
           FROM session_compactions ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None


def _latest_handoff(db, unconsumed_only: bool = False) -> dict | None:
    where = "WHERE consumed=0" if unconsumed_only else ""
    row = db.execute(
        f"""SELECT id, from_provider, from_model, to_provider, to_model,
                   at_message_id, compaction_id, consumed, created_at
            FROM model_handoffs {where} ORDER BY id DESC LIMIT 1"""
    ).fetchone()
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
        "claude": 200_000, "dsh": 128_000, "deepseek": 128_000,
    }.get(provider, 128_000 if runtime_registry.get(provider) else 8192)


NATIVE_THREAD_MAX_TOKENS = int(os.getenv("NATIVE_THREAD_MAX_TOKENS") or 64_000)


def native_rotation_limit(window: int) -> int:
    """Bounded native CLI thread rotation ceiling: min(window * 0.45, 64_000)."""
    return min(int(window * 0.45), NATIVE_THREAD_MAX_TOKENS)


def latest_native_input_tokens(db, provider: str = "") -> int:
    """Read the latest real input_tokens reported by runtime_traces for the active native thread."""
    try:
        settings = storage.get_settings(db)
        if (provider in ("codex", "claude", "dsh") or runtime_registry.is_profile(provider)) and not settings.get(f"provider_thread:{provider}:id" if runtime_registry.is_profile(provider) else f"{provider}_main_thread_id"):
            return 0
        comp = _latest_compaction(db)
        upto = comp["upto_message_id"] if comp else 0
        if provider:
            row = db.execute(
                """SELECT input_tokens FROM runtime_traces
                   WHERE subtask_id IS NULL AND provider = ? AND input_tokens IS NOT NULL
                     AND (turn_id IS NULL OR turn_id > ?)
                   ORDER BY id DESC LIMIT 1""",
                (provider, upto),
            ).fetchone()
        else:
            row = db.execute(
                """SELECT input_tokens FROM runtime_traces
                   WHERE subtask_id IS NULL AND input_tokens IS NOT NULL
                     AND (turn_id IS NULL OR turn_id > ?)
                   ORDER BY id DESC LIMIT 1""",
                (upto,),
            ).fetchone()
        if row and isinstance(row["input_tokens"], int) and row["input_tokens"] > 0:
            return row["input_tokens"]
    except Exception:
        pass
    return 0


def prompt_budget(provider: str, model: str) -> tuple[int, int, int]:
    window = context_window(provider, model)
    return min(40, max(4, window // 1800)), min(3600, max(600, window // 8)), min(12000, window // 3)


def _threshold(db, provider, model, chars, rows, summary_chars=0, input_chars=0):
    from backend.agent import harness
    from backend.agent.tool_schemas import TOOLS

    if provider in ("", "auto"):
        provider, model = preferences.parse(preferences.read()).get("main", ("auto", ""))
        if provider == "auto":
            from backend.runtime.adapters import resolve_auto_provider

            provider = resolve_auto_provider() or "local"
    window = context_window(provider, model)
    tool_chars = len(json.dumps(TOOLS, ensure_ascii=False)) if provider != "local" else 0
    if provider == "ollama":
        from backend.agent.tool_schemas import LOCAL_TOOLS

        tool_chars = len(json.dumps([
            schema for schema in TOOLS if schema["function"]["name"] in LOCAL_TOOLS
        ], ensure_ascii=False))
    base = 750 if provider in ("ollama", "local") else len(harness.build_static_prefix(db)) + 2200
    settings = storage.get_settings(db)
    if provider == "ollama" or settings.get("include_profile_in_cloud") == "true":
        base += min(len(storage.read_profile()), prompt_budget(provider, model)[2])
    estimated = _estimate_tokens(chars + summary_chars + tool_chars + base + input_chars)
    real_input = latest_native_input_tokens(db, provider if (provider in ("codex", "claude", "dsh") or runtime_registry.is_profile(provider)) else "")
    effective_tokens = max(estimated, real_input)
    target = int(window * 0.72)
    rotate_limit = native_rotation_limit(window)
    native_over_limit = (
        (provider in ("codex", "claude", "dsh") or runtime_registry.is_profile(provider))
        and real_input >= rotate_limit
        and rows >= 1
    )
    turns = max(KEEP_RECENT_TURNS + 1, AUTO_COMPACT_TURNS * window // 8192)
    if os.getenv("AUTO_COMPACT_TURNS"):
        turns = AUTO_COMPACT_TURNS
    char_cap = AUTO_COMPACT_CHARS if os.getenv("AUTO_COMPACT_CHARS") else max(
        AUTO_COMPACT_CHARS, int(target * 1.6) - base - tool_chars,
    )
    needs = (
        native_over_limit
        or (rows > KEEP_RECENT_TURNS and (rows >= turns or chars >= char_cap or effective_tokens >= target))
    )
    return window, effective_tokens, turns, char_cap, needs


def context_state(db=None) -> dict:
    """Return current session context health, latest compaction summary, and active handoff."""

    def _compute(conn):
        comp = _latest_compaction(conn)
        upto = comp["upto_message_id"] if comp else 0
        active_rows = conn.execute(
            """SELECT id, content, reply, tool_calls FROM messages
               WHERE filed=0 AND morning_briefing IS NULL
                 AND coalesce(steer_status,'done') NOT IN ('queued','running')
                     AND lower(content) NOT LIKE '/compact%' AND content NOT LIKE '/压缩%'
               ORDER BY id ASC"""
        ).fetchall()
        uncompacted = [r for r in active_rows if r["id"] > upto]
        uncompacted_chars = sum(
            len(r["content"] or "") + len(r["reply"] or "") + len(r["tool_calls"] or "")
            for r in uncompacted
        )
        summary_chars = len(comp["summary"]) if comp else 0
        handoff = _latest_handoff(conn, unconsumed_only=False)
        window, estimate, turns, chars, needs = _threshold(
            conn, "", "", uncompacted_chars, len(uncompacted), summary_chars,
        )
        return {
            "active_turns": len(active_rows),
            "uncompacted_turns": len(uncompacted),
            "uncompacted_chars": uncompacted_chars,
            "estimated_tokens": estimate,
            "context_window": window,
            "keep_recent_turns": KEEP_RECENT_TURNS,
            "auto_compact_turns": turns,
            "auto_compact_chars": chars,
            "needs_compact": needs,
            "compaction": comp,
            "handoff": handoff,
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
    current = None
    for line in redact_secrets(summary).splitlines():
        stripped = line.strip()
        if stripped.startswith("###"):
            if "目标" in stripped or "话题" in stripped:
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
    instructions_text: str,
) -> str:
    """Fast, zero-network structured distiller preserving goals, facts, decisions, and open items."""
    names = storage.labels(db)
    buckets = _parse_existing_sections(previous_summary)

    for row in rows:
        content = _clean_line(row["content"], 110)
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
            if title:
                entry = f"{title}（{progress}）" if progress else title
                buckets["goals"].append(entry)
            if conclusion:
                buckets["decisions"].append(
                    f"{title}：{conclusion}" if title else conclusion
                )

        if content:
            domain_label = names.get(row["domain"], row["domain"])
            if (
                row["archived"]
                or re.search(r"\d|花了|预算|计划|架构|调研|股票|项目|方案", content)
                or len(buckets["facts"]) < 4
            ):
                buckets["facts"].append(f"[{domain_label}] {content}")

            if re.search(r"决定|改用|设为|以后|默认|优先|确认|同意|选定|采用", content):
                buckets["decisions"].append(content)

        if (
            reply
            and re.search(r"结论|建议|已更新|已完成|已派发|已记录", reply)
            and not reply.startswith(("已派发子任务", "已重新派发子任务"))
        ):
            buckets["decisions"].append(reply[:100])

    # Include active routing preferences from instructions.md
    for line in redact_secrets(instructions_text).splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            buckets["decisions"].append("路由规则：" + stripped[2:].strip())

    # Open todos and active subtasks are injected live via Active Ledger (never frozen here).
    goals = _dedup_tail(buckets["goals"], 4) or ["持续中的主会话协助与个人记忆整理"]
    facts = _dedup_tail(buckets["facts"], 6) or ["暂无额外新增事实"]
    decisions = _dedup_tail(buckets["decisions"], 5) or ["暂无显式新增决策"]

    md = "\n".join(
        [
            "### 当前目标与进行中话题",
            *(f"- {x}" for x in goals),
            "",
            "### 关键事实与已确认信息",
            *(f"- {x}" for x in facts),
            "",
            "### 已做决策与偏好约定",
            *(f"- {x}" for x in decisions),
        ]
    )
    return md[:MAX_SUMMARY_CHARS]


def _format_turns_for_llm(rows: list) -> str:
    lines = []
    for row in rows:
        content = _clean_line(row["content"], 320)
        reply = _clean_line(row["reply"], 360)
        image_hint = row.get("image_hint", "") if isinstance(row, dict) else ""
        if not content and not reply and not image_hint:
            continue
        lines.append(f"[#{row['id']} {row['domain']}] 用户：{content}")
        if reply:
            lines.append(f"助手：{reply}")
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


def compact_session(
    mode: str = "manual",
    *,
    force: bool = False,
    use_llm: bool = True,
    before_id: int | None = None,
    reset_sessions: tuple[str, ...] | None = None,
) -> dict:
    """Compact older uncompacted turns into a persistent structured context summary."""
    instructions_text = preferences.read()
    with storage.database() as db:
        db.execute("BEGIN")
        prev = _latest_compaction(db)
        prev_upto = prev["upto_message_id"] if prev else 0
        prev_summary = prev["summary"] if prev else ""

        if before_id is not None:
            active = db.execute(
                """SELECT id, domain, content, reply, archived, topic, created_at
                   FROM messages
                   WHERE filed=0 AND morning_briefing IS NULL AND id < ?
                     AND coalesce(steer_status,'done') NOT IN ('queued','running')
                     AND NOT EXISTS (
                       SELECT 1 FROM messages pending
                       WHERE pending.steer_status IN ('queued','running')
                         AND pending.id <= max(messages.id, coalesce(messages.merged_into_id, messages.id))
                     )
                     AND lower(content) NOT LIKE '/compact%' AND content NOT LIKE '/压缩%'
                   ORDER BY id ASC""",
                (before_id,),
            ).fetchall()
        else:
            active = db.execute(
                """SELECT id, domain, content, reply, archived, topic, created_at
                   FROM messages
                   WHERE filed=0 AND morning_briefing IS NULL
                     AND coalesce(steer_status,'done') NOT IN ('queued','running')
                     AND NOT EXISTS (
                       SELECT 1 FROM messages pending
                       WHERE pending.steer_status IN ('queued','running')
                         AND pending.id <= max(messages.id, coalesce(messages.merged_into_id, messages.id))
                     )
                     AND lower(content) NOT LIKE '/compact%' AND content NOT LIKE '/压缩%'
                   ORDER BY id ASC"""
            ).fetchall()
        if not active:
            return {
                "compacted": False,
                "message": "当前主会话暂无可压缩的对话记录",
                "state": context_state(db),
            }

        uncompacted = [r for r in active if r["id"] > prev_upto]
        if len(uncompacted) > KEEP_RECENT_TURNS:
            target_rows = uncompacted[:-KEEP_RECENT_TURNS]
        elif force and len(uncompacted) >= 2:
            # Manual compact with a short session: keep the latest turn verbatim and summarize earlier turns
            target_rows = uncompacted[:-1]
        elif force and len(uncompacted) == 1:
            target_rows = uncompacted
        elif force and prev and len(active) > 0:
            # Already compacted up to tail; refresh summary from full active turns up to keep window
            target_rows = (
                active[:-KEEP_RECENT_TURNS]
                if len(active) > KEEP_RECENT_TURNS
                else active
            )
            prev_summary = ""
        else:
            return {
                "compacted": False,
                "message": "当前上下文已经足够精简，无需重复压缩",
                "state": context_state(db),
            }

        images = media.by_message(db, [row["id"] for row in target_rows])
        target_rows = [dict(row, image_hint=media.context_lines(images.get(row["id"], ()))) for row in target_rows]

    chars_before = sum(
        len(r["content"] or "") + len(r["reply"] or "") + len(r["image_hint"]) for r in target_rows
    )
    upto_id = target_rows[-1]["id"]
    total_covered = (prev["source_count"] if prev and prev_summary else 0) + len(
        target_rows
    )

    summary = ""
    if use_llm:
        turns_text = _format_turns_for_llm(target_rows)
        if turns_text:
            try:
                candidate = deepseek.summarize_context(
                    redact_secrets(prev_summary), turns_text, redact_secrets(instructions_text)
                )
                if candidate:
                    summary = redact_secrets(candidate)
            except (
                OSError,
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                logger.warning(
                    "LLM 上下文压缩回退到本地结构化提炼 (%s)", type(exc).__name__
                )

    if not summary:
        with storage.database() as db:
            summary = _deterministic_summary(
                db, prev_summary, target_rows, instructions_text
            )

    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        latest = _latest_compaction(db)
        if (latest and latest["id"]) != (prev and prev["id"]):
            return {
                "compacted": False,
                "message": "其他请求已更新上下文摘要",
                "state": context_state(db),
            }
        now = _now()
        cur = db.execute(
            """INSERT INTO session_compactions
               (upto_message_id, source_count, char_count_before, summary, mode, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (upto_id, total_covered, chars_before, summary, mode, now),
        )
        comp = {
            "id": cur.lastrowid,
            "upto_message_id": upto_id,
            "source_count": total_covered,
            "char_count_before": chars_before,
            "summary": summary,
            "mode": mode,
            "created_at": now,
        }
        _write_summary_mirror(comp)
    from backend.agent import cli_chat

    if reset_sessions is None:
        reset_sessions = ('codex', 'claude', 'dsh', *(pid for pid in runtime_registry.snapshot() if runtime_registry.is_profile(pid)))
    for pid in reset_sessions:
        cli_chat.clear_native_session(pid)
    return {
        "compacted": True,
        "message": f"已压缩 {len(target_rows)} 轮对话（累计覆盖 {total_covered} 轮，原 {chars_before} 字 → {len(summary)} 字）",
        "compaction": comp,
        "state": context_state(),
    }


def maybe_auto_compact(before_id: int | None = None, *, provider="", model="", input_chars=0) -> dict | None:
    """Automatically compact earlier turns when uncompacted context exceeds thresholds."""
    with storage.database() as db:
        comp = _latest_compaction(db)
        upto = comp["upto_message_id"] if comp else 0
        if before_id is not None:
            rows = db.execute(
                """SELECT id, content, reply, tool_calls FROM messages
                   WHERE filed=0 AND morning_briefing IS NULL AND id > ? AND id < ?
                     AND coalesce(steer_status,'done') NOT IN ('queued','running')
                     AND lower(content) NOT LIKE '/compact%' AND content NOT LIKE '/压缩%'""",
                (upto, before_id),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT id, content, reply, tool_calls FROM messages
                   WHERE filed=0 AND morning_briefing IS NULL AND id > ?
                     AND coalesce(steer_status,'done') NOT IN ('queued','running')
                     AND lower(content) NOT LIKE '/compact%' AND content NOT LIKE '/压缩%'""",
                (upto,),
            ).fetchall()
        chars = sum(len(r["content"] or "") + len(r["reply"] or "") + len(r["tool_calls"] or "") for r in rows)
        _, _, _, _, needs = _threshold(
            db, provider, model, chars, len(rows), len(comp["summary"]) if comp else 0, input_chars
        )
    if not needs:
        return None
    # If native thread real input_tokens crossed the bounded rotation ceiling even with few uncompacted
    # SQL turns (e.g. heavy native tool outputs), force summary refresh + native thread rotation.
    force_rotate = len(rows) <= KEEP_RECENT_TURNS
    # Use fast deterministic distillation on the synchronous reply hot path so first-token latency stays low.
    result = compact_session(
        mode="auto", force=force_rotate, use_llm=False, before_id=before_id,
        **({"reset_sessions": (provider,)} if runtime_registry.get(provider) else {})
    )
    if not result.get("compacted") and force_rotate and (provider in ("codex", "claude", "dsh") or runtime_registry.is_profile(provider)):
        from backend.agent import cli_chat

        cli_chat.clear_native_session(provider)
    return result if result.get("compacted") else None


def prepare_handoff(
    from_provider: str,
    from_model: str,
    to_provider: str,
    to_model: str,
) -> dict | None:
    """Prepare a seamless context handoff when switching the main Agent model.

    Uses fast local structured distillation (never blocks model switching on remote latency)
    while preserving any richer existing compaction summary.
    """
    if (from_provider, from_model) == (to_provider, to_model):
        return None
    with storage.database() as db:
        active_count, max_id = db.execute(
            "SELECT count(*), coalesce(max(id), 0) FROM messages WHERE filed=0 AND morning_briefing IS NULL"
        ).fetchone()
        if not active_count:
            return None
        comp = _latest_compaction(db)
        upto = comp["upto_message_id"] if comp else 0
        uncompacted_count = db.execute(
            "SELECT count(*) FROM messages WHERE filed=0 AND morning_briefing IS NULL AND id > ?", (upto,)
        ).fetchone()[0]

    # Refresh structured summary quickly if there are uncompacted turns beyond the recent tail
    # (or if no summary exists yet for a multi-turn session)
    if uncompacted_count > KEEP_RECENT_TURNS or (not comp and active_count >= 2):
        custom = tuple(pid for pid in (from_provider, to_provider) if runtime_registry.get(pid))
        res = compact_session(mode="handoff", force=not comp, use_llm=False, **({"reset_sessions": custom} if custom else {}))
        comp = res.get("compaction") or comp

    with storage.database() as db:
        now = _now()
        cur = db.execute(
            """INSERT INTO model_handoffs
               (from_provider, from_model, to_provider, to_model, at_message_id, compaction_id, consumed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
            (
                from_provider,
                from_model or "",
                to_provider,
                to_model or "",
                max_id,
                comp["id"] if comp else None,
                now,
            ),
        )
        return {
            "id": cur.lastrowid,
            "from_provider": from_provider,
            "from_model": from_model or "",
            "to_provider": to_provider,
            "to_model": to_model or "",
            "at_message_id": max_id,
            "compaction_id": comp["id"] if comp else None,
            "consumed": 0,
            "created_at": now,
        }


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
    rules_text = redact_secrets(preferences.read()).strip()
    rules_block = ""
    if rules_text and rules_text != "# 路由偏好":
        rules_block = f"\n当前用户记忆与路由规则：\n{rules_text[:800]}\n"
    note = (
        f"## 模型无缝交接说明（Handoff）\n"
        f"用户刚刚把主会话模型从「{from_label}」切换到当前的「{to_label}」。\n"
        f"系统已为你自动注入压缩后的会话摘要、最近关键对话与子任务状态。"
        f"{rules_block}"
        f"请自然承接上文语境直接继续对话，不要说不记得之前内容，也不要让用户重复背景。"
    )
    return handoff["id"], note


def mark_handoff_consumed(handoff_id: int | None) -> None:
    if not handoff_id:
        return
    with storage.database() as db:
        db.execute("UPDATE model_handoffs SET consumed=1 WHERE id=?", (handoff_id,))
