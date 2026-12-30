"""SQLite owns Wiki state. A serialized post-commit publisher maintains its Markdown mirror."""

import hashlib
import json
import logging
import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from backend.core import file_lock, fs_security, storage
from backend.core.storage import database, labels, propose_memory, redirect, write
from backend.knowledge import space_discovery
from backend.knowledge.router import SECRET

api = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)
# Preserve the provenance of pages already filed by the retired capture feature.
WIKI_SOURCES = ("manual", "subtask", "turn", "offline", "echo_review", "drop")
# Only offline compilation infers a security identifier, and only in market context.
MARKET = re.compile("股票|持仓|股价|追高|追涨|回调|止损|满仓|财报|加仓|建仓|证券|估值")
SYMBOL = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z]{2,5}|[0-9]{6})(?![A-Za-z0-9])")


def market_symbol(text):
    match = SYMBOL.search(text) if MARKET.search(text) else None
    return match[0] if match else ""


IMPORTANT = re.compile(
    "长期决策|长期规则|个人原则|纪律|别追高|不追高|原则[：:]"
)


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @model_validator(mode="after")
    def safe(self):
        for v in self.model_dump().values():
            if isinstance(v, str) and (SECRET.search(v) or "\x00" in v):
                raise ValueError("请移除敏感信息或无效字符")
        return self


class SpacePatch(Body):
    name: str | None = Field(None, min_length=1, max_length=40)
    icon: str | None = Field(None, max_length=24)
    keywords: str | None = Field(None, max_length=1000)
    description: str | None = Field(None, max_length=500)
    sort_order: int | None = Field(None, ge=-1000000, le=1000000)
    archived: bool | None = None


class Space(SpacePatch):
    name: str = Field(min_length=1, max_length=40)
    slug: str | None = Field(None, pattern=r"^[a-z][a-z0-9_-]{0,47}$")


def require_space(db, slug, active=False):
    row = db.execute("SELECT * FROM spaces WHERE slug=?", (slug,)).fetchone()
    if not row or (active and row["archived"]):
        raise HTTPException(422, "空间不存在或已归档")
    return dict(row)


@api.get("/spaces")
def list_spaces(include_archived: bool = False):
    with database() as db:
        return [
            dict(r)
            for r in db.execute(
                """SELECT s.*,
        (SELECT count(*) FROM messages WHERE domain=s.slug AND archived=1) message_count,
        (SELECT count(*) FROM wiki_pages WHERE space_slug=s.slug) page_count,
        (SELECT count(*) FROM space_topics WHERE space_slug=s.slug AND status IN ('active','done')) topic_count
        FROM spaces s WHERE archived=0 OR ? ORDER BY sort_order,rowid""",
                (include_archived,),
            )
        ]


def update(db, table, key, value, patch):
    if patch:
        # Field names come exclusively from validated model fields.
        sql = ", ".join(f"{k}=?" for k in patch)
        db.execute(f"UPDATE {table} SET {sql} WHERE {key}=?", (*patch.values(), value))


def refresh(db, slug):
    if not storage.spaces(db):
        raise HTTPException(409, "至少保留一个活跃空间")
    propose_memory(db, slug)
    export(db, "空间更新 " + slug)
    return require_space(db, slug)


@api.post("/spaces")
def create_space(body: Space):
    slug = body.slug or "s-" + uuid4().hex[:10]
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        insert_space(db, slug, body)
        return refresh(db, slug)


def insert_space(db, slug, body):
    names = labels(db)
    if redirect(db, slug) != slug or slug in names or body.name in names.values():
        raise HTTPException(409, "空间名称或标识已使用")
    db.execute(
        "INSERT INTO spaces(slug,name,sort_order,created_at) VALUES(?,?,(SELECT max(sort_order)+1 FROM spaces),?)",
        (slug, body.name, now()),
    )
    update(
        db, "spaces", "slug", slug, body.model_dump(exclude_none=True, exclude={"slug"})
    )


@api.post("/spaces/suggest")
def suggest_spaces():
    return {"suggestions": space_discovery.suggest()}


def apply_space(db, suggestion):
    slug = suggestion.slug
    spaces = storage.spaces(db, False)
    if slug != space_discovery.slug_for(suggestion.name):
        raise HTTPException(422, "空间建议的标识无效")
    if space_discovery.duplicates(suggestion.name, suggestion.keywords, spaces):
        raise HTTPException(409, "已有相同或相近的空间")
    samples = space_discovery.recent_samples(
        db, spaces, ids=suggestion.matched_message_ids
    )
    matched = space_discovery.match(samples, suggestion.keywords)
    if len(matched) < 2 or any(
        not space_discovery.match(samples, [word]) for word in suggestion.keywords
    ):
        raise HTTPException(409, "匹配记录已变更，请重新归纳")
    insert_space(
        db,
        slug,
        Space(
            name=suggestion.name,
            keywords="，".join(suggestion.keywords),
            description=suggestion.reason,
        ),
    )
    db.executemany(
        "UPDATE messages SET domain=?, archived=1 WHERE id=? AND coalesce(domain_locked,0)=0",
        [(slug, mid) for mid in matched],
    )
    db.executemany(
        """UPDATE messages SET domain=? WHERE NOT filed AND coalesce(domain_locked,0)=0 AND domain IS ?
        AND id IN (SELECT result_message_id FROM subtasks WHERE message_id=?)""",
        [(slug, samples[mid][0], mid) for mid in matched],
    )
    for mid in matched:
        db.notify("message", mid)
    for domain in {samples[mid][0] for mid in matched} & labels(db).keys():
        propose_memory(db, domain)
    propose_memory(db, slug)
    db.notify("briefing")
    export(db, f"采纳空间建议 {slug} · {len(matched)} 条记录")
    return {
        "space": require_space(db, slug),
        "matched_message_ids": matched,
        "count": len(matched),
    }


