"""Track confirmation of important profile and behavior entries."""

from datetime import date, timedelta

from backend.core import storage
from backend.knowledge.router import SECRET


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS memory_confirmations(
        kind TEXT NOT NULL, text TEXT NOT NULL, confirmed_on TEXT NOT NULL,
        source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        PRIMARY KEY(kind,text))""")


def observe(db, kind: str, content: str, confirmed: date, *, source: int | None = None, confirmed_entry: str | None = None):
    def entries(text):
        return {
            line.strip()[2:].strip() for line in text.splitlines()
            if line.strip().startswith(("- ", "* ")) and not SECRET.search(line)
        }

    if isinstance(confirmed_entry, str):
        cleaned = confirmed_entry.strip()
        if cleaned.startswith(("- ", "* ")):
            cleaned = cleaned[2:].strip()
        confirmed_entry = cleaned or None
    before = {row[0] for row in db.execute("SELECT text FROM memory_confirmations WHERE kind=?", (kind,))}
    after = entries(content)
    db.executemany(
        "DELETE FROM memory_confirmations WHERE kind=? AND text=?",
        [(kind, line) for line in before - after],
    )
    for line in after - before:
        db.execute("INSERT OR IGNORE INTO memory_confirmations VALUES(?,?,?,?)",
                   (kind, line, confirmed.isoformat(), source if line == confirmed_entry else None))
    if confirmed_entry in after:
        db.execute("""UPDATE memory_confirmations SET confirmed_on=?,
                   source_message_id=coalesce(?,source_message_id) WHERE kind=? AND text=?""",
                   (confirmed.isoformat(), source, kind, confirmed_entry))


def stale(db, today: date) -> list[dict]:
    for kind, content in (("profile", storage.read_profile()), ("behavior", storage.read_behavior())):
        # Legacy content starts its review interval when first observed.
        observe(db, kind, content, today)
    cutoff = (today - timedelta(days=180)).isoformat()
    return [{
        "stage": "lifecycle", "code": "memory_needs_confirmation",
        "text": f"长期未复核的{'画像' if row['kind'] == 'profile' else '交互规则'}条目「{row['text'][:140]}」",
        "source_message_id": row["source_message_id"],
    } for row in db.execute("""SELECT * FROM memory_confirmations WHERE confirmed_on <= ?
        ORDER BY confirmed_on,kind,text LIMIT 6""", (cutoff,))]
