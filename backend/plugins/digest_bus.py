"""Collect plugin digest providers and project live reminders into briefing cards."""

import asyncio
import logging
import math
import re
from collections import Counter
from collections.abc import Sequence
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta
from time import monotonic

from backend.core import storage
from backend.plugins import secrets
from backend.plugins.manifest import (
    DIGEST_SENSITIVITIES,
    NAME,
    briefing_period_config,
    digest_scope_config,
)
from backend.plugins.models import (
    BRIEFING_REFRESH_TIMEOUT,
    BRIEFING_TIMEOUT,
    Package,
    PluginError,
    is_package_ready,
)
from backend.plugins.preferences import BRIEFING_DEFAULTS, host_preferences
from backend.plugins.sdk import (
    BriefingRequest,
    BriefingSection,
    DigestFact,
    DigestItem,
    DigestRequest,
    PluginBase,
)
from backend.plugins.stacked_bars import sanitize_stacked_bars
from backend.safety.secret_detector import redact_secret_fields

logger = logging.getLogger(__name__)

MAX_ITEMS = 3
HARD_MAX_ITEMS = 4
MAX_SECTIONS = 16
MAX_SPARKLINE_POINTS = 31
DREAMING_TIMEOUT = 4.0
FAILURES_BEFORE_COOLDOWN = 3
COOLDOWN_SECONDS = 15 * 60
TONES = ("ok", "warn", "danger", "neutral", "info")
LINK = re.compile(r"#[a-zA-Z0-9][a-zA-Z0-9/_-]{0,127}")
ICON = re.compile(r"[a-z][a-z0-9-]{0,39}")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+")


def _week_key(day):
    iso = day.isocalendar()
    return f"{iso.year:04d}-W{iso.week:02d}"


def previous_completed_week_key(today: date) -> str:
    # On Sunday the default report already covers the week ending that day.
    return _week_key(
        today if today.weekday() == 6 else today - timedelta(days=today.weekday() + 1)
    )


def _current_periods(today):
    return {
        ("daily", today.isoformat()),
        ("weekly", _week_key(today)),
        ("weekly", previous_completed_week_key(today)),
    }


def is_current_period(scope, period_key, today):
    return (scope, period_key) in _current_periods(today)


def _display(prefs):
    return {
        key: prefs.get(key, value)
        for key, value in BRIEFING_DEFAULTS.items()
        if key not in ("daily_enabled", "weekly_enabled")
    }


def _has_native_provider(instance):
    return (
        getattr(type(instance), "collect_digest", PluginBase.collect_digest)
        is not PluginBase.collect_digest
    )


def digest_providers(scope, *, packages) -> list[tuple[Package, dict]]:
    providers = []
    for package in packages.values():
        if not is_package_ready(package):
            continue
        cfg = None
        if _has_native_provider(package.instance):
            cfg = digest_scope_config(package.manifest, scope, legacy_fallback=False)
        legacy = cfg is None
        if legacy:
            # A mixed v1 manifest may gradually migrate individual scopes.
            cfg = briefing_period_config(package.manifest, scope)
        if not cfg:
            continue
        prefs = host_preferences(package)["digest"]
        if prefs[f"{scope}_enabled"]:
            providers.append((package, {**cfg, "display": prefs, "legacy": legacy}))
    return sorted(providers, key=lambda pair: (pair[1]["priority"], pair[0].id))


class V1BriefingAdapter:
    def __init__(self, instance):
        self.instance = instance

    async def collect_digest(self, request: DigestRequest) -> DigestItem | None:
        if request.scope not in ("daily", "weekly"):
            return None
        raw = await self.instance.build_briefing_section(
            BriefingRequest(
                request.scope,
                request.period_key,
                request.start_date,
                request.end_date,
                request.timezone,
                request.force_refresh,
            )
        )
        if not isinstance(raw, (BriefingSection, dict)):
            return None
        return _legacy_item(raw)


