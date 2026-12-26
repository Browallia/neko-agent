"""Deterministic attribution for content actually included in a model request."""

import json
import re
from dataclasses import dataclass, field

from backend.core.retrieval import tokenize
from backend.knowledge import memory_review
from backend.safety.secret_detector import SECRET

_STOP = frozenset(
    "回复 尽量 需要 使用 可以 以后 希望 进行 这个 那个 一下 你的 用户 我的 "
    "the and use for with from that this reply please you your only".split()
)
_GREETING = re.compile(
    r"^(?:你好|您好|嗨|早安|晚安|早上好|晚上好|谢谢|多谢|hi|hey|hello|thanks)[呀啊啦哈！!。，,.\s]*$",
    re.IGNORECASE,
)


def _terms(text):
    return {
        t for t in tokenize(text or "") if len(t) >= 2 and not t.isdecimal()
    } - _STOP


@dataclass
class Context:
    candidates: dict = field(default_factory=dict)
    wiki: dict = field(default_factory=dict)
    injected_profile: set = field(default_factory=set)
    injected_wiki: set = field(default_factory=set)

    def capture(self, db, *, behavior, profile, wiki_hits):
        for kind, text in (("behavior", behavior), ("profile", profile)):
            rows = memory_review.records(db, kind)
            for _, entry in memory_review.lines(kind, text or ""):
                if not SECRET.search(entry):
                    self.candidates[kind, entry] = rows.get(entry, {}).get(
                        "source_message_id"
                    )
        for pid, line in wiki_hits:
            row = db.execute(
                "SELECT id,title,space_slug FROM wiki_pages WHERE id=?", (pid,)
            ).fetchone()
            if row is not None:
                self.wiki[str(pid)] = (
                    {
                        "page_id": row["id"],
                        "title": row["title"],
                        "space_slug": row["space_slug"],
                    },
                    line,
                )


_EMPTY = Context()


def serialize(db, context, query, reply, tool_trace, *, choice=None):
    context = context or _EMPTY
    refs, seen_wiki = [], set()
    for call in tool_trace:
        ref = call.get("wiki_page") or {}
        pid = ref.get("id")
        if (
            call.get("name") != "read_wiki"
            or call.get("ok") is not True
            or type(pid) is not int
        ):
            continue
        key = (pid, ref.get("as_of"))
        if key in seen_wiki:
            continue
        seen_wiki.add(key)
        row = db.execute(
            "SELECT title,space_slug FROM wiki_pages WHERE id=?", (pid,)
        ).fetchone()
        item = {
            "kind": "wiki",
            "page_id": pid,
            "title": ref.get("title") or (row["title"] if row else ""),
            "space_slug": ref.get("space_slug") or (row["space_slug"] if row else ""),
            "via": "tool",
        }
        if ref.get("as_of"):
            item["as_of"] = ref["as_of"]
        refs.append(item)

    query_terms = _terms(query)
    terms = query_terms | _terms(reply)
    conflict = (choice or {}).get("conflict") or ""
    conflict_refs, matches = [], []
    if query_terms and not _GREETING.fullmatch((query or "").strip()) or conflict:
        for (kind, entry), source in context.candidates.items():
            if kind == "profile" and entry not in context.injected_profile:
                continue
            item = {
                "kind": kind,
                "text": entry,
                "source_message_id": source,
                "via": "matched",
            }
            stripped = entry.rstrip("。！.")
            if stripped and stripped in conflict:
                conflict_refs.append({**item, "via": "conflict"})
                continue
            entry_terms = _terms(entry)
            overlap = entry_terms & terms
            distinctive = any(len(t) >= 3 for t in overlap)
            if (len(overlap) >= 2 or distinctive) and len(overlap) >= 0.25 * len(
                entry_terms
            ):
                matches.append(
                    (
                        len(overlap) / len(entry_terms),
                        len(overlap & query_terms),
                        len(overlap),
                        item,
                    )
                )
    counts = {"behavior": 0, "profile": 0}
    for item in [
        *conflict_refs,
        *(
            row[-1]
            for row in sorted(
                matches,
                key=lambda row: (
                    -row[0],
                    -row[1],
                    -row[2],
                    row[-1]["kind"],
                    row[-1]["text"],
                ),
            )
        ),
    ]:
        kind = item["kind"]
        if counts[kind] < 3:
            refs.append(item)
            counts[kind] += 1
    if query_terms and not _GREETING.fullmatch((query or "").strip()):
        num_auto = 0
        for pid, (page, line) in context.wiki.items():
            if pid not in context.injected_wiki or (page["page_id"], None) in seen_wiki:
                continue
            if terms & _terms(f"{page['title']} {line.partition(' · ')[2]}"):
                refs.append({"kind": "wiki", **page, "via": "auto"})
                num_auto += 1
                if num_auto == 3:
                    break
    return _pack(refs)


def _pack(refs):
    kept = []
    for ref in refs:
        if len(kept) == 8:
            break
        if ref["kind"] == "wiki":
            if not ref.get("title") or SECRET.search(ref["title"]):
                continue
            ref = {**ref, "title": ref["title"][:160]}
        # Do not truncate preference text: the exact value is needed to edit it safely.
        candidate = json.dumps([*kept, ref], ensure_ascii=False, separators=(",", ":"))
        if len(candidate.encode("utf8")) <= 2048:
            kept.append(ref)
    return json.dumps(kept, ensure_ascii=False, separators=(",", ":")) if kept else None