@api.post("/spaces/apply")
def apply_space_suggestion(body: space_discovery.Suggestion):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        return apply_space(db, body)


@api.patch("/spaces/{slug}")
def patch_space(slug: str, body: SpacePatch):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        require_space(db, slug)
        if body.name and any(
            n == body.name and k != slug for k, n in labels(db).items()
        ):
            raise HTTPException(409, "空间名称已使用")
        update(db, "spaces", "slug", slug, body.model_dump(exclude_none=True))
        return refresh(db, slug)


@api.delete("/spaces/{slug}")
def delete_space(slug: str, merge_into: str | None = None):
    if not merge_into:
        return patch_space(slug, SpacePatch(archived=True))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        require_space(db, slug)
        require_space(db, merge_into, True)
        if slug == merge_into:
            raise HTTPException(422, "请选择其他空间")
        # Typed business rows remain attached to their original message IDs.
        for topic in db.execute(
            "SELECT id,slug FROM space_topics WHERE space_slug=?", (slug,)
        ).fetchall():
            key = topic["slug"]
            while db.execute(
                "SELECT 1 FROM space_topics WHERE space_slug=? AND slug=?",
                (merge_into, key),
            ).fetchone():
                key += f"-{topic['id']}"
            db.execute(
                "UPDATE space_topics SET space_slug=?,slug=? WHERE id=?",
                (merge_into, key, topic["id"]),
            )
        db.notify("topics")
        db.execute("UPDATE messages SET domain=? WHERE domain=?", (merge_into, slug))
        db.execute(
            "UPDATE decision_echoes SET space_slug=? WHERE space_slug=?",
            (merge_into, slug),
        )
        old = list(db.execute("SELECT * FROM wiki_pages WHERE space_slug=?", (slug,)))
        for p in old:
            key = p["slug"]
            while db.execute(
                "SELECT 1 FROM wiki_pages WHERE space_slug=? AND slug=?",
                (merge_into, key),
            ).fetchone():
                key += f"-{p['id']}"
            db.execute(
                "UPDATE wiki_pages SET space_slug=?,slug=? WHERE id=?",
                (merge_into, key, p["id"]),
            )
        db.execute(
            "UPDATE space_redirects SET target=? WHERE target=?", (merge_into, slug)
        )
        db.execute("INSERT INTO space_redirects VALUES(?,?)", (slug, merge_into))
        db.execute("DELETE FROM spaces WHERE slug=?", (slug,))
        result = refresh(db, merge_into)
        for p in old:
            path(p).unlink(missing_ok=True)
        name = storage.filename(slug)
        (storage.MEM / "topics" / f"{name}.md").unlink(missing_ok=True)
        for f in (storage.MEM / "archive").glob(f"{name}-*.md"):
            if f.stem[len(name) + 1 :].isdigit():
                f.unlink()
        return result


def source_path(value, default="memory/raw"):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        return ""
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or any(part.startswith(".") for part in path.parts):
        return ""
    if path.parts[0] not in ("reports", "memory"):
        if len(path.parts) == 1 and re.fullmatch(r"subtask-\d+-attempt-\d+-report\.md", path.name):
            default = "reports"
        path = PurePosixPath(default) / path
    if (path.is_relative_to("reports") or path.is_relative_to("memory/raw")) and path.suffix:
        return path.as_posix()
    return ""


def normalize_sources(sources, raw_refs):
    result = {}
    for item in [*sources, *({"path": ref} for ref in raw_refs)]:
        if not isinstance(item, dict):
            continue
        path = source_path(item.get("path"))
        mid = item.get("message_id")
        if path:
            name = PurePosixPath(path).name
            match = re.match(r"(\d+)-", name) if path.startswith("memory/raw/") else None
            mid = mid or (int(match[1]) if match else None)
            kind = "subtask_report" if path.startswith("reports/") else "raw_note"
            normalized = {"kind": kind, "label": name, **item, "path": path}
            key = path
        elif type(mid) is int and mid > 0:
            normalized = {"kind": "message", "label": f"原对话 #{mid}", **item}
            normalized.pop("path", None)
            key = ("message", mid)
        else:
            continue
        if mid:
            normalized["message_id"] = mid
        result.setdefault(key, normalized)
    return list(result.values())


def legacy_refs(sources):
    return [
        source["path"].removeprefix("memory/raw/")
        for source in sources if source.get("path")
    ]


def timeline_text(entry):
    return entry.get("delta") or entry.get("text") or ""



