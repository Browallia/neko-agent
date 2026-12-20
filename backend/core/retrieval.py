"""Shared search tokenization and rank fusion for memories and Wiki pages."""

import re
import unicodedata
from datetime import datetime

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
_RUNS = re.compile(rf"[{_CJK}]+|[A-Za-z0-9]+|[^\W\d_{_CJK}]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
        return word[:-1] if len(word) >= 2 and word[-1] == word[-2] else word
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def tokenize(text: str) -> list[str]:
    """Normalize CJK overlapping bigrams and English word stems."""
    tokens: list[str] = []
    for run in _RUNS.findall(unicodedata.normalize("NFKC", text or "")):
        if re.match(f"[{_CJK}]", run):
            tokens.extend(run[i : i + 2] for i in range(max(1, len(run) - 1)))
        else:
            parts = _CAMEL.split(run)
            if len(parts) > 1:
                tokens.append(run.casefold())
            tokens.extend(stem(part.casefold()) for part in parts if part)
    return tokens


def fts_query(text: str) -> str:
    return " OR ".join(f'"{term}"' for term in list(dict.fromkeys(tokenize(text)))[:64])


def fuse(pools, *, timestamp: str, limit: int):
    """Reciprocal rank fusion with a bounded recency preference for close scores."""
    scores = {}
    rows = {}
    now = datetime.now().astimezone()
    for pool in pools:
        for rank, row in enumerate(pool, 1):
            key = row["id"]
            rows[key] = row
            scores[key] = scores.get(key, 0) + 1 / (20 + rank)

    def order(key):
        stamp = rows[key].get(timestamp) or ""
        try:
            age = max(0, (now - datetime.fromisoformat(stamp).astimezone()).days)
        except ValueError:
            age = 0
        weight = 0.85 + 0.15 / (1 + age / 180)
        return scores[key] * weight, stamp, key

    return [rows[key] for key in sorted(rows, key=order, reverse=True)[:limit]]
