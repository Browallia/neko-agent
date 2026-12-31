"""Read-time conflict reconciliation shared by reports and briefing snapshots."""

import re
from collections import Counter
from datetime import date
from typing import Annotated, Literal
from unicodedata import category

from fastapi import HTTPException
from pydantic import BaseModel, StringConstraints

from backend.core import i18n, storage
from backend.knowledge import memory_review, topics, wiki
from backend.safety.secret_detector import redact_secrets

SCOPES = ("behavior", "profile")
PAIR_LIMIT = 3
DISMISS_LIMIT = 30
_HASH = re.compile(r"[0-9a-f]{16}")
_INTERNAL = re.compile(
    r"(?:[a-z0-9_.-]+\.md(?![a-z0-9])|第\s*\d+\s*行|(?<![a-z])(?:line\s*#?\s*\d+|l\d+)(?![a-z])|"
    r"(?:task[_ -](?:kind|mode|id)|depends[_ -]on|entry[_ -]hashes|pair[_ -](?:hash|key)|line[_ -]no)|"
    r"(?<![a-z])(?:sha(?:256)?|digest)(?![a-z])|[\w.-]+\s*[=＝]|[0-9a-f]{16,})",
    re.IGNORECASE,
)
_PARENS = re.compile(r"\([^()（）]*\)|（[^()（）]*）")


def memory_lines(text):
    # Use the same normalized bullet text (and physical positions) as the editor.
    return dict(memory_review.lines("behavior", text))


def entry_hash(text):
    return wiki.digest(text.strip())


def capture_scope(digest, pairs, lines):
    valid = _pairs(pairs, lambda n: type(n) is int and n in lines)
    return {
        "digest": digest,
        "pairs": valid,
        "entry_hashes": [
            [entry_hash(lines[a]), entry_hash(lines[b])] for a, b in valid
        ],
    }


def _pairs(value, valid):
    return (
        [
            pair
            for pair in value[:PAIR_LIMIT]
            if isinstance(pair, list)
            and len(pair) == 2
            and pair[0] != pair[1]
            and all(valid(x) for x in pair)
        ]
        if isinstance(value, list)
        else []
    )


def _is_hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value)


