"""Versioned plugin notifications, linked to the normal chat decision lifecycle."""

import asyncio
import json
import re
from datetime import UTC, datetime

from fastapi import HTTPException

from backend.agent import decisions
from backend.core import decision_state, i18n, storage
from backend.plugins.secrets import redact_data
from backend.safety.secret_detector import redact_secret_fields

_SUBMIT_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def is_plugin_attention_text(text: str | None) -> bool:
    return bool(
        text
        and "<plugin_attention " in text
        and text.rstrip().endswith("</plugin_attention>")
    )


def is_followup_record(content: str | None, system_record: bool) -> bool:
    return bool(system_record and is_plugin_attention_text(content))


def settle_pending_followups(db):
    """Recover pre-card reminders without resuming any of their model execution."""
    rows = db.execute(
        """SELECT id,content,system_record FROM messages
           WHERE system_record=1 AND steer_status IN ('queued','running')
             AND instr(content, '<plugin_attention ') > 0"""
    ).fetchall()
    db.executemany(
        "UPDATE messages SET steer_status='done' WHERE id=?",
        [(row["id"],) for row in rows if is_followup_record(row["content"], row["system_record"])],
    )


def display_cards(text: str) -> list[dict]:
    """Project stored followups (including legacy batches) onto safe display fields."""
    fallback = [dict(title="插件提醒", summary="无法读取提醒详情", receipts=[])]
    _, _, body = text.partition("<plugin_attention ")
    _, _, data = body.partition(">")
    try:
        items = json.loads(data.rstrip().removesuffix("</plugin_attention>"))
    except (ValueError, RecursionError):
        return fallback
    if not isinstance(items, list):
        return fallback
    cards = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title, summary = item.get("title"), item.get("summary")
        facts = item.get("facts")
        receipts = facts.get("receipts") if isinstance(facts, dict) else None
        card = dict(
            title=title if isinstance(title, str) and title else "插件提醒",
            summary=summary if isinstance(summary, str) else "",
            receipts=[r for r in receipts if isinstance(r, str) and r] if isinstance(receipts, list) else [],
        )
        # Only bounded display labels may cross from plugin facts into the card.
        if isinstance(facts, dict):
            for name, limit in (("source_label", 80), ("status_label", 40)):
                label = facts.get(name)
                if isinstance(label, str) and label.strip():
                    card[name] = " ".join(label.split())[:limit]
        link = item.get("deep_link")
        if isinstance(link, str) and re.fullmatch(r"#[a-zA-Z0-9][a-zA-Z0-9/_-]{0,127}", link):
            card["deep_link"] = link
        cards.append(card)
    return cards or fallback