def _redact(value, package=None):
    extra = tuple(s for s in package.secrets.values() if s) if package else ()
    return redact_secret_fields(secrets.redact_data(value, extra))


def _text(value, limit, package=None):
    # Redact before slicing so we never publish a truncated credential.
    return CONTROLS.sub(" ", _redact(str(value or ""), package)).strip()[:limit]


def _link(value, package=None):
    return (
        value
        if isinstance(value, str)
        and LINK.fullmatch(value)
        and _redact(value, package) == value
        else ""
    )


def _icon(value, package=None):
    return (
        value
        if isinstance(value, str)
        and ICON.fullmatch(value)
        and _redact(value, package) == value
        else ""
    )


def _tone(value, default="neutral"):
    return value if value in TONES else default


def _sequence(raw, limit):
    return (
        raw[:limit]
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes))
        else ()
    )


def _json_params(params, package):
    # Keep JSON params usable without allowing a plugin to create huge cache rows.
    remaining = 4096

    def bounded(value, depth=0):
        nonlocal remaining
        if depth > 4:
            raise ValueError
        remaining -= 1 + (len(value) if isinstance(value, str) else 0)
        if remaining < 0:
            raise ValueError
        if type(value) is str:
            value.encode("utf-8")  # SQLite and API JSON require valid UTF-8.
            return value
        if value is None or type(value) is bool:
            return value
        if (
            type(value) is int
            and value.bit_length() <= 256
            or type(value) is float
            and math.isfinite(value)
        ):
            return value
        if (
            isinstance(value, dict)
            and len(value) <= remaining
            and all(isinstance(k, str) for k in value)
        ):
            return {
                bounded(k, depth + 1): bounded(v, depth + 1) for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [bounded(v, depth + 1) for v in value]
        raise ValueError

    if isinstance(params, dict):
        try:
            return _redact(bounded(params), package)
        except ValueError:
            pass
    return {}


def _is_display_date(value, package):
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed.isoformat() == value and _redact(value, package) == value


def _sanitize_item(package, cfg, item: DigestItem):
    def text(value, limit):
        return _text(value, limit, package)

    title = item.title or cfg.get("title") or package.manifest.get("name", package.id)
    if not isinstance(title, str) or not text(title, 80):
        return None
    badge = item.badge
    clean_badge = None
    if (
        isinstance(badge, dict)
        and isinstance(badge.get("label"), str)
        and badge["label"].strip()
    ):
        clean_badge = {
            "label": text(badge["label"], 40),
            "tone": _tone(badge.get("tone")),
        }
    metrics = []
    for metric in _sequence(item.metrics, 4):
        if (
            isinstance(metric, dict)
            and isinstance(metric.get("label"), str)
            and metric.get("value") is not None
        ):
            value = metric["value"]
            m = {
                "label": text(metric["label"], 32),
                "value": text(str(value), 40),
                "tone": _tone(metric.get("tone")),
            }
            if metric.get("delta") is not None and (
                delta := text(str(metric["delta"]), 32)
            ):
                m["delta"] = delta
            metrics.append(m)
    highlights = [
        text(line, 160)
        for line in _sequence(item.highlights, 3)
        if isinstance(line, str) and line.strip()
    ]
    alerts = [
        {"tone": _tone(a.get("tone"), "warn"), "text": text(a["text"], 180)}
        for a in _sequence(item.alerts, 3)
        if isinstance(a, dict) and isinstance(a.get("text"), str) and a["text"].strip()
    ]
    sparkline = None
    spark = item.sparkline
    if isinstance(spark, dict) and spark.get("kind") == "stacked_bars":
        chart = sanitize_stacked_bars(spark, redact=lambda value: _redact(value, package))
        if chart is not None:
            sparkline = {"kind": "stacked_bars", **chart}
    elif isinstance(spark, dict):
        raw_values = spark.get("values")
        values = [
            float(v)
            for v in _sequence(raw_values, MAX_SPARKLINE_POINTS)
            if type(v) in (int, float)
            and (type(v) is not int or v.bit_length() <= 256)
            and math.isfinite(v)
        ]
        if values:
            sparkline = {
                "label": text(spark.get("label"), 40),
                "values": values,
                "unit": text(spark.get("unit"), 16),
            }
            dates = spark.get("dates")
            # A dated series must retain all original sample positions.
            if (
                isinstance(dates, list)
                and len(dates) <= MAX_SPARKLINE_POINTS
                and len(dates) == len(raw_values) == len(values)
                and all(_is_display_date(day, package) for day in dates)
            ):
                sparkline["dates"] = list(dates)
    detail_view = None
    if (
        isinstance(view := item.detail_view, dict)
        and isinstance(view.get("view_id"), str)
        and view["view_id"].strip()
    ):
        detail_view = {
            "view_id": text(view["view_id"], 64),
            "params": _json_params(view.get("params"), package),
            "label": text(view.get("label") or "查看详细看板", 40),
        }
    priority = (
        item.priority
        if type(item.priority) is int and 0 <= item.priority <= 100
        else cfg.get("priority", 50)
    )
    dedup_keys = [
        key
        for key in _sequence(item.dedup_keys, 64)
        if isinstance(key, str) and 0 < len(key) <= 256 and _redact(key, package) == key
    ]
    return {
        "plugin_id": package.id,
        "plugin_name": text(package.manifest.get("name", package.id), 160),
        "section_id": (
            text(item.section_id, 64) if isinstance(item.section_id, str) else ""
        )
        or "default",
        "title": text(title, 80),
        "subtitle": text(item.subtitle, 160),
        "icon": _icon(item.icon, package) or _icon(cfg.get("icon"), package),
        "status": item.status
        if item.status in ("ok", "empty", "stale", "error")
        else "ok",
        "badge": clean_badge,
        "summary": text(item.summary, 320),
        "metrics": metrics,
        "highlights": highlights,
        "alerts": alerts,
        "sparkline": sparkline,
        "detail_view": detail_view,
        "deep_link": _link(item.deep_link, package),
        "ask_prompt": text(item.ask_prompt, 300),
        "data_as_of": text(item.data_as_of, 64),
        "priority": priority,
        "display": _display(cfg.get("display", {})),
        "dedup_keys": dedup_keys,
    }


def _sanitize_briefing_section(package, period_cfg, raw):
    if not isinstance(raw, (BriefingSection, dict)):
        return None
    card = _sanitize_item(package, period_cfg, _legacy_item(raw))
    return _public(card) if card else None


def _legacy_item(raw):
    # The old collector also accepted dicts. Copy only SDK 1.x fields and do
    # not recursively copy unbounded plugin data before sanitizing it.
    keys = {field.name for field in fields(BriefingSection)}
    if isinstance(raw, BriefingSection):
        return DigestItem(**{key: getattr(raw, key) for key in keys})
    return DigestItem(
        **(
            {"section_id": "", "title": ""}
            | {key: raw[key] for key in keys & raw.keys()}
        )
    )


def _sanitize_facts(package, cfg, item, budget, seen, *, dreaming=False):
    facts = []
    for fact in _sequence(item.facts, 6):
        if not budget:
            break
        if (
            not isinstance(fact, DigestFact)
            or not isinstance(fact.fact_id, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,63}", fact.fact_id)
            or fact.fact_id in seen
            or _redact(fact.fact_id, package) != fact.fact_id
        ):
            continue
        if dreaming:
            # Bound candidates without cutting PII in half. Dreaming cleans and
            # budgets across items, with urgent facts ahead of ordinary ones.
            if not isinstance(fact.text, str) or len(fact.text) > 4096:
                continue
            text = _redact(fact.text, package)
        else:
            text = CONTROLS.sub(" ", _redact(str(fact.text or ""), package))
            text = " ".join(re.sub(r"<[^<>]*>|```", " ", text).split())[
                : min(120, budget)
            ]
        if not text:
            continue
        declared = cfg.get("sensitivity", "normal")
        sensitivity = (
            fact.sensitivity if fact.sensitivity in DIGEST_SENSITIVITIES else declared
        )
        sensitivity = max((declared, sensitivity), key=DIGEST_SENSITIVITIES.index)
        domain = (
            _text(fact.domain, 48, package)
            if not dreaming
            else (
                fact.domain
                if isinstance(fact.domain, str)
                and NAME.fullmatch(fact.domain)
                and _redact(fact.domain, package) == fact.domain
                else ""
            )
        )
        facts.append(
            asdict(
                DigestFact(
                    fact.fact_id,
                    domain or cfg["domain"],
                    text,
                    kind=fact.kind
                    if fact.kind in ("metric", "trend", "alert", "milestone", "blocker")
                    else "metric",
                    tone=_tone(fact.tone),
                    sensitivity=sensitivity,
                    as_of=_text(fact.as_of, 64, package),
                    deep_link=_link(fact.deep_link, package),
                    dedup_key=_text(fact.dedup_key, 256, package),
                )
            )
        )
        seen.add(fact.fact_id)
        if not dreaming:
            budget -= len(text)
    return facts, budget


def _public(card):
    return {k: v for k, v in card.items() if k not in ("facts", "dedup_keys")}


def _order(card):
    return card.get("priority", 50), card["plugin_id"], card["section_id"]


def _limit_cards(cards, *, max_items=MAX_ITEMS, total=MAX_SECTIONS):
    counts = Counter()
    seen = set()
    result = []
    for card in sorted(cards, key=_order):
        pid, sid = card["plugin_id"], card["section_id"]
        if (pid, sid) in seen or (max_items is not None and counts[pid] >= max_items):
            continue
        result.append(card)
        seen.add((pid, sid))
        counts[pid] += 1
        if len(result) == total:
            break
    return result


class AttentionDigestSource:
    """One display card per plugin; reminder rows never become provider cache rows."""

    def sections(self, db, *, is_current_period, scope, packages, pull_sections):
        if not is_current_period or scope not in ("daily", "weekly"):
            return []
        suppressed = {}
        taken_ids = {}
        for card in pull_sections:
            pid = card["plugin_id"]
            suppressed.setdefault(pid, set()).update(card.get("dedup_keys", ()))
            taken_ids.setdefault(pid, set()).add(card["section_id"])
        groups = {}
        for (
            row
        ) in db.execute("""SELECT a.plugin_id,a.item_key,a.title,a.summary,a.deep_link
            FROM attention_items a JOIN plugins p ON p.id=a.plugin_id
            WHERE p.enabled AND a.level='digest' AND a.status='open'
            ORDER BY a.updated_at DESC,a.plugin_id,a.item_key"""):
            pid, key = row["plugin_id"], row["item_key"]
            if key in suppressed.get(pid, ()) or "*" in suppressed.get(pid, ()):
                continue
            items = groups.setdefault(pid, [])
            if len(items) >= 5:
                continue
            package = packages.get(pid)
            items.append(
                dict(
                    title=_text(row["title"], 80, package),
                    summary=_text(row["summary"], 320, package),
                    deep_link=_link(row["deep_link"], package),
                )
            )
        cards = []
        for pid, items in groups.items():
            package = packages.get(pid)
            manifest = package.manifest if package else {}
            cfg = digest_scope_config(manifest, scope) or {}
            nav_icon = next(
                (
                    slot.get("icon", "")
                    for slot in manifest.get("ui_slots", ())
                    if slot["slot"] == "workspace.nav"
                ),
                "",
            )
            sid = "attention"
            while sid in taken_ids.get(pid, ()):
                sid = ":" + sid
            cards.append(
                dict(
                    plugin_id=pid,
                    plugin_name=_text(manifest.get("name", pid), 160, package),
                    icon=_icon(cfg.get("icon"), package) or _icon(nav_icon, package),
                    section_id=sid,
                    title="待关注",
                    status="ok",
                    priority=100,
                    highlights=[
                        f"{item['title']} {item['summary']}".strip()[:160]
                        for item in items
                    ],
                    deep_link=items[0]["deep_link"],
                    attention_items=items,
                )
            )
        return cards


@dataclass
class _FailureState:
    failures: int = 0
    retry_at: float = 0.0


@dataclass(frozen=True)
class _CacheWrite:
    forced: bool


class DigestAggregator:
    """Host-loop-owned provider coordinator with independent cooldown and display cache."""

    def __init__(self, packages, *, track_call=None, section_timeout=BRIEFING_TIMEOUT):
        self.packages = packages
        self._track_call = track_call or (lambda *_: nullcontext())
        self._section_timeout = section_timeout
        self._attention = AttentionDigestSource()
        self._inflight: dict[
            tuple[DigestRequest, frozenset[str], str | None, bool], asyncio.Task
        ] = {}
        self._writers: dict[tuple[str, str, str], _CacheWrite] = {}
        self._failures: dict[str, _FailureState] = {}

    def providers(self, scope):
        return digest_providers(scope, packages=self.packages)

    def invalidate_current_digest_cache(
        self,
        plugin_id,
        *,
        now=None,
        uninstall=False,
        reset_cooldown=False,
        detach_dreaming=True,
    ):
        current = _current_periods((now or datetime.now().astimezone()).date())
        with storage.database() as db:
            if uninstall:
                storage.delete_plugin_briefing_sections(db, plugin_id)
            else:
                for scope, key in current:
                    storage.delete_plugin_briefing_sections(
                        db, plugin_id, period_type=scope, period_key=key
                    )

        # The host loop cannot run a writer between the commit and token removal.
        if uninstall or reset_cooldown:
            self._failures.pop(plugin_id, None)
        for key in list(self._inflight):
            request, ids, _, _ = key
            if plugin_id in ids and (
                uninstall
                or (detach_dreaming and request.scope == "dreaming")
                or (request.scope, request.period_key) in current
            ):
                self._inflight.pop(key, None)
        for identity in list(self._writers):
            scope, period_key, pid = identity
            if pid == plugin_id and (uninstall or (scope, period_key) in current):
                self._writers.pop(identity, None)

    async def collect(
        self,
        request: DigestRequest,
        *,
        plugin_ids=None,
        history_only=False,
        base_date=None,
        persist=False,
        generated_at=None,
        providers=None,
    ):
        if persist and (
            request.include_facts or request.scope not in ("daily", "weekly")
        ):
            raise ValueError("Only display digests may be cached")
        providers = self.providers(request.scope) if providers is None else providers
        providers = [
            (pkg, cfg)
            for pkg, cfg in providers
            if (plugin_ids is None or pkg.id in plugin_ids)
            and (not history_only or cfg.get("supports_history", True))
        ]
        ids = frozenset(pkg.id for pkg, _ in providers)
        # Don't coalesce requests with different date ranges, timezone, or fact budgets.
        key = (request, ids, base_date, persist)
        if request.force_refresh:
            for pid in ids if plugin_ids is None else plugin_ids:
                self._failures.pop(pid, None)
            # Bypass (and detach) any older coalesced work for these providers.
            for old_key in list(self._inflight):
                old, old_ids, _, _ = old_key
                if (
                    old.scope == request.scope
                    and old.period_key == request.period_key
                    and ids & old_ids
                ):
                    self._inflight.pop(old_key, None)
        if not ids:
            return []
        task = self._inflight.get(key)
        if task is None:
            # Reserve the cache writers before yielding. A refresh or invalidation
            # can supersede this work even if its task has not started yet.
            token = _CacheWrite(request.force_refresh)
            identities = (
                [(request.scope, request.period_key, pkg.id) for pkg, _ in providers]
                if persist
                else []
            )
            for identity in identities:
                previous = self._writers.get(identity)
                if request.force_refresh or previous is None or not previous.forced:
                    self._writers[identity] = token
            states = [
                self._failures.setdefault(pkg.id, _FailureState())
                for pkg, _ in providers
            ]
            workload = self._collect(
                request, providers, base_date, states, identities, token, generated_at
            )
            if request.force_refresh:
                return await workload
            task = self._inflight[key] = asyncio.create_task(workload)

            def done(finished):
                if self._inflight.get(key) is finished:
                    self._inflight.pop(key, None)
                if not finished.cancelled():
                    finished.exception()  # Also retrieve failures when all waiters disconnected.

            task.add_done_callback(done)
        return deepcopy(await asyncio.shield(task))

    async def collect_display(self, request, **kwargs):
        return [_public(card) for card in await self.collect(request, **kwargs)]

    async def _collect(
        self, request, providers, base_date, states, identities, token, generated_at
    ):
        try:
            outcomes = await asyncio.gather(
                *(
                    self._run_one(request, pkg, cfg, base_date, state)
                    for (pkg, cfg), state in zip(providers, states, strict=True)
                ),
                return_exceptions=True,
            )
            if identities:
                accepted = [
                    (identity, outcome)
                    for identity, outcome in zip(identities, outcomes, strict=True)
                    if self._writers.get(identity) is token
                    and isinstance(outcome, list)
                ]
                if accepted:
                    self._persist(
                        accepted,
                        generated_at
                        or datetime.now().astimezone().isoformat(timespec="seconds"),
                    )
            cards = [
                card
                for outcome in outcomes
                if isinstance(outcome, list)
                for card in outcome
            ]
            total = None if request.scope == "dreaming" and request.include_facts else MAX_SECTIONS
            return _limit_cards(cards, max_items=request.max_items, total=total)
        finally:
            for identity in identities:
                if self._writers.get(identity) is token:
                    self._writers.pop(identity, None)

    async def _run_one(self, request, package, cfg, base_date, state):
        if state.retry_at:
            if monotonic() < state.retry_at:
                return None
            state.failures = 0
            state.retry_at = 0.0
        instance = package.instance
        if not instance:
            return None
        timeout = (
            DREAMING_TIMEOUT if request.scope == "dreaming" else cfg.get("refresh_timeout", self._section_timeout)
        )
        bounds = {}
        if request.scope == "daily" and base_date:
            target = (
                date.fromisoformat(base_date)
                + timedelta(days=cfg.get("target_offset_days", -1))
            ).isoformat()
            bounds = {"start_date": target, "end_date": target}
        request = replace(
            request,
            max_items=max(1, min(HARD_MAX_ITEMS, request.max_items)),
            max_fact_chars=max(
                0, min(320, cfg.get("max_fact_chars", 320), request.max_fact_chars)
            ),
            **bounds,
        )
        legacy = cfg.get("legacy", not _has_native_provider(instance))
        provider = V1BriefingAdapter(instance) if legacy else instance
        try:
            raw = await self._call_provider(package, provider, request, timeout)
            if package.instance is not instance or not is_package_ready(package):
                return None
            items = (
                (raw,)
                if isinstance(raw, DigestItem)
                else _sequence(raw, request.max_items)
            )
            cards = []
            seen_facts = set()
            fact_budget = request.max_fact_chars
            for item in items:
                if (
                    not isinstance(item, DigestItem)
                    or (card := _sanitize_item(package, cfg, item)) is None
                ):
                    continue
                if request.include_facts:
                    card["facts"], fact_budget = _sanitize_facts(
                        package, cfg, item, fact_budget, seen_facts,
                        dreaming=request.scope == "dreaming",
                    )
                cards.append(card)
        except Exception as exc:
            if package.instance is instance and self._failures.get(package.id) is state:
                state.failures += 1
                if state.failures == FAILURES_BEFORE_COOLDOWN:
                    state.retry_at = monotonic() + COOLDOWN_SECONDS
                # Never include plugin-controlled exception text in logs.
                logger.warning(
                    "插件 %s 摘要采集%s",
                    package.id,
                    "超时" if isinstance(exc, TimeoutError) else "失败",
                )
            return None
        state.failures = 0
        state.retry_at = 0.0
        return _limit_cards(cards, max_items=request.max_items)

    async def _call_provider(self, package, provider, request, seconds):
        async def call():
            with self._track_call(package, asyncio.current_task()):
                return await provider.collect_digest(request)

        task = asyncio.create_task(call())
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        try:
            # A provider delaying cancellation cannot extend the caller's deadline.
            async with asyncio.timeout(seconds):
                return await asyncio.shield(task)
        finally:
            if not task.done():
                task.cancel()

    @staticmethod
    def _persist(accepted, generated_at):
        with storage.database() as db:
            for (scope, key, pid), cards in accepted:
                storage.delete_plugin_briefing_sections(
                    db, pid, period_type=scope, period_key=key
                )
                for card in cards:
                    # Keep only display data plus dedup metadata for future live projections.
                    payload = _public(card) | {"dedup_keys": card["dedup_keys"]}
                    storage.upsert_plugin_briefing_section(
                        db,
                        scope,
                        key,
                        pid,
                        card["section_id"],
                        card["title"],
                        card["priority"],
                        card["status"],
                        payload,
                        generated_at,
                    )

    def cached(self, scope, key, *, current):
        enabled = {pkg.id for pkg, _ in self.providers(scope)} if current else None
        with storage.database() as db:
            cards = storage.list_plugin_briefing_sections(
                db, scope, key, plugin_ids=enabled
            )
        # Older scheduled runs sometimes persisted an already-projected reminder.
        return [
            card
            for card in cards
            if card["section_id"].lstrip(":") != "attention" or "display" in card
        ]

    def merge(self, db, scope, cards, *, is_current_period):
        pull = _limit_cards(cards)
        # Apply current preferences without mutating historical snapshots.
        display_by_plugin = {}
        for i, card in enumerate(pull):
            pid = card["plugin_id"]
            if pkg := self.packages.get(pid):
                if pid not in display_by_plugin:
                    display_by_plugin[pid] = _display(host_preferences(pkg)["digest"])
                pull[i] = {**card, "display": display_by_plugin[pid]}
        push = self._attention.sections(
            db,
            is_current_period=is_current_period,
            scope=scope,
            packages=self.packages,
            pull_sections=pull,
        )
        # Pull already has a per-plugin quota; push has its own source-side limit.
        return [_public(card) for card in _limit_cards(pull + push, max_items=None)]

    async def scheduled_sections(
        self, request, now, base_date, persist, progress, deadline
    ):
        """Deliver ready providers independently. Cache writers still obey invalidation."""
        scope, key = request.scope, request.period_key
        stamp = now.isoformat(timespec="seconds")
        providers = self.providers(scope)
        completed = {}

        def snapshot():
            live = {pkg.id: pkg for pkg, _ in self.providers(scope)}
            cached = self.cached(scope, key, current=True) if persist else []
            cards = (
                cached
                if persist
                else [
                    c for pid, batch in completed.items() if pid in live for c in batch
                ]
            )
            missing = set(live) - {card["plugin_id"] for card in cards}
            for pid in sorted(missing):
                if pid not in completed or getattr(
                    self._failures.get(pid), "failures", 0
                ):
                    cards.append(
                        dict(
                            plugin_id=pid,
                            section_id="unavailable",
                            status="error",
                            title=_text(
                                live[pid].manifest.get("name", pid), 80, live[pid]
                            ),
                        )
                    )
            with storage.database() as db:
                result = self.merge(db, scope, cards, is_current_period=True)
            for card in result:
                pid = card["plugin_id"]
                if card["section_id"] == "unavailable" and pid in missing:
                    card.update(freshness="unavailable", data_as_of="")
                    continue
                fresh = bool(completed.get(pid)) or "attention_items" in card
                if card.get("status") == "error":
                    card["freshness"] = "unavailable"
                else:
                    card["freshness"] = (
                        "fresh" if fresh and card.get("status") != "stale" else "cached"
                    )
                card["data_as_of"] = (
                    card.get("data_as_of") or card.get("generated_at") or stamp
                )
            progress[:] = result
            return result

        async def refresh(pkg, cfg):
            timeout = (
                BRIEFING_REFRESH_TIMEOUT
                if self._section_timeout == BRIEFING_TIMEOUT
                else self._section_timeout
            )
            completed[pkg.id] = await self.collect(
                request,
                providers=[(pkg, dict(cfg, refresh_timeout=timeout))],
                base_date=base_date,
                persist=persist,
                generated_at=stamp,
            )

        # Avoid recomputing every preference, cache row and live reminder after
        # each provider. Publish a partial view shortly before the sync deadline.
        snapshot()
        if not providers:
            return progress.copy()
        work = asyncio.gather(
            *(refresh(pkg, cfg) for pkg, cfg in providers), return_exceptions=True
        )
        try:
            _, pending = await asyncio.wait(
                [work], timeout=max(0, deadline - monotonic() - 0.1)
            )
            if pending:
                snapshot()
            await work
            return snapshot()
        finally:
            if not work.done():
                work.cancel()

    async def briefing_sections(
        self,
        request,
        *,
        now,
        base_date=None,
        plugin_ids=None,
        read_cache=True,
        persist=True,
    ):
        current = is_current_period(request.scope, request.period_key, now.date())
        providers = self.providers(request.scope)
        cards = []
        if read_cache and persist and not request.force_refresh:
            cards = self.cached(request.scope, request.period_key, current=current)
            # Backfill absent cards even after the edition rolls into history.
            missing = {pkg.id for pkg, _ in providers} - {
                card["plugin_id"] for card in cards
            }
            plugin_ids = missing if plugin_ids is None else missing & plugin_ids
        if plugin_ids is None or plugin_ids or request.force_refresh:
            cards = await self.collect(
                request,
                plugin_ids=plugin_ids,
                history_only=not current,
                base_date=base_date,
                persist=persist,
                providers=providers,
                generated_at=now.isoformat(timespec="seconds"),
            )
            if persist:
                cards = self.cached(request.scope, request.period_key, current=current)
        with storage.database() as db:
            return self.merge(db, request.scope, cards, is_current_period=current)


def pull_request(
    *,
    period_type,
    period_key,
    start_date,
    end_date,
    timezone_name="UTC",
    force_refresh=False,
    plugin_id=None,
    plugin_ids=None,
    history_only=False,
    base_date=None,
):
    """Translate the legacy host-side call to the SDK 1.4 request shape."""
    if plugin_id is not None:
        plugin_ids = {plugin_id} if plugin_ids is None else {plugin_id} & plugin_ids
    return DigestRequest(
        period_type,
        period_key,
        start_date,
        end_date,
        timezone_name,
        force_refresh=force_refresh,
    ), {
        "plugin_ids": plugin_ids,
        "history_only": history_only,
        "base_date": base_date,
    }


def collect_sync(*, loop, collect, timeout, **kwargs):
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        raise PluginError("简报同步收集必须在工作线程调用", 500)
    future = asyncio.run_coroutine_threadsafe(collect(**kwargs), loop)
    try:
        return future.result(timeout=timeout + 5.0)
    except TimeoutError:
        future.cancel()
        raise
