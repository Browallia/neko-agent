"""Read-only quota snapshots. Never infer a subscription from local token counts."""

import asyncio
import json
import logging
import re
import subprocess
import time
from concurrent.futures import Future
from datetime import UTC, datetime
from threading import Lock, Thread

import httpx

from backend.core import config, events


def agy():
    raw = subprocess.run(
        [config.AGY_BIN, "usage", "--json"], capture_output=True, timeout=5, check=True
    )
    groups = json.loads(raw.stdout)["command"]["data"]["groups"]
    return {
        "source": "订阅 · 按模型组共享",
        "rings": [
            {
                "label": g["name"].replace(" Models", "").replace(" models", "")
                + " · "
                + b["window"],
                "percent": round(100 * b["remaining_fraction"]),
                "remaining_percent": 100 * b["remaining_fraction"],
                "reset": b.get("reset_time"),
            }
            for g in groups
            for b in g["buckets"]
        ],
    }


async def codex_limits():
    from backend.runtime.adapters.codex import CodexAppServerAdapter

    return await CodexAppServerAdapter().rate_limits()


def codex():
    payload = asyncio.run(codex_limits())
    data = payload.get("rateLimits") if isinstance(payload, dict) else None
    if isinstance(data, dict):
        rings = []
        for key in ("primary", "secondary"):
            b = data.get(key)
            if b:
                rings.append(
                    {
                        "label": f"{b['windowDurationMins'] / 60:g}h",
                        "percent": 100 - b["usedPercent"],
                        "reset": datetime.fromtimestamp(b["resetsAt"], UTC).isoformat()
                        if b.get("resetsAt")
                        else None,
                    }
                )
        if rings:
            return {
                "source": "订阅 · " + str(data.get("planType") or "Codex").title(),
                "rings": rings,
            }
    if isinstance(payload, dict) and payload.get("custom_provider_ready"):
        return {
            "source": "本地 Codex · 自定义通道就绪",
            "rings": [],
        }
    return {}


def deepseek(api_key=None, *, timeout=6):
    config.validate_deepseek_endpoint()
    base = config.DEEPSEEK_BASE_URL.removesuffix("/v1")
    r = httpx.get(
        base + "/user/balance",
        headers={"Authorization": "Bearer " + (api_key or config.DEEPSEEK_API_KEY)},
        timeout=timeout,
        trust_env=False,
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data.get("is_available"), bool) or not isinstance(
        data.get("balance_infos"), list
    ):
        raise ValueError("余额响应格式不正确")
    if any(
        not re.fullmatch("[A-Z]{3}", b["currency"])
        or not re.fullmatch(r"-?\d{1,15}(?:\.\d{1,12})?", str(b["total_balance"]))
        for b in data["balance_infos"]
    ):
        raise ValueError("余额响应格式不正确")
    return {
        "is_available": data["is_available"],
        "source": "余额 API · " + ("可用" if data["is_available"] else "不可用"),
        "rings": [
            {"label": b["currency"], "amount": b["total_balance"]}
            for b in data["balance_infos"]
        ],
    }


def _extra_ring(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("label"), str):
        return None
    ring = {"label": raw["label"]}
    percent = raw.get("percent")
    if type(percent) in (int, float) and 0 <= percent <= 100:
        ring["percent"] = percent
        remaining = raw.get("remaining_percent")
        if type(remaining) in (int, float) and 0 <= remaining <= 100:
            ring["remaining_percent"] = remaining
        if isinstance(raw.get("reset"), str):
            ring["reset"] = raw["reset"]
    elif re.fullmatch(r"-?\d{1,15}(?:\.\d{1,12})?", str(raw.get("amount"))):
        ring["amount"] = str(raw["amount"])
    else:
        return None
    return ring


def _extra_card(item):
    status = item.get("status")
    rings = item.get("rings")
    card = {
        "kind": "extra",
        "title": item["title"],
        "badge_status": status if status in ("ready", "logged_out", "unconfigured") else "error",
        "source": item.get("source") if isinstance(item.get("source"), str) else "",
        "at": item.get("at") if isinstance(item.get("at"), str) else None,
        "rings": [r for raw in rings if (r := _extra_ring(raw))] if isinstance(rings, list) else [],
    }
    url = item.get("manage_url")
    if isinstance(url, str):
        match = re.fullmatch(
            r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})/[^\s\\\x00-\x1f]*", url
        )
        if match and 0 < int(match[1]) <= 65535:
            card["manage_url"] = url
    return card


def custom_codex_quotas() -> dict[str, dict]:
    provider = config.codex_provider()
    if not provider:
        return {}
    try:
        response = httpx.get(
            provider["base_url"].rstrip("/") + "/quotas", timeout=8, trust_env=False
        )
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError, OSError, RecursionError):
        return {}
    if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
        return {}
    cards = {}
    sources = payload.get("sources")
    items = [payload.get("provider")]
    if isinstance(sources, list):
        items.extend(sources)
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            continue
        if index == 0:
            cards["codex_provider"] = _extra_card(item)
        elif isinstance(item.get("id"), str) and item["id"].strip():
            cards["api_source:" + item["id"]] = _extra_card(item)
    return cards


