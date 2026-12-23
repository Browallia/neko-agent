"""Plugin provider topology. All I/O runs on the plugin lifecycle event loop."""

import asyncio
import logging
import re
import time
from collections.abc import Mapping
from contextlib import aclosing, suppress
from dataclasses import asdict, dataclass, field, replace
from threading import RLock
from types import MappingProxyType
from typing import Any

from backend.core import events
from backend.plugins import secrets
from backend.plugins.sdk import (
    BUILTIN_PROVIDER_IDS,
    PROVIDER_ID_RE,
    ModelDescriptor,
    ProviderDescriptor,
    ProviderHealth,
    RuntimeProvider,
)


class ManagedAdapter:
    """Keep an in-flight stream alive when its registration is retired."""

    def __init__(self, provider, result_hook):
        self.inner = provider.create_runner()
        self.owner_loop = asyncio.get_running_loop()
        self.provider = provider
        self.result_hook = result_hook
        self.lock = RLock()
        self.active = 0
        self.retired = False
        self.cleanup = None

    def __getattr__(self, key):
        return getattr(self.inner, key)

    async def stream(self, turn, cancel_event=None):
        from backend.runtime.adapters.base import RuntimeFailure

        with self.lock:
            if self.retired:
                raise RuntimeFailure("执行器已停用")
            self.active += 1
        try:
            async with aclosing(self.inner.stream(turn, cancel_event)) as stream:
                async for event in stream:
                    yield replace(
                        event,
                        value=secrets.redact_data(event.value),
                        meta=secrets.redact_data(event.meta),
                    )
        except Exception as exc:
            if self.result_hook:
                self.owner_loop.call_soon_threadsafe(self.result_hook, False)
            if isinstance(exc, RuntimeFailure):
                raise RuntimeFailure(secrets.redact(str(exc))) from None
            raise RuntimeFailure("插件执行器请求失败") from None
        else:
            if self.result_hook:
                self.owner_loop.call_soon_threadsafe(self.result_hook, True)
        finally:
            with self.lock:
                self.active -= 1
                if self.retired and not self.active:
                    self.owner_loop.call_soon_threadsafe(
                        lambda: asyncio.create_task(self._close())
                    )

    async def _close(self):
        with suppress(Exception):
            await asyncio.wait_for(self.provider.aclose(), 5)
        if self.cleanup:
            await self.cleanup()

    async def retire(self, cleanup):
        with self.lock:
            self.retired = True
            self.cleanup = cleanup
            if self.active:
                return
        await self._close()


@dataclass(frozen=True)
class RegisteredProvider:
    plugin_id: str
    descriptor: ProviderDescriptor
    provider: RuntimeProvider
    adapter: Any
    models: tuple[ModelDescriptor, ...] = ()
    health: ProviderHealth = ProviderHealth(False, "unconfigured")
    refreshed_at: float = 0
    profiles: Any = None
    model_by_id: Mapping[str, ModelDescriptor] = field(
        default_factory=lambda: MappingProxyType({})
    )

    @property
    def provider_id(self):
        return self.descriptor.provider_id