def page_entities(page):
    """Read structured entities first, falling back to metadata on legacy pages."""
    entities = [
        entity for entity in json.loads(page.get("entities_json") or "[]")
        if isinstance(entity, str) and entity.strip()
    ]
    if entities:
        return entities
    timeline = page.get("timeline")
    if timeline is None:
        timeline = json.loads(page.get("timeline_json") or "[]")
    return list(dict.fromkeys(
        entity for entry in timeline if isinstance(entry, dict)
        for entity in (entry.get("entities") or []) if isinstance(entity, str) and entity.strip()
    ))


def unpack(row):
    if not row:
        raise HTTPException(404, "Wiki 页面不存在")
    p = dict(row)
    for k in ("links", "timeline", "raw_refs", "sources"):
        p[k] = json.loads(p.get(k + "_json") or "[]")
    p["sources"] = normalize_sources(p["sources"], p["raw_refs"])
    p["entities"] = page_entities(p)
    p["source"] = p.get("source") if p.get("source") in WIKI_SOURCES else "manual"
    p["pinned"] = int(bool(p.get("pinned", 0)))
    return p


def page(db, pid):
    from backend.knowledge import wiki_engine

    item = unpack(db.execute("SELECT * FROM wiki_pages WHERE id=?", (pid,)).fetchone())
    graph = wiki_engine.neighbors(db, pid)
    item["links"] = graph["outgoing"]
    item["backlinks"] = graph["incoming"]
    item["guardian_fingerprint"] = guardian_fingerprint(item["discipline_rule"], item["conflict_note"])
    return item


@api.get("/wiki/snapshots")
def list_snapshots(limit: int = 20):
    from backend.knowledge import wiki_engine

    return {"snapshots": wiki_engine.WikiGitRepo().snapshots(limit=limit)}


class RollbackBody(Body):
    sha: str = Field(min_length=7, max_length=40)


@api.post("/wiki/rollback")
def rollback_wiki(body: RollbackBody):
    from backend.knowledge import wiki_engine

    with mirror_lock(), database() as db:
        expected = revision(db)
        repo = wiki_engine.WikiGitRepo()
        try:
            previous_head = repo.prepare_rollback(body.sha)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:
            logger.exception("无法为 Wiki 回滚至 %s 准备恢复快照", body.sha)
            raise HTTPException(500, "无法保存 Wiki 回滚前的快照，请检查本地 Wiki 仓库后重试。") from exc
        try:
            target, restored, archives = repo.stage_rollback(db, body.sha)
            db.execute("BEGIN IMMEDIATE")
            if expected != revision(db):
                raise HTTPException(409, "Wiki 已更新，请重试")
            # Preserve deletion intent if the process exits after commit but
            # before checkout. The publisher excludes all surviving paths.
            db.execute("INSERT OR IGNORE INTO wiki_mirror_deletes SELECT space_slug,slug FROM wiki_pages")
            count = wiki_engine.restore_db_from_vault(db, restored)
            db.execute("DELETE FROM wiki_archives")
            db.executemany("INSERT INTO wiki_archives VALUES(?,?,?)", archives)
            export(db, "同步 Wiki 回滚镜像")
            db.commit()
        except HTTPException:
            raise
        except Exception as exc:
            db.rollback()
            logger.exception("Wiki 回滚失败，保留快照 %s", previous_head)
            raise HTTPException(500, f"Wiki 回滚失败，已恢复至操作前的快照 {previous_head}。") from exc
        entries, db.wiki_exports = db.wiki_exports, []
        try:
            repo.rollback(target)
            new_head = _publish_revision(db, entries)
            if not new_head:
                raise RuntimeError("snapshot unavailable")
        except Exception as exc:
            logger.exception("Wiki 数据已恢复，镜像需要对账，恢复前快照 %s", previous_head)
            raise HTTPException(500, "Wiki 数据已恢复，镜像仍待对账，请重试导出。") from exc
    from backend.core import events as _events
    _events.publish("briefing")
    return {"rolled_back_to": body.sha, "head": new_head, "pages": count}


@api.get("/wiki")
def pages(space: str | None = None, q: str = ""):
    from backend.knowledge import wiki_engine

    with database() as db:
        rows = wiki_engine.search_wiki(
            db,
            q,
            space=space,
            limit=200,
            expand_links=bool((q or "").strip()),
        )
        return [unpack(r) for r in rows]


def search_cards(space, query):
    from backend.knowledge import wiki_engine

    with database() as db:
        rows = wiki_engine.search_wiki(db, query, space=space, limit=6, expand_links=bool(query))
        cards = []
        for row in rows:
            p = unpack(row)
            card = {
                "id": p["id"], "title": p["title"], "space_slug": p["space_slug"],
                "page_type": p["page_type"], "as_of": p["as_of"],
                "summary": (p["summary"] or "")[:180],
                "entities": p["entities"][:8],
                "discipline_rule": (p["discipline_rule"] or "")[:120],
                "body_chars": len(p["conclusions"] or ""), "sources_count": len(p["sources"]),
            }
            # Fit the best-ranked cards first, measured in UTF-8 bytes.
            while len(dump([*cards, card]).encode()) >= 2000:
                if card["entities"]:
                    card["entities"].pop()
                elif len(card["discipline_rule"]) > 24:
                    card["discipline_rule"] = card["discipline_rule"][:24]
                elif len(card["summary"]) > 48:
                    card["summary"] = card["summary"][:48]
                else:
                    return cards
            cards.append(card)
        return cards