def _submit_lock(plugin_id: str, item_key: str) -> asyncio.Lock:
    identity = (plugin_id, item_key)
    lock = _SUBMIT_LOCKS.get(identity)
    if lock is None:
        if len(_SUBMIT_LOCKS) > 512:
            for stale_key, stale_lock in list(_SUBMIT_LOCKS.items()):
                if not stale_lock.locked():
                    _SUBMIT_LOCKS.pop(stale_key, None)
        lock = _SUBMIT_LOCKS[identity] = asyncio.Lock()
    return lock


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS attention_items (
        plugin_id TEXT NOT NULL, item_key TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
        level TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL DEFAULT '{}',
        deep_link TEXT NOT NULL DEFAULT '', origin_message_id INTEGER, chat_message_id INTEGER,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT,
        PRIMARY KEY (plugin_id, item_key))""")
    db.execute("""CREATE INDEX IF NOT EXISTS attention_analysis_pending ON attention_items(updated_at)
                  WHERE level='analysis' AND status='open'""")

    db.execute("""CREATE TABLE IF NOT EXISTS event_context_sources (
        message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        plugin_id TEXT NOT NULL, refs_json TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS event_context_selections (
        subtask_id INTEGER PRIMARY KEY REFERENCES subtasks(id) ON DELETE CASCADE,
        reference TEXT NOT NULL)""")


def now():
    return datetime.now(UTC).isoformat()


def clean(value):
    return redact_data(redact_secret_fields(value))


def _close_card(db, mid, summary, stamp):
    row = db.execute("SELECT decision FROM messages WHERE id=?", (mid,)).fetchone()
    if row and row[0]:
        card = json.loads(row[0])
        if card["status"] == "pending":
            card.update(
                status="resolved",
                state_version=decision_state.decision_version(card) + 1,
                resolution=dict(
                    mode="external",
                    answers=[],
                    resolved_at=stamp,
                    reply_message_id=None,
                    summary=summary or "已在工作台中处理",
                ),
            )
            db.execute(
                "UPDATE messages SET decision=? WHERE id=?", (json.dumps(card), mid)
            )
            db.notify("message", mid)
            db.notify_decision(mid)


def digest_sections(db):
    """Compatibility projection for callers already looking at the live inbox."""
    from backend.plugins.digest_bus import AttentionDigestSource

    return AttentionDigestSource().sections(
        db, is_current_period=True, scope="daily", packages={}, pull_sections=(),
    )


class AttentionInbox:
    """Synchronous writes are safe from plugin worker threads. Timers belong to the host loop."""

    def __init__(self, plugin_id):
        self.plugin_id = plugin_id
        self.loop = asyncio.get_running_loop()
        self.pending = set()
        self.timer = None
        self.closed = False

    def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()
        self.pending.clear()

    def analyze(self, item_key: str, *, revision: int, title: str, summary: str,
                facts: dict | None = None, review_only: bool = False) -> bool:
        """Submit facts, never an instruction. Retried revisions are idempotent."""
        from backend.plugins import continuation, manager

        host = manager.host()
        package = host.get(self.plugin_id) if host else None
        instance = getattr(package, "instance", None)
        if (self.closed or not instance or not continuation.enabled(host, self.plugin_id)
                or instance.ctx.attention is not self or package.instance is not instance):
            return False
        if (not isinstance(item_key, str) or not 0 < len(item_key) <= 256
                or type(revision) is not int or revision < 1 or (facts is not None and not isinstance(facts, dict))):
            raise ValueError("无效的事件标识或内容")
        title, summary, facts = clean([title, summary, facts or {}])
        payload = {"facts": facts, "review_only": bool(review_only)}
        if not review_only and facts.get("review_context"):
            # Stamp the emitting code version here, not from facts or a later plugin installation.
            payload["fingerprint"] = package.fingerprint
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if not (isinstance(title, str) and title.strip() and len(title) <= 256
                and isinstance(summary, str) and len(summary) <= 2000 and len(encoded.encode()) <= 65536
                and clean(item_key) == item_key):
            raise ValueError("无效的事件内容或长度")
        stamp = now()
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT revision,status FROM attention_items WHERE plugin_id=? AND item_key=? AND level='analysis'",
                (self.plugin_id, "analysis:" + item_key),
            ).fetchone()
            if previous and revision <= previous["revision"]:
                return True
            if not previous or previous["status"] != "open":
                pending = db.execute("""SELECT count(*) FROM attention_items
                    WHERE plugin_id=? AND level='analysis' AND status='open'""", (self.plugin_id,)).fetchone()[0]
                # Claims retain their source even when a newer revision replaces the inbox row.
                recent = db.execute("""SELECT count(*) FROM turn_taint
                    WHERE created_at >= datetime('now','-1 hour') AND source=?""",
                    ("plugin:" + self.plugin_id,)).fetchone()[0]
                if pending >= 4 or pending + recent >= 12:
                    return False
            db.execute("""INSERT INTO attention_items(plugin_id,item_key,revision,level,title,summary,
                    payload_json,created_at,updated_at) VALUES(?,?,?,'analysis',?,?,?,?,?)
                ON CONFLICT(plugin_id,item_key) DO UPDATE SET revision=excluded.revision,
                    status='open',title=excluded.title,summary=excluded.summary,payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at,chat_message_id=NULL,resolved_at=NULL
                WHERE attention_items.level='analysis' AND attention_items.revision<excluded.revision""",
                (self.plugin_id, "analysis:" + item_key, revision, title, summary, encoded, stamp, stamp))
        return True

    def upsert(
        self,
        item_key,
        *,
        revision,
        level,
        title,
        summary="",
        deep_link="",
        origin_message_id=None,
        decision=None,
        facts=None,
    ):
        if self.closed:
            return False
        if (
            level not in ("badge", "digest", "followup", "decision")
            or type(revision) is not int
            or revision < 1
        ):
            raise ValueError("无效的提醒级别或版本")
        if not isinstance(item_key, str) or not item_key or clean(item_key) != item_key:
            raise ValueError("无效的提醒标识")
        title, summary, deep_link = clean([title, summary, deep_link])
        payload = clean(dict(facts=facts or {}, decision=decision))
        stamp = now()
        identity = (self.plugin_id, item_key)
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT * FROM attention_items WHERE plugin_id=? AND item_key=?",
                identity,
            ).fetchone()
            if old and old["revision"] >= revision:
                return False
            # Keep the latest revision for ordering, but notify only on meaningful changes.
            unchanged = (
                level == "followup" and old and old["status"] == "open"
                and old["level"] == level and old["title"] == title
                and old["summary"] == summary and old["deep_link"] == deep_link
                and json.loads(old["payload_json"]).get("facts") == payload["facts"]
            )
            mid = old["chat_message_id"] if old and old["status"] == "open" else None
            if level == "decision":
                card, _ = decisions.normalize_decision(
                    {
                        "title": title,
                        "allow_delegate": False,
                        **(payload["decision"] or {}),
                    },
                    allow_single_option=True,
                )
                card["attention_source"] = dict(
                    plugin_id=self.plugin_id,
                    item_key=item_key,
                    revision=revision,
                    deep_link=deep_link,
                )
                if mid:
                    previous = storage.fetch_turn(db, mid)
                    previous_card = (previous or {}).get("decision")
                    if previous_card:
                        card["card_id"] = previous_card.get("card_id") or f"legacy_{mid}"
                        card["state_version"] = decision_state.decision_version(previous_card) + 1
                encoded = json.dumps(card, ensure_ascii=False)
                if (
                    not mid
                    or not db.execute(
                        "UPDATE messages SET decision=?,reply=? WHERE id=?",
                        (encoded, summary or title, mid),
                    ).rowcount
                ):
                    mid = db.execute(
                        """INSERT INTO messages(content,reply,created_at,archived,system_record,decision)
                        VALUES('',?,?,0,1,?)""",
                        (summary or title, stamp, encoded),
                    ).lastrowid
                storage.sync_message_fts(db, mid)
                db.notify("message", mid)
                db.notify_decision(mid)
            elif mid:
                _close_card(db, mid, summary, stamp)
                mid = None
            db.execute(
                """INSERT INTO attention_items
                (plugin_id,item_key,revision,level,title,summary,payload_json,deep_link,
                 origin_message_id,chat_message_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(plugin_id,item_key) DO UPDATE SET
                  revision=excluded.revision,level=excluded.level,title=excluded.title,
                  summary=excluded.summary,payload_json=excluded.payload_json,deep_link=excluded.deep_link,
                  origin_message_id=excluded.origin_message_id,chat_message_id=excluded.chat_message_id,
                  status='open',updated_at=excluded.updated_at,resolved_at=NULL""",
                (
                    *identity,
                    revision,
                    level,
                    title,
                    summary,
                    json.dumps(payload, ensure_ascii=False),
                    deep_link,
                    origin_message_id,
                    mid,
                    stamp,
                    stamp,
                ),
            )
        if level == "followup" and not unchanged:
            self.loop.call_soon_threadsafe(self._schedule, item_key)
        return True

    def resolve(self, item_key, *, revision=None, summary=""):
        if self.closed:
            return False
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            stamp = now()
            row = db.execute(
                """UPDATE attention_items SET status='resolved',updated_at=?,resolved_at=?,
                revision=COALESCE(?,revision),summary=COALESCE(NULLIF(?,''),summary)
                WHERE plugin_id=? AND item_key=? AND status='open' AND revision<=COALESCE(?,revision)
                RETURNING chat_message_id""",
                (
                    stamp,
                    stamp,
                    revision,
                    clean(summary),
                    self.plugin_id,
                    item_key,
                    revision,
                ),
            ).fetchone()
            if row and row[0]:
                _close_card(db, row[0], clean(summary), stamp)
            return bool(row)

    def _schedule(self, key):
        if not self.closed:
            self.pending.add(key)
            if not self.timer:
                self.timer = self.loop.call_later(1.5, self.flush)

    def flush(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        keys, self.pending = self.pending, set()
        if self.closed or not keys:
            return
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            items = [
                dict(
                    title=r["title"],
                    summary=r["summary"],
                    deep_link=r["deep_link"],
                    facts=json.loads(r["payload_json"])["facts"],
                )
                for r in db.execute(
                    """SELECT * FROM attention_items WHERE plugin_id=?
                         AND status='open' AND level='followup'""",
                    (self.plugin_id,),
                )
                if r["item_key"] in keys
            ]
            if not items:
                return
            data = (
                json.dumps(clean(items), ensure_ascii=False)
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
            )
            content = f'<plugin_attention plugin="{self.plugin_id}">{data}</plugin_attention>'
            mid = db.execute(
                """INSERT INTO messages(content,reply,created_at,archived,system_record,steer_status)
                    VALUES(?,'',?,0,1,'done')""",
                (content, now()),
            ).lastrowid
            db.notify("message", mid)


async def submit(mid, card, mode, text, guard, client_id):
    """Do not hold the main database writer while calling a plugin."""
    from backend.plugins import manager

    source = card["attention_source"]
    key, revision = source["item_key"], source["revision"]
    async with _submit_lock(source["plugin_id"], key):
        with storage.database() as db:
            db.execute("BEGIN")
            turn = storage.fetch_turn(db, mid)
            current = (turn or {}).get("decision")
            if not current:
                raise HTTPException(404, "确认卡不存在")
            if decision_state.check_message(guard, turn, mode=mode if text is None else None):
                if text is None:
                    return turn
                ack_id = current["resolution"].get("reply_message_id")
                ack = (storage.fetch_turn(db, ack_id) if ack_id else None) or turn
                return dict(ack, resolved_decision_turn=turn, _decision_replay=True)
            row = db.execute(
                """SELECT 1 FROM attention_items WHERE plugin_id=? AND item_key=?
                         AND revision=? AND chat_message_id=? AND status='open' AND level='decision'""",
                (source["plugin_id"], key, revision, mid),
            ).fetchone()
        if not row or current.get("attention_source") != source:
            raise decision_state.conflict(decision_state.message_state(mid, current), turn, changed=True)

        host = manager.host()
        package = host.packages.get(source["plugin_id"]) if host else None
        if (
            not package
            or not package.enabled
            or not package.instance
            or not package.instance.ctx.attention
        ):
            raise HTTPException(409, "插件未启用，无法处理确认卡")
        resolution = clean(card.get("resolution") or {})
        answer = (resolution.get("answers") or [{}])[0]
        instance = package.instance

        async def resolve():
            return await instance.resolve_attention_decision(
                key,
                option_id=answer.get("option_id"),
                resolution_text=clean(
                    answer.get("custom_text") or resolution.get("summary", "")
                ),
                mode=mode,
                expected_revision=revision,
            )

        try:
            from backend.runtime import session_input

            choice = answer.get("custom_text") or answer.get("label")
            with session_input.incoming(package, {"choice": choice}, [key.rsplit(":", 1)[-1]],
                                        source="decision", reference=[key, revision, mid]):
                result = await host.perform(package, instance, resolve)
        except HTTPException as exc:
            raise HTTPException(exc.status_code, clean(exc.detail)) from None
        except manager.PluginError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        if result is False or isinstance(result, dict) and result.get("ok") is False:
            raise HTTPException(409, "插件未接受本次决定，请刷新后重试")
        feedback = result.get("feedback") if isinstance(result, dict) and result.get("ok") is True else None
        feedback = clean(feedback).strip()[:300] if isinstance(feedback, str) else ""
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            turn = storage.fetch_turn(db, mid)
            current = (turn or {}).get("decision")
            if not current:
                raise HTTPException(404, "确认卡不存在")
            if current.get("attention_source") != source:
                raise decision_state.conflict(decision_state.message_state(mid, current), turn, changed=True)
            stamp = now()
            db.execute(
                """UPDATE attention_items SET status='resolved',updated_at=?,resolved_at=?,
                       summary=COALESCE(NULLIF(?,''),summary)
                   WHERE plugin_id=? AND item_key=? AND revision=? AND status='open'""",
                (stamp, stamp, clean(resolution.get("summary", "")), package.id, key, revision),
            )
            # Link the acknowledgement in the same transaction as the final answer.
            if text is not None:
                ack = db.execute(
                    """INSERT INTO messages(content,reply,created_at,archived,reply_to)
                       VALUES(?, ?, ?,0,?)""",
                    (clean(text), feedback or i18n.ui_text(db, "chat.decision"), now(), mid),
                ).lastrowid
                storage.sync_message_fts(db, ack)
                if feedback:
                    storage.mark_turn_tainted(ack, "plugin:attention", db=db)
                resolution["reply_message_id"] = ack
            card = decision_state.set_resolution(
                current,
                resolution or dict(
                    mode=mode,
                    answers=[],
                    resolved_at=stamp,
                    reply_message_id=None,
                    summary="已关闭确认",
                ),
                guard,
                client_id,
            )
            db.execute(
                "UPDATE messages SET decision=? WHERE id=?",
                (json.dumps(card, ensure_ascii=False), mid),
            )
            db.notify("message", mid)
            db.notify_decision(mid)
            resolved = storage.fetch_turn(db, mid)
            if text is None:
                return resolved
            return dict(storage.fetch_turn(db, ack), resolved_decision_turn=resolved)