class RuntimeProviderRegistry:
    def __init__(self):
        self._lock = RLock()
        self._entries = {}
        self._retired_ids = {}
        self._pollers = {}
        self._refreshes = {}
        self._draining = {}

    def get(self, pid):
        with self._lock:
            return self._entries.get(pid)

    def snapshot(self):
        with self._lock:
            return self._entries.copy()

    def was_removed(self, pid):
        with self._lock:
            return pid not in self._entries and pid in self._retired_ids

    def known_provider_ids(self):
        return BUILTIN_PROVIDER_IDS | self.snapshot().keys()

    def available_routes(self):
        from backend.runtime.runners import _builtin_routes

        return _builtin_routes() | self.plugin_routes()

    def plugin_routes(self, *, main=False):
        return {
            pid: [m.id for m in r.models]
            for pid, r in self.snapshot().items()
            if r.health.available
            and r.models
            and (
                r.descriptor.capabilities.supports_main_chat
                if main
                else r.descriptor.capabilities.supports_subtasks
            )
        }

    def public_providers(self):
        return {
            pid: {
                **asdict(r.descriptor),
                "id": pid,
                "name": r.descriptor.display_name,
                "default_model": r.descriptor.default_model
                or next((m.id for m in r.models), ""),
                "origin": "plugin",
                "color": r.descriptor.badge_color,
                "status": r.health.status,
                "notice": r.health.detail,
                "plugin_id": r.plugin_id,
                "health": asdict(r.health),
                "models": [m.id for m in r.models],
            }
            for pid, r in self.snapshot().items()
        }

    def is_known_provider(self, pid):
        return pid in self.known_provider_ids()

    def get_adapter(self, pid):
        from backend.runtime.adapters.registry import _ADAPTERS

        r = self.get(pid)
        return r.adapter if r else _ADAPTERS.get(pid)

    def get_descriptor(self, pid):
        r = self.get(pid)
        return r.descriptor if r else None

    def supported_efforts(self, pid, model):
        m = self.model(pid, model)
        return m.reasoning_efforts if m else ()

    def context_window(self, pid, model):
        m = self.model(pid, model)
        return m.context_window if m else None

    def is_profile(self, pid):
        r = self.get(pid)
        return bool(r and r.descriptor.capabilities.execution_kind == "codex_profile")

    def model(self, pid, model):
        r = self.get(pid)
        return r.model_by_id.get(model) if r else None

    async def sync_plugin(
        self, package, instance, on_result=None, is_current=lambda: True
    ):
        spec = package.manifest.get("runtime_providers", {})
        providers = await asyncio.wait_for(
            instance.get_runtime_providers(), package.timeout
        )
        if not is_current():
            return
        if len(providers) > spec.get("max_instances", 16):
            raise ValueError("too many providers")
        entries = {}
        for provider in providers:
            desc = provider.descriptor()
            pid = desc.provider_id
            old = self.get(pid) if isinstance(pid, str) else None
            if (
                not isinstance(pid, str)
                or desc.capabilities.execution_kind not in ("api", "codex_profile")
                or not PROVIDER_ID_RE.fullmatch(pid)
                or pid in BUILTIN_PROVIDER_IDS
                or pid in entries
                or old
                and old.plugin_id != package.id
                or desc.badge_color
                and not re.fullmatch(r"#[0-9a-fA-F]{6}", desc.badge_color)
                or desc.capabilities.execution_kind == "codex_profile"
                and not spec.get("supports_codex_profile")
            ):
                logging.warning("Rejected provider declaration in %s", package.id)
                continue
            entries[pid] = (
                old
                if old and old.provider is provider
                else RegisteredProvider(
                    package.id,
                    desc,
                    provider,
                    ManagedAdapter(provider, on_result),
                    profiles=getattr(
                        getattr(instance, "ctx", None), "codex_profiles", None
                    ),
                )
            )
        retired = self.detach(package.id, keep=entries)
        with self._lock:
            self._entries.update(entries)
        for pid in entries:
            if pid not in self._pollers:
                self._pollers[pid] = asyncio.create_task(self._poll(pid))
        await self.close(retired)
        events.publish("providers", package.id)

    async def _poll(self, pid):
        while True:
            await self.refresh_provider(pid)
            r = self.get(pid)
            ttl = getattr(r.provider, "refresh_interval", 60) if r else 60
            await asyncio.sleep(max(1, min(3600, ttl)) if type(ttl) is int else 60)

    async def refresh_provider(self, pid):
        r = self.get(pid)
        if not r:
            raise KeyError(pid)
        task = self._refreshes.get(pid)
        if not task:
            task = self._refreshes[pid] = asyncio.create_task(self._refresh(pid, r))

            def forget(done):
                if self._refreshes.get(pid) is done:
                    self._refreshes.pop(pid)

            task.add_done_callback(forget)
        return await asyncio.shield(task)

    async def _refresh(self, pid, r):
        models = r.models
        try:
            async with asyncio.timeout(5):
                candidate = tuple(await r.provider.list_models())
                if any(
                    not isinstance(m, ModelDescriptor)
                    or not isinstance(m.id, str)
                    or not m.id
                    or len(m.id) > 160
                    for m in candidate
                ):
                    raise ValueError("invalid model descriptor")
                health = await r.provider.health_check()
                health = ProviderHealth(
                    health.available,
                    health.status,
                    secrets.redact(health.detail),
                    health.auth_required,
                )
                models = candidate
        except Exception:
            health = ProviderHealth(
                bool(models and r.health.available), "degraded", "刷新失败"
            )
        with self._lock:
            if self._entries.get(pid) is r:
                self._entries[pid] = replace(
                    r,
                    models=models,
                    model_by_id=MappingProxyType({m.id: m for m in models}),
                    health=health,
                    refreshed_at=time.monotonic(),
                )
        events.publish("providers", r.plugin_id)
        return health

    def detach(self, plugin_id, keep=None):
        retired = []
        with self._lock:
            for pid, r in list(self._entries.items()):
                if r.plugin_id != plugin_id or (keep or {}).get(pid) is r:
                    continue
                del self._entries[pid]
                self._retired_ids[pid] = True
                if len(self._retired_ids) > 256:
                    self._retired_ids.pop(next(iter(self._retired_ids)))
                for tasks in (self._pollers, self._refreshes):
                    if task := tasks.pop(pid, None):
                        task.cancel()
                        self._draining.setdefault(id(r), []).append(task)
                retired.append(r)
        if retired:
            events.publish("providers", plugin_id)
        return retired

    async def remove_plugin(self, plugin_id):
        await self.close(self.detach(plugin_id))

    async def close(self, retired):
        for r in retired:
            await asyncio.gather(*self._draining.pop(id(r), ()), return_exceptions=True)

            async def cleanup(entry=r):
                pid = entry.descriptor.provider_id
                new = self.get(pid)
                if (
                    entry.profiles
                    and entry.descriptor.capabilities.execution_kind == "codex_profile"
                    and not (
                        new
                        and new.plugin_id == entry.plugin_id
                        and self.is_profile(pid)
                    )
                ):
                    await entry.profiles.cleanup_profile(pid)

            await r.adapter.retire(cleanup)


registry = RuntimeProviderRegistry()
