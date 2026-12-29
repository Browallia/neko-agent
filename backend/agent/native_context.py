"""Volatile native chat context; never part of the cached system prefix."""

from pathlib import Path

from backend.core import storage


def _cold_stats_header(provider: str, model: str, turn_mid: int | None, *, paths=False) -> str:
    """Build the numeric header and, for direct native reads, the active SQLite URI."""
    try:
        from backend.agent import compaction as _compaction

        with storage.database() as db:
            # Use the open DB, including non-default homes. mode=ro avoids creating a
            # second, empty database if the path is wrong or later disappears.
            raw = db.execute("PRAGMA database_list").fetchone()[2] if paths else ""
            uri = Path(raw).as_uri() if raw else ""
            state = _compaction.turn_waterline(db, provider, model, before_id=turn_mid)
            active_subs = db.execute(
                "SELECT count(*) FROM subtasks WHERE owner='main' AND local_analysis=0 AND status IN ('queued','running','waiting_approval')"
            ).fetchone()[0]
        depth, limit = state["context_tokens"], state["rotate_limit_tokens"]
        ctx_str = f"{depth / 1000:g}k/{limit / 1000:g}k ({state['usage_pct']}%)"
        turn_str = f"#{turn_mid}" if turn_mid is not None else "-"
        anchor = f"\nHost database (read-only): {uri}?mode=ro" if uri else ""
        return f"[ctx:{ctx_str} | active_subtasks:{active_subs} | turn:{turn_str}]{anchor}"
    except Exception:
        return ""


def _wrap_turn_context(user_text: str, sys_dynamic: str, cold_header: str = "") -> str:
    """Prepend volatile per-turn context in a compact <turn_context> block so system prefix stays cache-hot."""
    parts = [p.strip() for p in (cold_header, sys_dynamic) if p and p.strip()]
    if not parts:
        return user_text
    ctx_block = "<turn_context>\n" + "\n".join(parts) + "\n</turn_context>"
    return f"{ctx_block}\n\n{user_text}" if user_text else ctx_block