@api.get("/wiki/lint")
def lint_pages():
    from backend.knowledge import wiki_engine

    with database() as db:
        db.execute("BEGIN")
        return {"issues": wiki_engine.wiki_structural_lint(db, date.today())}


@api.get("/wiki/graph")
def wiki_graph(space: str | None = None):
    from backend.knowledge import wiki_engine

    with database() as db:
        return wiki_engine.build_wiki_graph(db, space=space or None)


def _historical_page(db, page_id, as_of):
    import subprocess

    from backend.knowledge import wiki_engine

    current = db.execute("SELECT * FROM wiki_pages WHERE id=?", (page_id,)).fetchone()
    repo = wiki_engine.WikiGitRepo()
    missing = {"found": False, "historical": True, "requested_as_of": as_of}
    try:
        commit = repo.resolve_commit_as_of(as_of)
        if not repo.available:
            return {**missing, "reason": "git_unavailable"}
        if not commit:
            kind, _ = wiki_engine._as_of_query(as_of)
            if kind == "sha":
                return {**missing, "reason": "snapshot_not_found"}
            return {**missing, "reason": "no_snapshot_before", "earliest_snapshot_date": repo.earliest_snapshot_date()}
        old = repo.read_page_at_commit(commit["sha"], page_id=page_id,
                                       space_slug=current["space_slug"] if current else None,
                                       slug=current["slug"] if current else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, subprocess.TimeoutExpired):
        return {**missing, "reason": "git_unavailable"}
    if old is None:
        return {**missing, "reason": "page_not_in_snapshot", "resolved_sha": commit["sha"]}
    old.update(found=True, historical=True, requested_as_of=as_of, resolved_sha=commit["sha"],
               snapshot_sha=commit["sha"][:12], snapshot_date=commit["date"], snapshot_message=commit["message"])
    if current:
        old["diff_from_current"] = {
            "body_char_delta": len(old["conclusions"]) - len(current["conclusions"] or ""),
            "timeline_delta": len(old["timeline"]) - len(json.loads(current["timeline_json"] or "[]")),
            "current_updated_at": current["updated_at"],
        }
    return old


@api.get("/wiki/{page_id}")
def read_page(page_id: int, as_of: str | None = None):
    with database() as db:
        if as_of is not None:
            return _historical_page(db, page_id, as_of)
        db.execute("BEGIN IMMEDIATE")
        item = page(db, page_id)
        record_hit(db, page_id)
        return item


def record_hit(db, page_id):
    db.execute("""INSERT INTO wiki_page_hits(page_id,accessed_at)
        SELECT id,? FROM wiki_pages WHERE id=?
        ON CONFLICT(page_id) DO UPDATE SET accessed_at=excluded.accessed_at
        WHERE julianday(excluded.accessed_at)>julianday(wiki_page_hits.accessed_at)""",
        (now(), page_id))


@api.get("/wiki/{page_id}/history")
def read_page_history(page_id: int, limit: int = 20):
    from backend.knowledge.wiki_engine import WikiGitRepo

    with database() as db:
        current = db.execute("SELECT space_slug,slug FROM wiki_pages WHERE id=?", (page_id,)).fetchone()
    if not current:
        raise HTTPException(404, "Wiki 页面不存在")
    return {"page_id": page_id, "snapshots": WikiGitRepo().page_history(*current, limit=limit)}


@api.post("/wiki/{page_id}/restore")
def restore_page(page_id: int, body: RollbackBody):
    from backend.knowledge import wiki_engine

    if not wiki_engine._SHA_RE.fullmatch(body.sha.lower()):
        raise HTTPException(400, "无效的快照版本编号")
    with database() as db, mirror_lock():
        expected = revision(db)
        page(db, page_id)  # Only restore an existing page, never claim a deleted ID.
        old = _historical_page(db, page_id, body.sha)
        if not old.get("found"):
            raise HTTPException(404, "该历史快照中没有此页")
        if not wiki_engine.WikiGitRepo().snapshot(f"恢复专页 #{page_id} 前"):
            raise HTTPException(409, "无法保存恢复前的 Wiki 快照")
        db.execute("BEGIN IMMEDIATE")
        if expected != revision(db):
            raise HTTPException(409, "Wiki 已更新，请重试")
        # Keep the current identity and location so other pages' links remain valid.
        patch = {key: old[key] for key in (
            "title", "summary", "conclusions", "discipline_rule", "conflict_note", "source", "pinned",
            "schema_version", "page_type", "as_of", "review_after", "edit_lock",
        )}
        for key in ("raw_refs", "entities", "sources"):
            patch[key + "_json"] = dump(old[key])
        stamp = now()
        patch.update(updated_at=stamp, content_hash=digest(old["conclusions"]),
                     timeline_json=dump([*old["timeline"], {"at": stamp, "kind": "edit", "delta": "恢复专页历史版本"}]))
        update(db, "wiki_pages", "id", page_id, patch)
        db.execute("DELETE FROM wiki_links WHERE source_id=?", (page_id,))
        ids = {r[0] for r in db.execute("SELECT id FROM wiki_pages")}
        for link in old["relations"]:
            if (isinstance(link, dict) and type(link.get("id")) is int and link["id"] in ids
                    and link["id"] != page_id and (relation := wiki_engine.normalize_relation(link.get("relation")))):
                db.execute("INSERT OR IGNORE INTO wiki_links(source_id,target_id,kind,relation,relation_label) VALUES(?,?,?,?,?)",
                           (page_id, link["id"], "relation", relation, wiki_engine.relation_label(relation)))
        export(db, f"恢复专页 #{page_id} 至 {old['snapshot_sha']}", after_commit=True)
        return page(db, page_id)



