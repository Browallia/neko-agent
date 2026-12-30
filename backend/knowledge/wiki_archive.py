"""Deterministic audit and snapshot-backed removal from the live Wiki index."""

import logging
import re
import subprocess
from datetime import UTC, timedelta
from pathlib import PurePosixPath

from backend.core import fs_security, storage
from backend.knowledge import dreaming_schedule, topics, wiki, wiki_engine
from backend.safety.secret_detector import SECRET

COLD_DAYS = 90
PAGE_BYTES = 64 * 1024
MAX_ARCHIVES = 20
_PRIVATE = re.compile(
    r"\b(?:private|sensitive|confidential|credentials?|(?:api|access|private)[ _-]?keys?)\b"
    r"|敏感|私密|保密|机密|密钥|密码|凭证",
    re.IGNORECASE,
)
logger = logging.getLogger(__name__)


def archive_path(space, slug):
    for part in (space, slug):
        if (
            not part
            or part in (".", "..")
            or "/" in part
            or "\\" in part
            or "\x00" in part
        ):
            raise ValueError("Invalid Wiki archive path")
    return PurePosixPath("archive", space, slug + ".md")


def _protected(db, page, cutoff):
    if (
        page["source"] == "manual"
        or page["pinned"]
        or page["edit_lock"] != "none"
        or (page["conflict_note"] or "").strip()
        or page.get("discipline_rule")
        or SECRET.search(text := wiki.dump(page))
        or _PRIVATE.search(text)
    ):
        return True
    pid = page["id"]
    threshold = cutoff.isoformat()
    return (
        db.execute(
            """SELECT 1 FROM wiki_page_hits WHERE page_id=? AND julianday(accessed_at)>=julianday(?)
           UNION ALL SELECT 1 FROM decision_echoes WHERE wiki_page_id=?
           UNION ALL SELECT 1 FROM wiki_links l JOIN wiki_pages w ON w.id=l.source_id
             WHERE l.target_id=? AND (l.relation='conflicts' OR julianday(w.updated_at) IS NULL
                OR julianday(w.updated_at)>=julianday(?))
           UNION ALL SELECT 1 FROM wiki_links WHERE source_id=? AND relation='conflicts'
           LIMIT 1""",
            (pid, threshold, pid, pid, threshold, pid),
        ).fetchone()
        is not None
    )


def _audit(db, now):
    cutoff = now.astimezone(UTC) - timedelta(days=COLD_DAYS)
    rows = {
        r["id"]: wiki.unpack(r)
        for r in db.execute("SELECT * FROM wiki_pages ORDER BY id")
    }
    names = storage.labels(db, False)
    graph = wiki_engine.mirror_links(db, rows)
    bytes_total, oversized, candidates = 0, [], []
    for page in rows.values():
        storage.check_stage_deadline()
        outgoing = graph[page["id"]]["outgoing"]
        incoming = graph[page["id"]]["incoming"]
        md = wiki_engine.render_page_markdown(
            page, names.get(page["space_slug"], ""), outgoing, incoming
        )
        size = len(md.encode("utf-8"))
        bytes_total += size
        if size > PAGE_BYTES:
            oversized.append({"page_id": page["id"], "bytes": size})
        updated = topics.activity_instant(page["updated_at"])
        if (
            updated is not None
            and updated < cutoff
            and not _protected(db, page, cutoff)
        ):
            candidates.append((updated, page))
    candidates.sort(key=lambda value: (value[0], value[1]["id"]))
    return {
        "documents": len(rows),
        "bytes": bytes_total,
        "oversized": len(oversized),
        "page_limit_bytes": PAGE_BYTES,
        "largest_oversized": sorted(
            oversized, key=lambda entry: (-entry["bytes"], entry["page_id"])
        )[:20],
        "cold_candidates": len(candidates),
        "cold_days": COLD_DAYS,
        "archived": 0,
        "rollback_sha": None,
    }, [page for _, page in candidates]


