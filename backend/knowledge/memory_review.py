"""Provenance and bounded, independent history for human-readable preferences."""

import hashlib
import json
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher

from backend.core import storage
from backend.safety.secret_detector import SECRET, redact_secrets

KINDS = ("profile", "behavior", "instructions")
FIELDS = (
    "text",
    "confirmed_on",
    "source_message_id",
    "source_type",
    "source_excerpt",
    "created_at",
    "updated_at",
)


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS memory_confirmations(
        kind TEXT NOT NULL, text TEXT NOT NULL, confirmed_on TEXT NOT NULL,
        source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        PRIMARY KEY(kind,text))""")
    cols = {r[1] for r in db.execute("PRAGMA table_info(memory_confirmations)")}
    for name, default in (
        ("source_type", "legacy"),
        ("source_excerpt", ""),
        ("created_at", ""),
        ("updated_at", ""),
    ):
        if name not in cols:
            db.execute(
                f"ALTER TABLE memory_confirmations ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'"
            )
    db.execute("""CREATE TABLE IF NOT EXISTS memory_snapshots(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK(kind IN ('profile','behavior','instructions')),
        content TEXT NOT NULL, content_hash TEXT NOT NULL,
        actor TEXT NOT NULL CHECK(actor IN ('baseline','assistant','user','dreaming','rollback')),
        summary TEXT NOT NULL DEFAULT '', source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL, provenance TEXT NOT NULL DEFAULT '[]')""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_snapshots_kind_id ON memory_snapshots(kind,id DESC)"
    )


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def lines(kind, content):
    if kind == "instructions":
        from backend.agent import preferences

    for line_no, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or SECRET.search(line):
            continue
        if line.startswith(("- ", "* ")):
            text = line[2:].strip()
        elif kind == "instructions" and preferences.parse(line, preserve_unknown=True):
            text = line
        else:
            continue
        if text:
            yield line_no, text


def read(kind):
    if kind == "instructions":
        from backend.agent import preferences

        return preferences.read()
    return {"profile": storage.read_profile, "behavior": storage.read_behavior}[kind]()


def records(db, kind):
    return {
        r["text"]: dict(r)
        for r in db.execute(
            f"SELECT {','.join(FIELDS)} FROM memory_confirmations WHERE kind=?", (kind,)
        )
    }


def _insert(db, kind, row):
    db.execute(
        f"INSERT INTO memory_confirmations (kind,{','.join(FIELDS)}) VALUES(?,?,?,?,?,?,?,?)",
        (kind, *(row[k] for k in FIELDS)),
    )


def observe(
    db,
    kind,
    content,
    confirmed,
    *,
    source=None,
    confirmed_entry=None,
    source_type=None,
    merged=(),
):
    before = records(db, kind)
    after = dict.fromkeys(text for _, text in lines(kind, content))
    removed, added = before.keys() - after.keys(), after.keys() - before.keys()
    source_type = source_type or ("user_chat" if source is not None else "legacy")
    stamp = now()
    confirmed_entry = (
        (confirmed_entry or "").strip().removeprefix("- ").removeprefix("* ").strip()
    )
    original = (
        next(storage.iter_trusted_user_utterances(db, message_id=source), None)
        if source
        else None
    )
    inherited = None
    if source_type == "user_edit" and len(removed) == len(added) == 1:
        old, new = next(iter(removed)), next(iter(added))
        if SequenceMatcher(None, old.casefold(), new.casefold()).ratio() >= 0.65:
            inherited = before[old]
    elif source_type == "dreaming":
        inherited = min(
            (
                before[t]
                for t in merged
                if t in before and before[t]["source_message_id"]
            ),
            key=lambda r: r["source_message_id"],
            default=None,
        )
    db.executemany(
        "DELETE FROM memory_confirmations WHERE kind=? AND text=?",
        ((kind, t) for t in removed),
    )
    for text in after:
        reconfirm = confirmed_entry == text
        if text not in added and not reconfirm:
            continue
        carry = (
            before.get(text)
            or (inherited if source_type == "user_edit" or reconfirm else None)
            or {}
        )
        direct = (
            original
            if reconfirm or (kind == "instructions" and text in added)
            else None
        )
        confirmed_on = (
            carry["confirmed_on"]
            if inherited and carry is inherited and source_type == "user_edit"
            else confirmed.isoformat()
        )
        row = dict(
            text=text,
            confirmed_on=confirmed_on,
            source_type=source_type,
            source_message_id=direct["id"]
            if direct
            else carry.get("source_message_id"),
            source_excerpt=redact_secrets(direct["content"])[:120]
            if direct
            else carry.get("source_excerpt", ""),
            created_at=carry.get("created_at") or stamp,
            updated_at=stamp,
        )
        db.execute(
            "DELETE FROM memory_confirmations WHERE kind=? AND text=?", (kind, text)
        )
        _insert(db, kind, row)