def read_for_tool(page_id, *, level="full", as_of=None, max_chars=6000, include_timeline=None):
    from backend.knowledge.wiki_engine import extract_markdown_outline
    from backend.safety.secret_detector import redact_secrets

    if level not in ("outline", "full", "trace"):
        raise ValueError("level 必须为 outline、full 或 trace")
    if type(page_id) is not int or page_id <= 0:
        raise ValueError("page_id 必须为正整数")
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars 必须为正整数")
    with database() as db:
        if as_of is None:
            db.execute("BEGIN IMMEDIATE")
        item = page(db, page_id) if as_of is None else _historical_page(db, page_id, as_of)
        if item.get("found") is False:
            return item
        if as_of is None:
            record_hit(db, page_id)
        for field in ("timeline", "sources", "entities", "links", "raw_refs"):
            item.pop(f"{field}_json", None)
        body = item.get("conclusions") or ""
        timeline_count = len(item["timeline"])
        hint = {"page_id": page_id, "max_chars": max(1, len(body)), "include_timeline": True}
        if level != "full":
            hint["level"] = "full"
        if as_of is not None:
            hint["as_of"] = item["resolved_sha"]
        if level == "outline":
            keys = ("id", "title", "space_slug", "slug", "as_of", "updated_at", "summary", "discipline_rule",
                    "conflict_note", "entities", "historical", "requested_as_of", "resolved_sha", "snapshot_sha",
                    "snapshot_date", "snapshot_message", "diff_from_current", "found")
            return {**{k: item[k] for k in keys if k in item}, "level": level,
                    "outline": extract_markdown_outline(body), "body_chars": len(body), "body_truncated": bool(body),
                    "timeline_count": timeline_count, "timeline_omitted": True, "timeline_truncated": bool(timeline_count),
                    **{k + "_count": len(item.get(k, ())) for k in ("sources", "links", "backlinks")},
                    "complete": False, "read_full_hint": hint}
        if include_timeline is False:
            item.pop("timeline", None)
        elif include_timeline is not True:
            item["timeline"] = item["timeline"][-(10 if level == "trace" else 5):]
        if level == "trace":
            item["level"] = level
            item.pop("conclusions", None)
            for source in item["sources"]:
                source.pop("user_excerpt", None)
                mid = source.get("message_id")
                if type(mid) is int and mid > 0:
                    original = next(storage.iter_trusted_user_utterances(db, message_id=mid), None)
                    if original:
                        source.update(created_at=original["created_at"], user_excerpt=redact_secrets(original["content"])[:240])
        else:
            item["conclusions"] = body[:max_chars]
        item["body_chars"] = len(body)
        item["body_truncated"] = bool(body) if level == "trace" else len(body) > max_chars
        item["timeline_count"] = timeline_count
        item["timeline_omitted"] = include_timeline is False
        item["timeline_truncated"] = len(item.get("timeline", ())) < timeline_count
        item["complete"] = level == "full" and not (item["body_truncated"] or item["timeline_truncated"])
        if not item["complete"]:
            item["read_full_hint"] = hint
        return item

def path(p):
    return storage.MEM / "wiki" / p["space_slug"] / (p["slug"] + ".md")


def terms(text):
    words = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}|\d{6}", text.casefold()))
    for chunk in re.findall("[一-龥]+", text):
        words.update(chunk[i : i + 3] for i in range(len(chunk) - 2))
        if len(chunk) == 2:
            words.add(chunk)
    return words - {
        "不要追",
        "别追高",
        "不追高",
        "会议纪",
        "议纪要",
        "项目进",
        "目进展",
        "截止日",
        "止日期",
        "项目",
        "工作",
        "回调",
        "结论",
        "要点",
        "今天",
        "提醒",
        "复盘",
        "预期",
        "实际",
        "个人",
        "结果",
    }


@contextmanager
def mirror_lock():
    # Cross-process lock. Never wait for this lock while holding a DB writer.
    with (storage.MEM / ".wiki-mirror.lock").open("a") as lock, file_lock.locked_fd(lock.fileno()):
        yield


def revision(db):
    return db.execute("SELECT coalesce(max(revision),0) FROM wiki_mirror_revisions").fetchone()[0]


