"""Read-only quota snapshots. Never infer a subscription from local token counts."""

import asyncio
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Lock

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
            "source": "本地 Codex · 自定义通道就绪（无外部限额接口）",
            "rings": [],
        }
    return {}


def deepseek(api_key=None):
    config.validate_deepseek_endpoint()
    base = config.DEEPSEEK_BASE_URL.removesuffix("/v1")
    r = httpx.get(
        base + "/user/balance",
        headers={"Authorization": "Bearer " + (api_key or config.DEEPSEEK_API_KEY)},
        timeout=6,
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


def fetch(key):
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
_refresh_lock = Lock()
_cache = {}
_generation = 0


def invalidate():
    global _generation
    with _lock:
        _generation += 1
        _cache.clear()
    events.publish("quotas")


def snapshots():
    # A slow CLI must not block a key change or publish pre-login observations.
    with _refresh_lock:
        while True:
            with _lock:
                if time.monotonic() < _cache.get("until", 0):
                    return _cache["data"]
                version = _generation
            keys = ["agy", "codex", "deepseek"]
            with ThreadPoolExecutor(3) as pool:
                data = dict(zip(keys, pool.map(fetch, keys), strict=True))
            with _lock:
                if version == _generation:
                    _cache.update(data=data, until=time.monotonic() + 60)
                    return data


def is_runner_quota_exhausted(provider):
    """Refresh stale data once for all providers. Unknown is not exhausted."""
    if provider == "dsh":
        from backend.runtime.adapters import dsh_config

        if not dsh_config.shared_balance():
            return False
        provider = "deepseek"
    if provider == "ollama":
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