def snapshots(db, kind, limit=50):
    return db.execute(
        "SELECT * FROM memory_snapshots WHERE kind=? ORDER BY id DESC LIMIT ?",
        (kind, limit),
    ).fetchall()


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def undo_target(versions, current):
    if not versions:
        return None
    if versions[0]["content_hash"] != _hash(current):
        # The current file is a new, as yet unsnapshotted version.
        return versions[0]
    return versions[1] if len(versions) > 1 else None


def _snapshot(db, kind, text, actor, summary, source):
    # A legacy hand-edited secret must not be copied into the history database.
    safe = redact_secrets(text)
    if safe != text:
        source = None
    sid = db.execute(
        """INSERT INTO memory_snapshots
        (kind,content,content_hash,actor,summary,source_message_id,created_at,provenance)
        VALUES(?,?,?,?,?,?,?,?)""",
        (
            kind,
            safe,
            _hash(text),
            actor,
            summary,
            source,
            now(),
            json.dumps(list(records(db, kind).values()), ensure_ascii=False),
        ),
    ).lastrowid
    db.execute(
        """DELETE FROM memory_snapshots WHERE kind=? AND id NOT IN
        (SELECT id FROM memory_snapshots WHERE kind=? ORDER BY id DESC LIMIT 50)""",
        (kind, kind),
    )
    return sid


def write(
    db,
    kind,
    text,
    *,
    source=None,
    confirmed_entry=None,
    actor=None,
    merged=(),
    restore=None,
):
    """Caller owns the preference locks and SQLite writer transaction."""
    if kind not in KINDS or not db.in_transaction:
        raise ValueError("preference write requires a writer transaction")
    original = read(kind)
    latest = next(iter(snapshots(db, kind, 1)), None)
    actor = actor or ("assistant" if source is not None else "user")
    # Import legacy/manual filesystem edits without attributing them to this request.
    if latest is None or latest["content_hash"] != _hash(original):
        observe(db, kind, original, date.today())
        if original != text:
            latest_id = _snapshot(
                db,
                kind,
                original,
                "baseline",
                "初始版本" if latest is None else "文件原有版本",
                None,
            )
        else:
            latest_id = latest["id"] if latest else None
    else:
        latest_id = latest["id"]
    if original == text:
        return latest_id, None
    observe(
        db,
        kind,
        text,
        date.today(),
        source=source,
        confirmed_entry=confirmed_entry,
        merged=merged,
        source_type={
            "assistant": "user_chat",
            "dreaming": "dreaming",
            "user": "user_edit",
        }.get(actor, "legacy"),
    )
    summary = {"assistant": "对话更新", "dreaming": "夜间整理", "user": "手动编辑"}.get(
        actor, ""
    )
    if restore is not None:
        summary = f"恢复到 {restore['created_at']} 的版本"
        valid = {t for _, t in lines(kind, text)}
        for row in json.loads(restore["provenance"]):
            if row["text"] in valid:
                if (
                    row["source_message_id"]
                    and not db.execute(
                        "SELECT 1 FROM messages WHERE id=?", (row["source_message_id"],)
                    ).fetchone()
                ):
                    row["source_message_id"] = None
                db.execute(
                    "DELETE FROM memory_confirmations WHERE kind=? AND text=?",
                    (kind, row["text"]),
                )
                _insert(db, kind, row)
    if (
        source
        and not db.execute("SELECT 1 FROM messages WHERE id=?", (source,)).fetchone()
    ):
        source = None
    sid = _snapshot(db, kind, text, actor, summary, source)
    path = storage.MEM / f"{kind}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    db.preference_paths.setdefault(
        path, path.read_text(encoding="utf8") if path.exists() else None
    )
    storage.write(path, text)
    if kind in ("profile", "behavior"):
        db.notify("briefing")
    return sid, latest_id


def entries(db, kind, content):
    existing = records(db, kind)
    available = {
        r[0]
        for r in db.execute(
            """SELECT DISTINCT m.id FROM memory_confirmations c
        JOIN messages m ON m.id=c.source_message_id WHERE c.kind=?""",
            (kind,),
        )
    }
    result = []
    for line_no, text in lines(kind, content):
        row = existing.get(
            text,
            dict(
                source_type="legacy",
                source_message_id=None,
                source_excerpt="",
                confirmed_on=None,
                created_at=None,
                updated_at=None,
            ),
        )
        result.append(
            {
                **row,
                "line_no": line_no,
                "text": text,
                "message_available": row.get("source_message_id") in available,
            }
        )
    return result


def stale(db, today: date) -> list[dict]:
    for kind in ("profile", "behavior"):
        observe(db, kind, read(kind), today)
    cutoff = (today - timedelta(days=180)).isoformat()
    return [
        {
            "stage": "lifecycle",
            "code": "memory_needs_confirmation",
            "text": f"长期未复核的{'画像' if row['kind'] == 'profile' else '交互规则'}条目「{row['text'][:140]}」",
            "source_message_id": row["source_message_id"],
        }
        for row in db.execute(
            """SELECT * FROM memory_confirmations WHERE confirmed_on <= ?
        AND kind IN ('profile','behavior') ORDER BY confirmed_on,kind,text LIMIT 6""",
            (cutoff,),
        )
    ]