def reconcile_mirror(db, entries=()):
    with mirror_lock():
        return _publish_revision(db, entries or [("", "Wiki mirror reconciliation")])


def _publish_revision(db, entries):
    # Pin a WAL reader only. Writers can continue while Git is running.
    db.execute("BEGIN")
    try:
        rev = revision(db)
        deleted = list(db.execute("SELECT space_slug,slug FROM wiki_mirror_deletes"))
        sha = publish_mirror(db, entries, deleted=deleted)
    finally:
        db.rollback()
    if sha and rev:
        db.execute("UPDATE wiki_mirror_revisions SET state='published',git_sha=? WHERE revision=?", (sha, rev))
        db.execute("UPDATE wiki_mirror_revisions SET state='superseded' WHERE revision<? AND state='pending'", (rev,))
        if revision(db) == rev:
            db.execute("DELETE FROM wiki_mirror_deletes")
        db.commit()
    return sha


def export(db, event=None, *, after_commit=True, before=""):
    """Sync DB indexes now; all mirror I/O is post-commit, including legacy callers."""
    from backend.knowledge import wiki_engine

    all_pages = {
        r["id"]: unpack(r) for r in db.execute("SELECT * FROM wiki_pages ORDER BY id")
    }
    graph = wiki_engine.sync_graph_and_fts(db, all_pages)

    for pid, p in all_pages.items():
        links = graph[pid]["outgoing"]
        if links != p["links"]:
            db.execute("UPDATE wiki_pages SET links_json=? WHERE id=?", (dump(links), pid))
    if event or all_pages or revision(db):
        db.execute("INSERT INTO wiki_mirror_revisions(created_at) VALUES(?)", (now(),))
    db.wiki_exports.append((before, event or ""))


def publish_mirror(db, entries, *, deleted=()):
    from backend.knowledge import wiki_archive, wiki_engine

    root = storage.MEM / "wiki"
    repo = wiki_engine.WikiGitRepo(root)
    # Capture any uncommitted mirror changes before overwriting the previous version.
    if before := next((before for before, _ in entries if before), ""):
        repo.snapshot(before)
    all_pages = {r["id"]: unpack(r) for r in db.execute("SELECT * FROM wiki_pages ORDER BY id")}
    graph = wiki_engine.mirror_links(db, all_pages)
    # Publish the archive copy before removing the matching live file.
    for archived in db.execute("SELECT * FROM wiki_archives ORDER BY space_slug,slug"):
        target = root / wiki_archive.archive_path(archived["space_slug"], archived["slug"])
        if any(fs_security.is_symlink_or_reparse(p) for p in (root, root / "archive", target.parent, target)):
            raise ValueError("Wiki archive path contains a symlink")
        target.parent.mkdir(parents=True, exist_ok=True)
        write(target, archived["markdown"])
    live = {path(p) for p in all_pages.values()}
    for row in deleted:
        if path(row) not in live:
            path(row).unlink(missing_ok=True)
    by_space = defaultdict(list)
    for p in all_pages.values():
        by_space[p["space_slug"]].append(p)
    index = ["# Wiki"]
    for space, name in labels(db).items():
        index.append("\n## " + name)
        for p in by_space[space]:
            outgoing = graph[p["id"]]["outgoing"]
            incoming = graph[p["id"]]["incoming"]
            index.append(f"- [[{space}/{p['slug']}|{p['title']}]]")
            md = wiki_engine.render_page_markdown(p, name, outgoing, incoming)
            (root / space).mkdir(parents=True, exist_ok=True)
            write(path(p), md)

    write(root / "index.md", "\n".join(index) + "\n")
    wiki_engine.export_notes_index(db)
    if entries := [(before, event) for before, event in entries if event]:
        log = root / "log.md"
        old = log.read_text(encoding="utf8") if log.exists() else "# Wiki Log\n\n"
        write(log, old + "".join(f"- {now()} · {event}\n" for _, event in entries))
        sha = repo.snapshot(entries[-1][1])
        if not sha and repo.available:
            logger.warning("无法保存 Wiki 镜像快照，等待下次对账")
        return sha
    if repo.available and (all_pages or (root / ".git").exists()):
        return repo.snapshot("Wiki mirror reconciliation")


def contrary(old, text):
    positive = re.sub(
        r"(?:不要|别|不|禁止|避免|不能)(?:再)?(?:追高|追涨|满仓|买入|加仓)", "", text
    )
    return bool(
        (
            re.search(
                "不追|别追|不要追|禁止追|回调|看空|不买|不再|不满仓|等跌|止损", old
            )
            and re.search("追高|追涨|满仓|冲动买|买入|加仓|看多|梭哈|直接买", positive)
        )
        or ("看多" in old and "看空" in text)
        or ("不加班" in old and re.search("通宵|熬夜|要加班", text))
        or any(
            w in positive and not re.search(r"(?:禁止|不要|不得|不再|别|不)" + w, text)
            for w in re.findall(r"(?:禁止|不要|不得|不再|别)([一-龥]{2,5})", old)
        )
    )


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def guardian_fingerprint(rule, note):
    return digest(dump([" ".join((v or "").split()) for v in (rule, note)]))


