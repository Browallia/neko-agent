"""Structured view and undo for the existing Markdown preference files."""

import re
from difflib import SequenceMatcher
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from backend.agent import preferences
from backend.api.settings import edit_instructions
from backend.core import storage
from backend.knowledge import memory_review as review
from backend.knowledge.memory_conflicts import dismiss_conflict, entry_hash
from backend.safety.secret_detector import SECRET

router = APIRouter(prefix="/api/memory")
Kind = Literal["profile", "behavior", "instructions"]
EntryKind = Literal["profile", "behavior"]
router.post("/conflicts/dismiss")(dismiss_conflict)


def _view(db, kind):
    content = review.read(kind)
    versions = review.snapshots(db, kind, 2)
    entries = review.entries(db, kind, content)
    if kind in ("behavior", "profile"):
        for entry in entries:
            entry["entry_hash"] = entry_hash(entry["text"])
    return {
        "kind": kind,
        "content": content,
        "entries": entries,
        "latest_snapshot_id": versions[0]["id"] if versions else None,
        "can_undo": review.undo_target(versions, content) is not None,
    }


class Entry(BaseModel):
    kind: EntryKind
    old_text: str = Field(min_length=1, max_length=8192)
    new_text: str = Field(min_length=1, max_length=8192)


class Forget(BaseModel):
    kind: EntryKind
    text: str = Field(min_length=1, max_length=8192)


def _edit_entry(kind, old, new=None):
    if new is not None:
        new = new.strip()
        if not new or len(new.splitlines()) != 1 or "\0" in new or SECRET.search(new):
            raise HTTPException(400, "请提供一行不含敏感信息的内容")
    with storage.preference_transaction() as db:
        content = review.read(kind)
        entries = list(review.lines(kind, content))
        indices = [i - 1 for i, text in entries if text == old]
        if len(indices) != 1 or new != old and any(text == new for _, text in entries):
            raise HTTPException(409, "记忆已变更或条目重复，请刷新后重试")
        lines = content.splitlines(keepends=True)
        idx = indices[0]
        if new is None:
            del lines[idx]
        else:
            marker = re.match(r"^([ \t]*[-*] +)", lines[idx])
            ending = "\n" if lines[idx].endswith("\n") else ""
            lines[idx] = (marker[1] if marker else "- ") + new + ending
        updated = "".join(lines)
        if len(updated) > max(8192, len(content)):
            raise HTTPException(400, "偏好超过容量")
        sid, undo_id = storage.write_preference(kind, updated, db=db)
        result = {"ok": True, "snapshot_id": sid, "undo_snapshot_id": undo_id}
        if new is not None:
            result["entry"] = next(
                e for e in review.entries(db, kind, updated) if e["line_no"] == idx + 1
            )
        return result


@router.patch("/entry")
def change_entry(body: Entry):
    return _edit_entry(body.kind, body.old_text, body.new_text)


@router.delete("/entry")
def forget_entry(body: Forget):
    return _edit_entry(body.kind, body.text)


@router.get("/{kind}")
def get_memory(kind: Kind):
    # Serialize with cross-process writers to read the file and its provenance
    # from the same committed version.
    with storage.preference_transaction() as db:
        return _view(db, kind)


@router.get("/{kind}/snapshots")
def list_snapshots(kind: Kind, limit: int = Query(20, ge=1, le=50)):
    with storage.database() as db:
        versions = review.snapshots(db, kind, limit + 1)
    result = []
    for i, row in enumerate(versions[:limit]):
        before = (
            versions[i + 1]["content"].splitlines() if i + 1 < len(versions) else []
        )
        after = row["content"].splitlines()
        added, removed = [], []
        for tag, b0, b1, a0, a1 in SequenceMatcher(None, before, after).get_opcodes():
            if tag != "equal":
                added.extend(after[a0:a1])
                removed.extend(before[b0:b1])
        item = {
            k: row[k]
            for k in (
                "id",
                "kind",
                "actor",
                "summary",
                "created_at",
                "source_message_id",
                "content_hash",
            )
        }
        result.append({**item, "added_lines": added, "removed_lines": removed})
    return {"kind": kind, "snapshots": result}


class Rollback(BaseModel):
    snapshot_id: int | None = Field(None, gt=0)
    skip_invalid_routes: bool = False


def _target(db, kind, sid, current):
    if sid is None:
        row = review.undo_target(review.snapshots(db, kind, 2), current)
    else:
        row = db.execute(
            "SELECT * FROM memory_snapshots WHERE kind=? AND id=?", (kind, sid)
        ).fetchone()
    if row is None:
        raise HTTPException(404 if sid else 409, "没有可恢复的版本")
    if "\0" in row["content"] or SECRET.search(row["content"]):
        raise HTTPException(409, "历史版本含敏感信息或无效字符，不能恢复")
    return row


def _validated_routes(content, *, skip):
    invalid = []
    parts = re.split(r"([,，。；;\n、])", content)
    for i in range(0, len(parts), 2):
        rules = preferences.parse(parts[i], preserve_unknown=True)
        try:
            preferences.validate_rules(rules)
        except HTTPException as exc:
            invalid.append({"text": parts[i].strip(), "reason": exc.detail})
            parts[i] = ""
    if invalid and not skip:
        raise HTTPException(
            409, {"message": "历史版本包含不可用路由", "invalid_routes": invalid}
        )
    cleaned = "".join(parts) if invalid else content
    return cleaned, preferences.parse(cleaned, preserve_main=True)


@router.post("/{kind}/rollback")
def rollback(kind: Kind, body: Rollback | None = None):
    body = body or Rollback()

    def response(db, receipt):
        sid, undo_id = receipt
        return {
            **_view(db, kind),
            "ok": True,
            "snapshot_id": sid,
            "undo_snapshot_id": undo_id,
        }

    if kind == "instructions":

        def transform(db, original):
            row = _target(db, kind, body.snapshot_id, original)
            text, rules = _validated_routes(
                row["content"], skip=body.skip_invalid_routes
            )
            return text, rules, {"actor": "rollback", "restore": row}

        try:
            return edit_instructions(transform, respond=response)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    with storage.preference_transaction() as db:
        row = _target(db, kind, body.snapshot_id, review.read(kind))
        receipt = storage.write_preference(
            kind, row["content"], db=db, actor="rollback", restore=row
        )
        return response(db, receipt)