def copilot():
    from backend.runtime import copilot_catalog

    stats = copilot_catalog.read_usage_stats()
    rings = []
    for key, unit in (("ai_credits", "AI Credits"), ("premium_requests", "Premium")):
        amount = stats.get(key)
        if type(amount) in (float, int) and amount > 0:
            rings.append({"label": f"累计 {unit}", "usage_unit": unit, "amount": f"{amount:g}"})
    return {
        "source": "GitHub Copilot · 本地累计用量",
        "cumulative": True,
        "quota_exhaustion_supported": False,
        "rings": rings,
        "usage": stats,
    }


def fetch(key):
    if key == "copilot":
        from backend.runtime.adapters import copilot as copilot_adapter

        exe = copilot_adapter.copilot_binary()
        try:
            fn, configured = copilot, exe and copilot_adapter._copilot_launch_prefix(exe)
        except copilot_adapter.CopilotFailure as exc:
            return {"source": "GitHub Copilot", "notice": exc.user_message()}
    else:
        fn, configured = {
            "agy": (agy, config.AGY_BIN),
            "codex": (codex, config.CODEX_BIN),
            "deepseek": (deepseek, config.DEEPSEEK_API_KEY),
        }[key]
    if not configured:
        return {"source": "未配置"}
    try:
        snapshot = fn()
        if snapshot:
            snapshot.setdefault("at", datetime.now(UTC).isoformat())
            return snapshot
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        subprocess.SubprocessError,
        httpx.HTTPError,
    ):
        pass
    return {"source": "暂未取得额度"}


_lock = Lock()
_refreshing = False
_QUOTA_SOURCES = ("agy", "codex", "deepseek")
_SNAPSHOT_SOURCES = ("agy", "codex", "copilot", "deepseek")
_cache = {}
_generation = 0


def invalidate():
    global _generation
    with _lock:
        _generation += 1
        _cache.clear()
    events.publish("quotas")


def _probe_quotas():
    # ThreadPoolExecutor joins its workers at interpreter exit, even from a daemon.
    probes = [(fetch, (key,)) for key in _SNAPSHOT_SOURCES] + [(custom_codex_quotas, ())]
    results = []
    workers = []

    def probe(result, fn, args):
        try:
            result.set_result(fn(*args))
        except BaseException as exc:
            result.set_exception(exc)

    try:
        for fn, args in probes:
            result = Future()
            worker = Thread(target=probe, args=(result, fn, args), name="quota-probe", daemon=True)
            worker.start()
            workers.append(worker)
            results.append(result)
    finally:
        for worker in workers:
            worker.join()
    *sources, extras = results
    data = dict(zip(_SNAPSHOT_SOURCES, (result.result() for result in sources), strict=True))
    data.update(extras.result())
    return data


def _refresh(version):
    global _refreshing
    released = False
    try:
        while True:
            try:
                data = _probe_quotas()
            except Exception:
                logging.getLogger(__name__).warning("Quota refresh unavailable")
                data = None
            with _lock:
                if version != _generation:
                    # Credentials changed during the probes. Never publish that generation.
                    version = _generation
                    continue
                if data is not None:
                    _cache["data"] = data
                _cache["until"] = time.monotonic() + 60
                _refreshing = False
                released = True
                break
    finally:
        # Do not clear a successor's flag if this refresh already released its claim.
        if not released:
            with _lock:
                _refreshing = False
    if data is not None:
        events.publish("quotas")


def snapshots():
    """Serve the previous observation (unknown on cold start); refresh once off-path."""
    global _refreshing
    with _lock:
        if not _refreshing and time.monotonic() >= _cache.get("until", 0):
            Thread(target=_refresh, args=(_generation,), name="quota-refresh", daemon=True).start()
            _refreshing = True
        return _cache.get("data", {})


def is_runner_quota_exhausted(provider):
    """Only runners with a quota source can be exhausted. Unknown is not exhausted."""
    if provider == "copilot":
        # ACP reports cumulative usage, not remaining quota or a verified limit signal.
        return False
    if provider == "dsh":
        from backend.runtime.adapters import dsh_config

        if not dsh_config.shared_balance():
            return False
        provider = "deepseek"
    if provider not in _QUOTA_SOURCES:
        return False
    snapshot = snapshots().get(provider, {})
    rings = snapshot.get("rings", [])
    if provider == "deepseek":
        try:
            return (
                snapshot.get("is_available") is False
                or bool(rings)
                and all(float(r["amount"]) <= 0 for r in rings)
            )
        except (ValueError, KeyError, TypeError):
            return False
    return any(r.get("remaining_percent", r.get("percent", 100)) <= 0 for r in rings)