def active_conflict(db, pid, rule, note):
    """Only newly detected, unconfirmed conflicts belong on the live page."""
    note = (note or "").strip()
    if note and pid and db.execute(
        """SELECT 1 FROM wiki_guardian_state WHERE page_id=? AND fingerprint=?
           AND confirmed_at IS NOT NULL""", (pid, guardian_fingerprint(rule, note)),
    ).fetchone():
        return ""
    return note


def heading(text):
    symbol = market_symbol(text)
    if symbol:
        return symbol
    return (
        re.split(
            r"[，。！？：:、\n,]|会议纪要|项目进展", text.strip("# *"), maxsplit=1
        )[0][:32].strip()
        or text[:24]
    )


class Compile(Body):
    message_id: int | None = Field(None, gt=0)
    space_slug: str | None = None
    title: str = Field("", max_length=160)
    content: str = Field("", max_length=100000)
    role: str = Field("assistant", pattern="^(user|assistant)$")
    summary: str = Field("", max_length=180)
    conclusions: str = Field("", max_length=100000)
    wiki_page_id: int | None = None


def compile_to_wiki(
    db, content="", space_slug=None, title="", message_id=None, role="assistant",
    wiki_page_id=None, *, summary="", conclusions="", offline=False, source=None,
):
    """Compatibility entry point for callers supplying a local compilation."""
    from backend.knowledge.wiki_pipeline import WikiIngestRequest, ingest_to_wiki

    return ingest_to_wiki(db, WikiIngestRequest(
        kind=source or ("offline" if offline else "manual"), space_slug=space_slug,
        title=title, content=content, message_id=message_id, role=role,
        wiki_page_id=wiki_page_id, summary=summary, conclusions=conclusions,
        use_model=False, require_offline_intent=False,
    ))


@api.post("/wiki/compile")
def compile_page(body: Compile):
    from backend.knowledge.wiki_pipeline import WikiIngestRequest, ingest_to_wiki

    with database() as db:
        return ingest_to_wiki(db, WikiIngestRequest(kind="manual", **body.model_dump()))


class Edit(Body):
    expected: dict[str, Annotated[str, StringConstraints(strip_whitespace=False)] | bool] | None = None
    title: str | None = Field(None, min_length=1, max_length=160)
    summary: str | None = None
    conclusions: str | None = None
    discipline_rule: str | None = None
    conflict_note: str | None = None
    pinned: bool | None = None
    as_of: str | None = Field(None, max_length=40)
    review_after: str | None = None

    @model_validator(mode="after")
    def review_date(self):
        if self.review_after:
            self.review_after = date.fromisoformat(self.review_after).isoformat()
        return self


class ResolveConflict(Body):
    mute_rule: bool = False
    fingerprint: str = Field(pattern=r"^[0-9a-f]{16}$")


@api.post("/wiki/{page_id}/resolve-conflict")
def resolve_conflict(page_id: int, body: ResolveConflict):
    from backend.core import i18n

    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = page(db, page_id)
        if current["guardian_fingerprint"] != body.fingerprint:
            if db.execute("""SELECT 1 FROM wiki_guardian_state WHERE page_id=? AND fingerprint=?
                             AND confirmed_at IS NOT NULL""", (page_id, body.fingerprint)).fetchone():
                return current
            raise HTTPException(409, "The page changed. Review the latest version." if i18n.ui_locale(db) == "en"
                                else "专页已更新，请核对最新内容。")
        fingerprints = {body.fingerprint}
        if body.mute_rule and current["discipline_rule"]:
            # Clearing the note changes the composite fingerprint. Keep the explicit
            # rule opt-out, but never mute a rule just because its note was reviewed.
            fingerprints.add(guardian_fingerprint(current["discipline_rule"], ""))
        db.executemany(
            """INSERT INTO wiki_guardian_state(page_id,fingerprint,confirmed_at)
               VALUES(?,?,unixepoch()) ON CONFLICT(page_id,fingerprint) DO UPDATE SET
               confirmed_at=coalesce(confirmed_at,excluded.confirmed_at)""",
            [(page_id, value) for value in fingerprints],
        )
        if current["conflict_note"]:
            # Acknowledgement is not a body edit, including for already protected pages.
            update(db, "wiki_pages", "id", page_id, {"conflict_note": "", "updated_at": now()})
            export(db, f"核对 #{page_id}")
        for row in db.execute("""UPDATE messages SET guardian=NULL WHERE guardian IS NOT NULL
                AND CASE WHEN json_valid(guardian) THEN json_extract(guardian,'$.wiki_page_id')=? END
                RETURNING id""", (page_id,)):
            db.notify("message", row[0])
        db.notify("wiki", page_id)
        db.notify("briefing")
        return page(db, page_id)


