"""Build the bounded, untrusted Stage 1 snapshot without changing the Stage 2 evidence."""

import re

from backend.core import attention, event_analysis
from backend.plugins import secrets
from backend.runtime import aux_llm

_TEXT_FIELDS = ("metadata", "title", "body", "description", "comments", "review_comments", "discussions", "review_threads")
_DIFF_FIELDS = ("diff", "incremental_diff")
_MARKERS = ("host_truncated", "critical_text_truncated", "diff_truncated")
_DIFF_HEADER = re.compile(r"(?m)(?=^diff --git )")
_TIER_0 = re.compile(
    r"(?<![a-z0-9])(?:auth[nz]?|oauth|login|access|credentials?|secrets?|tokens?|"
    r"permissions?|sandbox|security|trust|policy|policies|agents\.md)(?![a-z0-9])", re.IGNORECASE,
)
_LOWER_RISK = re.compile(
    r"(?:^|[/ _.-])(?:tests?|specs?|docs?|readme|changelog)(?=[/ _.-]|$)|\.(?:md|rst)(?=\W|$)", re.IGNORECASE,
)


def _risk_rank(path):
    # Tier 0: trust boundaries. Tier 1: other source and config. Use paths
    # only as sampling hints, never as proof that an omitted file is safe.
    return 0 if _TIER_0.search(path) else 2 if _LOWER_RISK.search(path) else 1


def _priority_diff(value):
    if isinstance(value, list):
        # Structured patch records keep their original shape and path even
        # when a patch string must be cut. Ignore provider-declared tier flags.
        ranked = []
        for row in value:
            if isinstance(row, dict) and isinstance(path := row.get("path"), str):
                ranked.append((_risk_rank(path), {"path": path, **row}))
            else:
                ranked.append((2, row))
        return [row for _, row in sorted(ranked, key=lambda entry: entry[0])]
    if not isinstance(value, str):
        return value

    def rank(patch):
        header = patch.partition("\n")[0]
        return _risk_rank(header.removeprefix("diff --git ")) if header.startswith("diff --git ") else 2

    return "".join(sorted(_DIFF_HEADER.split(value), key=rank))


def pack(raw, extra_secrets, *, limit):
    if not isinstance(raw, dict):
        return None
    # Redact before measuring or prioritizing. Truncation markers are host-owned.
    data = attention.clean(secrets.redact_data(raw, extra_secrets))
    data = {key: value for key, value in data.items() if key not in _MARKERS}
    if not any(data.values()):
        return None

    def wrap(value):
        return aux_llm.external_data("event_context", value)

    full = wrap(data)
    if len(full.encode()) <= limit:
        return full

    size = event_analysis._evidence_size
    packed = dict.fromkeys(_MARKERS, False)
    packed["host_truncated"] = True
    remaining = limit - len(wrap(packed).encode())
    costs = {key: size(key) + 4 for key in data}  # JSON comma and colon plus spaces.
    sizes = {key: costs[key] + size(value) for key, value in data.items()}

    def add(key, cap, *, diff=False):
        nonlocal remaining
        cap = min(cap, remaining)
        if sizes[key] <= cap:
            part, used = data[key], sizes[key]
        elif (budget := cap - costs[key]) >= 4:
            value = _priority_diff(data[key]) if diff else data[key]
            part = event_analysis._fit_evidence(value, budget)
            used = costs[key] + size(part)
        else:
            return 0
        packed[key] = part
        remaining -= used
        return used

    def add_group(keys, budget, *, diff=False):
        present = [key for key in keys if key in data]
        if sum(sizes[key] for key in present) <= budget:
            for key in present:
                add(key, sizes[key], diff=diff)
        else:
            # Complete short sections first, then share the remainder among
            # oversized sections so one long description cannot erase all comments.
            for index, key in enumerate(sorted(present, key=sizes.get)):
                cap = min(sizes[key], budget // (len(present) - index))
                budget -= add(key, cap, diff=diff)

    text_budget = remaining
    if (any(data.get(key) for key in _DIFF_FIELDS)
            and sum(sizes[key] for key in _TEXT_FIELDS if key in data) > remaining):
        # Only when critical text alone overflows: retain a small code sample.
        text_budget -= min(2048, remaining // 4)
    add_group(_TEXT_FIELDS, text_budget)
    add_group(_DIFF_FIELDS, remaining, diff=True)
    priority = ("ci", "files", "coverage")
    for key in dict.fromkeys((*priority, *data)):
        if key in data and key not in (*_TEXT_FIELDS, *_DIFF_FIELDS):
            add(key, remaining)

    def truncated(keys):
        return any(key not in packed or packed[key] != data[key] for key in keys if key in data)

    packed["critical_text_truncated"] = truncated(_TEXT_FIELDS)
    packed["diff_truncated"] = truncated(_DIFF_FIELDS)
    return wrap(packed)