def maintain(now):
    """Audit before curation. Journal archive copies in SQLite and publish with the Wiki mirror."""
    root = storage.MEM / "wiki"
    with wiki.mirror_lock(), storage.database() as db:
        db.execute("BEGIN")
        expected = wiki.revision(db)
        audit, candidates = _audit(db, now)
        db.rollback()
        if not candidates:
            return audit
        if (
            fs_security.is_symlink_or_reparse(root)
            or fs_security.is_symlink_or_reparse(root / ".git")
            or fs_security.is_symlink_or_reparse(root / "archive")
        ):
            return audit
        if not wiki_engine.WikiGitRepo(root).available:
            return audit

        # Protect local mirror files marked private, including uncommitted edits.
        eligible = []
        for page in candidates:
            live = wiki.path(page)
            relative = archive_path(page["space_slug"], page["slug"])
            target = root / relative
            if (
                fs_security.is_symlink_or_reparse(live)
                or fs_security.is_symlink_or_reparse(live.parent)
                or fs_security.is_symlink_or_reparse(target.parent)
                or target.exists()
                or fs_security.is_symlink_or_reparse(target)
            ):
                continue
            original = None
            try:
                if live.exists():
                    if not live.is_file():
                        continue
                    original = live.read_bytes().decode("utf-8")
                    if SECRET.search(original) or _PRIVATE.search(original):
                        continue
            except (OSError, UnicodeError):
                continue
            eligible.append((page, live, original))
            if len(eligible) >= MAX_ARCHIVES:
                break
        if not eligible:
            return audit
        try:
            repo = wiki_engine.WikiGitRepo(root)
            if (
                root.exists()
                and any(root.iterdir())
                and not repo.snapshot("dreaming: preserve existing Wiki mirror")
            ):
                return audit
            snapshot = wiki._publish_revision(db, [("", "dreaming: pre-wiki-archive")])
        except (OSError, subprocess.SubprocessError):
            logger.warning("Wiki archive snapshot unavailable")
            return audit
        if not snapshot:
            return audit

        db.execute("BEGIN IMMEDIATE")
        if wiki.revision(db) != expected:
            return audit
        cutoff = now.astimezone(UTC) - timedelta(days=COLD_DAYS)
        for page, live, original in eligible:
            row = db.execute(
                "SELECT * FROM wiki_pages WHERE id=?", (page["id"],)
            ).fetchone()
            # User hits can arrive without changing the Wiki revision.
            if row is None or wiki.unpack(row) != page or _protected(db, page, cutoff):
                continue
            try:
                if (
                    not live.is_file()
                    or fs_security.is_symlink_or_reparse(live)
                    or fs_security.is_symlink_or_reparse(live.parent)
                ):
                    continue
                md = (
                    original
                    if original is not None
                    else live.read_bytes().decode("utf-8")
                )
            except (OSError, UnicodeError):
                continue
            if SECRET.search(md) or _PRIVATE.search(md):
                continue
            inserted = db.execute(
                "INSERT OR IGNORE INTO wiki_archives VALUES(?,?,?)",
                (page["space_slug"], page["slug"], md),
            ).rowcount
            if inserted:
                wiki.delete_wiki_page(db, page["id"], reexport=False)
                audit["archived"] += 1
        if audit["archived"]:
            audit["rollback_sha"] = snapshot
            wiki.export(db, f"dreaming: archived {audit['archived']} cold Wiki pages")
            dreaming_schedule.put(
                db,
                dreaming_schedule.LAST_WIKI_CURATION_KEY,
                {
                    "date": now.date().isoformat(),
                    "timestamp": wiki.now(),
                    "rollback_sha": snapshot,
                    "archived": audit["archived"],
                    "wiki_audit": audit,
                },
            )
            db.notify("wiki")
            db.notify("briefing")
        # We already hold the mirror lock, so consume the pending export here.
        entries, db.wiki_exports = db.wiki_exports, []
        db.commit()
        if entries:
            try:
                wiki._publish_revision(db, entries)
            except (OSError, subprocess.SubprocessError):
                logger.warning("Wiki archive mirror needs reconciliation")
        return audit


def read_vault_archives(root):
    """Archived Markdown belongs to the same snapshot as active Wiki files."""
    folder = root / "archive"
    if fs_security.is_symlink_or_reparse(folder):
        raise ValueError("Invalid Wiki archive symlink")
    items = []
    for path in sorted(folder.glob("*/*.md")):
        if (
            fs_security.is_symlink_or_reparse(path)
            or fs_security.is_symlink_or_reparse(path.parent)
            or not path.is_file()
        ):
            raise ValueError("Invalid Wiki archive entry")
        items.append((path.parent.name, path.stem, path.read_bytes().decode("utf-8")))
    return items