@api.put("/wiki/{page_id}")
def edit_page(page_id: int, body: Edit):
    from backend.knowledge.wiki_engine import _demote_headings

    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        old = page(db, page_id)
        patch = body.model_dump(exclude={"expected"}, exclude_none=True, mode="json")
        patch = {key: value for key, value in patch.items() if old[key] != value}
        if body.expected is not None and any(
            body.expected.get(key) != (old[key] if old[key] is not None else "")
            for key in patch
        ):
            raise HTTPException(
                409, "本次修改的字段已被其他更新更改。请在新标签页打开最新专页，再合并草稿。"
            )
        if not patch:
            return old
        if "pinned" in patch:
            patch["pinned"] = int(patch["pinned"])
        if patch.keys() - {"pinned"}:
            patch["source"] = "manual"
            patch["edit_lock"] = "manual_body"
        if "conclusions" in patch:
            patch["conclusions"] = _demote_headings(patch["conclusions"])
            patch["content_hash"] = digest(patch["conclusions"])
        stamp = now()
        if "edit_lock" in patch:
            patch["timeline_json"] = dump([
                *old["timeline"], {"at": stamp, "kind": "edit", "delta": "手工修订专页"},
            ])
        update(db, "wiki_pages", "id", page_id, dict(patch, updated_at=stamp))
        export(db, f"修订 #{page_id}")
        return page(db, page_id)


def move_page(page_id: int, space_slug: str, *, expected_space: str | None = None):
    """Move one stable page ID through the standard Wiki index/mirror transaction."""
    from backend.knowledge import wiki_engine

    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        old = page(db, page_id)
        require_space(db, space_slug, active=True)
        if old["space_slug"] == space_slug:
            return old
        if expected_space is not None and old["space_slug"] != expected_space:
            raise HTTPException(409, "专页已移动，请重新核对当前空间")
        if db.execute("SELECT 1 FROM wiki_pages WHERE space_slug=? AND slug=?", (space_slug, old["slug"])).fetchone():
            raise HTTPException(409, "目标空间已有同名路径")
        update(db, "wiki_pages", "id", page_id, {"space_slug": space_slug, "updated_at": now()})
        moved = dict(old, space_slug=space_slug)
        wiki_engine.redirect_wikilinks(db, old, moved, qualified_only=True)
        db.execute("UPDATE decision_echoes SET space_slug=? WHERE wiki_page_id=?", (space_slug, page_id))
        db.execute("INSERT OR IGNORE INTO wiki_mirror_deletes VALUES(?,?)", (old["space_slug"], old["slug"]))
        export(db, f"移动 Wiki #{page_id} → {space_slug}")
        db.notify("wiki", page_id)
        db.notify("briefing")
        return page(db, page_id)


def delete_wiki_page(db, page_id: int, *, event: str | None = None, reexport: bool = True):
    """Delete a wiki page cleanly while preserving immutable memory/raw/ originals."""
    from backend.knowledge import wiki_engine

    old = page(db, page_id)
    db.execute("DELETE FROM wiki_pages WHERE id=?", (page_id,))
    wiki_engine.delete_page_fts(db, page_id)
    db.execute("INSERT OR IGNORE INTO wiki_mirror_deletes VALUES(?,?)", (old["space_slug"], old["slug"]))
    if reexport:
        export(db, event or f"删除 #{page_id}")
    return old


def merge_wiki_pages(
    db,
    source_id: int,
    target_id: int,
    *,
    merged: dict,
):
    """Persist a structured merge within one space and delete the source page."""

    if source_id == target_id:
        raise ValueError("不能将页面合并到自身")
    src = page(db, source_id)
    dst = page(db, target_id)
    if src["space_slug"] != dst["space_slug"]:
        raise ValueError("只能合并同一空间内的 Wiki 页面")
    if any(p["edit_lock"] == "manual_body" for p in (src, dst)):
        raise ValueError("专页正文已受手工保护")

    stamp = now()
    conclusions = merged["conclusions"]
    sources = normalize_sources([*dst["sources"], *src["sources"]], [])
    merged_timeline = list({
        dump(entry): entry for entry in [*dst["timeline"], *src["timeline"]]
    }.values())
    merged_timeline.append({
        "at": stamp, "kind": "merge",
        "delta": (merged["evolution_delta"] or f"合并自「{src['title']}」(#{src['id']})")[:120],
    })
    update(db, "wiki_pages", "id", target_id, {
        **{key: merged[key] for key in ("summary", "conclusions", "discipline_rule", "as_of", "review_after")},
        "content_hash": digest(conclusions),
        "entities_json": dump(list(dict.fromkeys([*dst["entities"], *src["entities"]]))),
        "timeline_json": dump(merged_timeline), "sources_json": dump(sources),
        "raw_refs_json": dump(legacy_refs(sources)),
        "source": "manual" if "manual" in (dst["source"], src["source"]) else dst["source"],
        "pinned": int(bool(dst["pinned"] or src["pinned"])), "updated_at": stamp,
        "conflict_note": active_conflict(db, target_id, merged["discipline_rule"], merged.get("conflict_note")),
    })

    # Re-point decision echoes before the source page is removed.
    db.execute(
        "UPDATE decision_echoes SET wiki_page_id=? WHERE wiki_page_id=?",
        (target_id, source_id),
    )
    delete_wiki_page(db, source_id, reexport=False)
    return page(db, target_id)


@api.delete("/wiki/{page_id}")
def remove_page(page_id: int):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        delete_wiki_page(db, page_id, event=f"删除 #{page_id}", reexport=True)
        db.notify("briefing")
        return {"deleted": page_id}