def _day(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return None


def _key(kind, hashes):
    return ":".join([kind, *sorted(hashes)])


def _clean(text):
    text = redact_secrets(
        "".join(ch for ch in text if category(ch) not in ("Cc", "Cf"))
    )
    # Remove internal annotations before deriving even the shortest preview.
    text = _PARENS.sub(lambda m: "" if _INTERNAL.search(m[0]) else m[0], text)
    text = topics.strip_markdown_plain(text, max_chars=len(text))
    if _INTERNAL.search(text):
        return ""  # An annotation we cannot safely separate: don't show an excerpt.
    return text.strip(" \t,，。；;:：!！?？·—\"'「」")


def _label(text):
    label = re.split(r"[：:，,（(；;]", _clean(text), maxsplit=1)[0].strip()
    return label if len(label) <= 18 else ""


def _summary(kind, pairs, lang):
    if kind == "profile":
        return i18n.t("memory.conflict_profile", lang)
    labels = {h: _label(text) for pair in pairs for h, _, text in pair}
    if len(pairs) == 1:
        a, b = (labels[h] for h, _, _ in pairs[0])
        if a and b and a != b:
            return i18n.t("memory.conflict_pair", lang, a=a, b=b)
    else:
        counts = Counter(h for pair in pairs for h, _, _ in pair)
        shared, count = counts.most_common(1)[0]
        if count == len(pairs) and labels[shared]:
            return i18n.t(
                "memory.conflict_shared", lang, a=labels[shared], n=len(pairs)
            )
        examples = list(dict.fromkeys(label for label in labels.values() if label))
        if len(examples) >= 2:
            return i18n.t(
                "memory.conflict_groups",
                lang,
                a=examples[0],
                b=examples[1],
                n=len(pairs),
            )
    return i18n.t("memory.conflict_review", lang)


class ConflictState:
    """Load each preference scope at most once per read batch."""

    def __init__(self, state=None):
        if state is None:
            from backend.knowledge.dreaming import meta

            state = meta()
        saved = state.get("dismissed_conflicts", [])
        self.records = saved[-DISMISS_LIMIT:] if isinstance(saved, list) else []
        self.dismissed = {
            item["key"]
            for item in self.records
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
        self.sources = {}

    def source(self, kind):
        if kind not in self.sources:
            source = memory_review.read(kind)
            lines = memory_lines(source)
            self.sources[kind] = (
                wiki.digest(source),
                lines,
                {entry_hash(text): (n, text) for n, text in lines.items()},
            )
        return self.sources[kind]

    def active(self, kind, scope):
        digest = scope.get("digest")
        if not _is_hash(digest) or _key(kind, [digest]) in self.dismissed:
            return []
        live_digest, lines, by_hash = self.source(kind)
        if "entry_hashes" in scope:
            hashes = _pairs(scope["entry_hashes"], _is_hash)
        elif live_digest == digest:
            hashes = [
                [entry_hash(lines[a]), entry_hash(lines[b])]
                for a, b in _pairs(
                    scope.get("pairs"), lambda n: type(n) is int and n in lines
                )
            ]
        else:
            return []
        result = {}
        for pair in hashes:
            key = _key(kind, pair)
            if (
                pair[0] != pair[1]
                and key not in self.dismissed
                and all(h in by_hash for h in pair)
            ):
                result[key] = [(h, *by_hash[h]) for h in pair]
        return list(result.values())


def _scopes(data):
    if isinstance(data, list) and len(data) == 2:
        return {"behavior": {"digest": data[0], "pairs": data[1]}}
    if (
        isinstance(data, dict)
        and data.get("version") == 2
        and isinstance(data.get("scopes"), dict)
    ):
        return data["scopes"]
    return {}


def _briefing_item(item, live, lang):
    kind, day = item.get("kind"), _day(item.get("day"))
    if kind not in SCOPES or not day or not (pairs := live.active(kind, item)):
        return None
    return dict(
        kind=kind,
        day=day,
        digest=item["digest"],
        count=len(pairs),
        summary=_summary(kind, pairs, lang),
        **(
            {"entry_hashes": [[h for h, _, _ in pair] for pair in pairs]}
            if "entry_hashes" in item
            else {"pairs": [[n for _, n, _ in pair] for pair in pairs]}
        ),
    )


def briefing_items(data, day, state, lang):
    return reconcile_items(
        [
            dict(scope, kind=kind, day=day)
            for kind, scope in _scopes(data).items()
            if isinstance(scope, dict)
        ],
        live=ConflictState(state),
        lang=lang,
    )


def reconcile_items(items, *, live, lang):
    return (
        [
            result
            for item in items
            if isinstance(item, dict) and (result := _briefing_item(item, live, lang))
        ]
        if isinstance(items, list)
        else []
    )


def reconcile_briefing_conflicts(sections, *, lang):
    live = ConflictState()
    for section in sections:
        section["items"] = reconcile_items(section.get("items"), live=live, lang=lang)


def hydrate_report_conflicts(report, live):
    data = report.get("conflict_data")
    pairs = [
        dict(
            kind=kind,
            pair_hash=[a[0], b[0]],
            a_text=_clean(a[2]),
            b_text=_clean(b[2]),
        )
        for kind, scope in _scopes(data).items()
        if kind in SCOPES and isinstance(scope, dict)
        for a, b in live.active(kind, scope)
    ]
    if data:
        report.pop("conflict_data", None)
    if pairs:
        report["memory_conflicts"] = pairs
    else:
        report.pop("memory_conflicts", None)
    # The Markdown export needs a readable summary, never the old line-number excerpts.
    report["conflicts_text"] = report_summary(
        {p["kind"] for p in pairs}, report.get("language")
    )


def report_summary(kinds, lang):
    return " / ".join(
        i18n.t(f"memory.conflict_{kind}", lang) for kind in SCOPES if kind in kinds
    )


ConflictHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class DismissConflict(BaseModel):
    kind: Literal["behavior", "profile"]
    digest: ConflictHash | None = None
    pair_hash: tuple[ConflictHash, ConflictHash] | None = None


def dismiss_conflict(body: DismissConflict):
    from backend.knowledge.dreaming import meta, save

    with storage.preference_transaction() as db:
        state = meta()
        live = ConflictState(state)
        digest, _, hashes = live.source(body.kind)
        if (
            body.pair_hash
            and len(set(body.pair_hash)) == 2
            and all(h in hashes for h in body.pair_hash)
        ):
            key = _key(body.kind, body.pair_hash)
        elif body.pair_hash is None and body.digest == digest:
            key = _key(body.kind, [digest])
        else:
            raise HTTPException(
                409, i18n.t("memory.conflict_changed", i18n.ui_locale(db))
            )
        if key not in live.dismissed:
            existing = [
                item
                for item in live.records
                if isinstance(item, dict) and item.get("key") in live.dismissed
            ]
            state["dismissed_conflicts"] = [*existing, {"key": key, "at": wiki.now()}][
                -DISMISS_LIMIT:
            ]
            path = storage.MEM / "dreams/meta.json"
            db.preference_paths[path] = (
                path.read_text(encoding="utf8") if path.exists() else None
            )
            save(state)
            db.notify("briefing")
    return {"ok": True}
