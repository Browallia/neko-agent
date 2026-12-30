"""Internal plugin package state and shared lifecycle predicates."""

from __future__ import annotations

import asyncio
import math
import os
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from backend.core import config
from backend.ops import server_runtime
from backend.plugins.manifest import EMPTY_SCHEMA, matches_config
from backend.plugins.sdk import HostRuntimeInfo

if TYPE_CHECKING:
    from fastapi import APIRouter

    from backend.plugins.daemon import ServiceSupervisor
    from backend.plugins.modules import PackageModules
    from backend.plugins.outbound_http import PluginHttpClient
    from backend.plugins.sdk import PluginBase

BUILTINS = config.PROJECT_ROOT / "plugins"
DELIVERY_WINDOW = 30 * 86400
LEASE = 180
FAILURE_LIMIT = 5
WEBHOOK_WINDOW = 60
BRIEFING_TIMEOUT = 3.0
BRIEFING_REFRESH_TIMEOUT = 12.0  # bounded late fill; never on the publication path
PLUGIN_HOST_PREFS_PREFIX = "plugin_host_prefs:"


@dataclass(frozen=True)
class PluginSkillRecord:
    canonical_slug: str
    slug: str
    plugin_id: str
    plugin_name: str
    path: str
    priority: int
    title: str
    trigger: str
    executor: str
    content: str
    updated_at: str


class PluginError(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


@dataclass
class Package:
    manifest: dict
    source: Path
    official: bool
    files: Mapping[str, bytes] = field(repr=False)
    fingerprint: str
    enabled: bool
    config: dict
    secrets: dict = field(repr=False)
    approved: bool = False
    added_grants: list[str] = field(default_factory=list)
    escalation: bool = False
    instance: PluginBase | None = None
    modules: PackageModules | None = None
    services: ServiceSupervisor | None = None
    origin: dict = field(default_factory=dict)
    worker: asyncio.Task | None = None
    unsubscribe: list = field(default_factory=list)
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    calls: set[asyncio.Task] = field(default_factory=set)
    active_streams: set[asyncio.Task] = field(default_factory=set)
    call_released: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    waiting_calls: int = 0
    control_calls: int = 0
    owner_turns: set[asyncio.Task] = field(default_factory=set, repr=False)
    router: APIRouter | None = None
    badge: dict = field(
        default_factory=lambda: dict(
            badge_count=0, badge_label="", badge_tone="attention"
        )
    )
    generation: object | None = field(default=None, repr=False)
    provider_drains: set[asyncio.Task] = field(default_factory=set)
    failures: int = 0
    broken: bool = False
    http_client: PluginHttpClient | None = field(default=None, repr=False)
    audit_warnings: tuple[str, ...] = ()
    audit_complete: bool = False
    theme_palettes: dict | None = field(default=None, repr=False)
    theme_uploads: dict = field(default_factory=dict, repr=False)
    theme_effects: dict = field(default_factory=dict, repr=False)
    theme_asset_types: dict | None = field(default=None, repr=False)

    @property
    def id(self):
        return self.manifest["id"]

    @property
    def schema(self):
        return self.manifest.get("config_schema", EMPTY_SCHEMA)

    @property
    def timeout(self):
        return self.manifest["runtime"].get("timeout_sec", 15)

    def missing(self):
        required = self.schema.get("required", [])
        values = self.config | self.secrets
        return [
            key
            for key, spec in self.schema.get("properties", {}).items()
            if (
                (key in required and key not in values)
                or (
                    (condition := spec.get("x-required-when"))
                    and matches_config(condition, self.config)
                    and (
                        key not in values
                        or (isinstance(values[key], str) and not values[key].strip())
                    )
                )
            )
        ]

    @property
    def is_static_theme(self):
        return self.manifest["runtime"]["type"] == "static_theme"

    @property
    def module_name(self):
        if self.is_static_theme:
            return ""
        module = self.manifest["runtime"]["entry"].split(":")[0]
        return f"{self.modules.namespace}.{module}" if self.modules else ""

    def actions(self):
        return {
            action["id"]: action
            for slot in self.manifest.get("ui_slots", [])
            if slot["slot"] in {"settings.panel", "settings.status_card"}
            for action in slot.get("actions", [])
        }


def is_package_active(package: Package, *, require_config: bool = True) -> bool:
    return (
        package.enabled
        and not package.broken
        and package.failures < FAILURE_LIMIT
        and (not require_config or not package.missing())
    )


def is_package_ready(package: Package, *, require_config: bool = True) -> bool:
    return package.instance is not None and is_package_active(package, require_config=require_config)


def make_runtime_info(token, bind_host, bind_port, trusted_lan):
    # Length and character distribution are a heuristic for generated tokens.
    folded = token.casefold()
    frequencies = Counter(folded)
    estimated_bits = sum(
        count * math.log2(len(folded) / count) for count in frequencies.values()
    )
    predictable = "abcdefghijklmnopqrstuvwxyz0123456789"
    strong = (
        len(token) >= 24
        and estimated_bits >= 80
        and not any(
            folded == folded[:period] * (len(folded) // period)
            for period in range(1, len(folded) // 2 + 1)
            if len(folded) % period == 0
        )
        and not any(
            predictable[i : i + 12] in folded for i in range(len(predictable) - 11)
        )
    )
    return HostRuntimeInfo(
        bool(token),
        ("strong" if strong else "weak") if token else "none",
        bind_host or os.getenv("HOST") or server_runtime.DEFAULT_HOST,
        int(
            bind_port
            if bind_port is not None
            else (os.getenv("PORT") or server_runtime.DEFAULT_PORT)
        ),
        trusted_lan,
    )
