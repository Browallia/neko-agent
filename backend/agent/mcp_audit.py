"""Read append-only MCP audit events without overtaking queued runtime output."""

import json
import sqlite3
from pathlib import Path
from typing import Any


def watermark(events_path: Path | None) -> int:
    """Capture the bytes visible before handing an event to the stream bridge."""
    if events_path is not None:
        try:
            return events_path.stat().st_size
        except OSError:
            pass
    return 0


def drain_events(events_path: Path | None, offset: int, *, through: int | None = None) -> tuple[list[dict[str, Any]], int]:
    if events_path is None or (through is not None and through <= offset):
        return [], offset
    from backend.agent.delivery import saved_card

    out: list[dict[str, Any]] = []
    try:
        with open(events_path, encoding="utf-8") as fh:
            fh.seek(offset)
            while (line := fh.readline()).endswith("\n"):
                next_offset = fh.tell()
                if through is not None and next_offset > through:
                    break
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        if mid := item.get("delivery_mid"):
                            saved, body = saved_card(mid, wait_for_commit=True)
                            card = item.get("decision") or {}
                            verified = saved.get("card_id") == card.get("card_id") if saved else (
                                not card and body == item.get("body")
                            )
                            if not verified:
                                offset = next_offset
                                continue
                            item["decision"] = saved
                        out.append(item)
                except json.JSONDecodeError:
                    pass
                offset = next_offset
    except (OSError, sqlite3.Error, UnicodeError):
        pass
    return out, offset
