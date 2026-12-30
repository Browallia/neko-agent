"""Plugin provider topology. All I/O runs on the plugin lifecycle event loop."""

import asyncio
import logging
import re
import time
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import aclosing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from functools import cache
from threading import RLock
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from backend.core import events
from backend.plugins import secrets
from backend.plugins.manifest import AUX_HINTS, valid_auxiliary
from backend.plugins.sdk import (
    BUILTIN_PROVIDER_IDS,
    PROVIDER_ID_RE,
    ModelDescriptor,
    ProviderCapabilities,
    ProviderDescriptor,
    ProviderHealth,
    RuntimeProvider,
)
from backend.runtime.request_errors import ModelFailure, RuntimeRequestRejected


class ManagedAdapter:
    """Own the producer task even while a consumer is paused between yields."""

    def __init__(self, provider, result_hook):
        self.owner_loop = asyncio.get_running_loop()
        self.provider = provider
        self.result_hook = result_hook
        self.lock = RLock()
        self.streams = {}
        self.retired = False
        self.inner = None

    def bind_runner(self):
        # Construct only after discovery, on the lifecycle loop. Existing turns
        # keep their runner while new turns see the refreshed model catalog.
        runner = self.provider.create_runner()
        with self.lock:
            self.inner = runner

    def __getattr__(self, key):
        return getattr(self.inner, key)

    def _result(self, ok):
        if self.result_hook and not self.retired:
            with suppress(RuntimeError):  # Host loop may already have shut down.
                self.owner_loop.call_soon_threadsafe(self.result_hook, ok)

    async def stream(self, turn, cancel_event=None):
        from backend.runtime.adapters.base import RuntimeFailure

        loop = asyncio.get_running_loop()
        cancel = asyncio.Event()
        queue = asyncio.Queue(maxsize=1)
        drained = Future()

        async def pump():
            async with aclosing(runner.stream(turn, cancel)) as source:
                async for event in source:
                    await queue.put(
                        replace(
                            event,
                            value=secrets.redact_data(event.value),
                            meta=secrets.redact_data(event.meta),
                        )
                    )

        def stop():
            if not cancel.is_set():
                cancel.set()
                task.cancel()

        async def relay():
            await cancel_event.wait()
            stop()

        def finished(_):
            if watcher:
                watcher.cancel()
            with self.lock:
                self.streams.pop(drained, None)
            drained.set_result(None)

        with self.lock:
            if self.retired:
                raise RuntimeFailure("执行器已停用")
            runner = self.inner
            if runner is None:
                raise RuntimeFailure("执行器尚未就绪")
            task = loop.create_task(pump())
            watcher = loop.create_task(relay()) if cancel_event else None
            task.add_done_callback(finished)
            self.streams[drained] = (loop, stop)
            if cancel_event and cancel_event.is_set():
                stop()
        read = None
        try:
            while not task.done() or not queue.empty():
                if cancel.is_set() or self.retired:
                    raise asyncio.CancelledError
                read = loop.create_task(queue.get())
                await asyncio.wait((task, read), return_when=asyncio.FIRST_COMPLETED)
                if not read.done():
                    break
                if cancel.is_set() or self.retired:
                    raise asyncio.CancelledError
                yield read.result()
            await task
        except Exception as exc:
            self._result(False)
            if isinstance(exc, ModelFailure):
                raise ModelFailure(exc.kind) from None
            if isinstance(exc, RuntimeRequestRejected):
                raise RuntimeRequestRejected(
                    secrets.redact(str(exc)), invalid_history=exc.invalid_history,
                ) from None
            if isinstance(exc, RuntimeFailure):
                raise RuntimeFailure(secrets.redact(str(exc))) from None
            raise RuntimeFailure("插件执行器请求失败") from None
        else:
            self._result(True)
        finally:
            stop()
            if read:
                read.cancel()
            await asyncio.gather(
                task, *(t for t in (read, watcher) if t), return_exceptions=True
            )

    def stop(self):
        with self.lock:
            self.retired = True
            for loop, stop in self.streams.values():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(stop)

    async def retire(self, cleanup):
        self.stop()
        with self.lock:
            drains = [
                asyncio.wrap_future(done)
                for done, (loop, _) in self.streams.items()
                if not loop.is_closed()
            ]
        await asyncio.gather(*drains)
        with suppress(Exception):
            await asyncio.wait_for(self.provider.aclose(), 5)
        await cleanup()


@dataclass(frozen=True)
class RegisteredProvider:
    plugin_id: str
    descriptor: ProviderDescriptor
    provider: RuntimeProvider | None  # MCP routing metadata has no live provider.
    adapter: Any
    models: tuple[ModelDescriptor, ...] = ()
    health: ProviderHealth = ProviderHealth(False, "unconfigured")
    refreshed_at: float = 0
    aux_failures: int = 0
    aux_retry_at: float = 0
    failures: int = 0
    retry_at: float = 0
    profiles: Any = None
    model_by_id: Mapping[str, ModelDescriptor] = field(
        default_factory=lambda: MappingProxyType({})
    )

    @property
    def provider_id(self):
        return self.descriptor.provider_id


class _Route(BaseModel):
    model_config = ConfigDict(strict=True)

    available: bool
    supports_main_chat: bool
    supports_subtasks: bool
    supports_auxiliary: bool = False
    aux_priority: int = 0
    aux_timeout_sec: float = 10
    cost_class: str = "normal"
    latency_class: str = "normal"
    execution_kind: str
    default_model: str
    models: dict[str, list[str]]  # model ID -> reasoning efforts

    def entry(self, pid):
        capabilities = ProviderCapabilities(
            supports_main_chat=self.supports_main_chat,
            supports_subtasks=self.supports_subtasks,
            supports_auxiliary=self.supports_auxiliary,
            aux_priority=self.aux_priority, aux_timeout_sec=self.aux_timeout_sec,
            cost_class=self.cost_class, latency_class=self.latency_class,
            execution_kind=self.execution_kind,
        )
        models = {
            mid: ModelDescriptor(mid, reasoning_efforts=tuple(efforts))
            for mid, efforts in self.models.items()
        }
        return RegisteredProvider(
            plugin_id="",
            descriptor=ProviderDescriptor(
                pid, pid, capabilities=capabilities, default_model=self.default_model
            ),
            provider=None,
            adapter=None,
            models=tuple(models.values()),
            model_by_id=MappingProxyType(models),
            health=ProviderHealth(
                self.available, "ready" if self.available else "unavailable"
            ),
        )


class _RoutingSnapshot(BaseModel):
    providers: dict[str, _Route]
    removed: list[str]


class RuntimeProviderRegistry:
    def __init__(self):
        self._lock = RLock()
        self._entries = {}
        self._retired_ids = {}
        self._pollers = {}
        self._refreshes = {}
        self._draining = {}
        self._remote = ContextVar("remote_routes", default=None)

    def routing_snapshot(self):
        # Allowlist routing fields only. Never serialize providers, profiles or diagnostics.
        with self._lock:
            entries = self._entries.copy()
            removed = list(self._retired_ids.keys() - entries.keys())
        providers = {}
        for pid, entry in entries.items():
            caps = entry.descriptor.capabilities
            providers[pid] = {
                "available": entry.health.available,
                "supports_main_chat": caps.supports_main_chat,
                "supports_subtasks": caps.supports_subtasks,
                "supports_auxiliary": caps.supports_auxiliary is True and max(entry.retry_at, entry.aux_retry_at) <= time.monotonic(),
                **({k: getattr(caps, k) for k in ("aux_priority", "aux_timeout_sec", "cost_class", "latency_class")}
                   if caps.supports_auxiliary else {}),
                "execution_kind": caps.execution_kind,
                "default_model": entry.descriptor.default_model,
                "models": {m.id: list(m.reasoning_efforts) for m in entry.models},
            }
        return secrets.redact_data({"providers": providers, "removed": removed})

    @contextmanager
    def remote_routes(self, fetch):
        """Lazy, consistent view for one MCP call, never installed in live entries."""

        @cache
        def load():
            try:
                data = _RoutingSnapshot.model_validate(fetch())
            except ValidationError:
                return None  # Older host or unavailable bridge: use local routes.
            entries = {
                pid: route.entry(pid)
                for pid, route in data.providers.items()
                if PROVIDER_ID_RE.fullmatch(pid) and pid not in BUILTIN_PROVIDER_IDS
            }
            return entries, frozenset(data.removed)

        token = self._remote.set(load)
        try:
            yield
        finally:
            self._remote.reset(token)

    def get(self, pid):
        if (load := self._remote.get()) and (view := load()):
            return view[0].get(pid)
        with self._lock:
            return self._entries.get(pid)

    def snapshot(self):
        if (load := self._remote.get()) and (view := load()):
            return view[0].copy()
        with self._lock:
            return self._entries.copy()

    def was_removed(self, pid):
        if (load := self._remote.get()) and (view := load()):
            return pid in view[1]
        with self._lock:
            return pid not in self._entries and pid in self._retired_ids

    def known_provider_ids(self):
        return BUILTIN_PROVIDER_IDS | self.snapshot().keys()

    def available_routes(self):
        from backend.runtime.runners import _builtin_routes

        return _builtin_routes() | self.plugin_routes()

    def auxiliary_routes(self, *, allow_cli=False):
        rank = {"low": 0, "fast": 0, "high": 2, "slow": 2}

        def order(item):
            caps = item[1].descriptor.capabilities
            return -caps.aux_priority, rank.get(caps.cost_class, 1), rank.get(caps.latency_class, 1)

        return {
            pid: [m.id for m in r.models]
            for pid, r in sorted(self.snapshot().items(), key=order)
            if r.health.available and r.models and max(r.retry_at, r.aux_retry_at) <= time.monotonic()
            and getattr(r.descriptor.capabilities, "supports_auxiliary", False) is True
            and (allow_cli or r.descriptor.capabilities.execution_kind == "api")
        }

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

    def main_selectable(self, pid):
        entry = self.get(pid)
        return pid in BUILTIN_PROVIDER_IDS or bool(
            entry
            and entry.descriptor.capabilities.supports_main_chat
            and entry.health.available
            and entry.models
        )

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

    def supports_vision(self, pid: str, model: str = "") -> bool:
        if pid in ("codex", "copilot"):
            return self.get_adapter(pid).supports_vision(model)
        if pid in ("agy", "claude", "dsh", "ollama"):
            return True
        entry = self.get(pid)
        if entry is None:
            return False
        caps = entry.descriptor.capabilities
        if caps.execution_kind == "codex_profile":
            # Snapshot the bound runner once; a refresh can replace it concurrently.
            runner = getattr(entry.adapter, "inner", None)
            check = getattr(runner, "supports_vision", None)
            return check(model) if callable(check) else True
        if caps.execution_kind == "api":
            descriptor = entry.model_by_id.get(model)
            # False is also the SDK default for older plugins. It cannot veto
            # a provider-level opt-in when the catalog has no model-level flag.
            return bool(caps.supports_vision or (descriptor and descriptor.supports_vision))
        return False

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
        descriptors = {}
        for provider in providers:
            desc = provider.descriptor()
            pid = desc.provider_id
            old = self.get(pid) if isinstance(pid, str) else None
            if (
                not isinstance(pid, str)
                or not valid_auxiliary(asdict(desc.capabilities))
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
            # Manifest may restrict an instance but cannot grant consent on its behalf.
            overrides = {k: spec[k] for k in AUX_HINTS if k in spec}
            if spec.get("supports_auxiliary") is False:
                overrides["supports_auxiliary"] = False
            if overrides:
                desc = replace(desc, capabilities=replace(desc.capabilities, **overrides))
            descriptors[pid] = desc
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
        with self._lock:
            retired = self.detach(package.id, keep=entries)
            for pid, entry in entries.items():
                if entry.descriptor != descriptors[pid]:
                    entries[pid] = replace(entry, descriptor=descriptors[pid], failures=0, retry_at=0)
            self._entries.update(entries)
            initial = [pid for pid in entries if pid not in self._pollers]
            for pid in initial:
                self._pollers[pid] = asyncio.create_task(self._poll(pid))
        await self.close(retired)
        # A config-only change (including a rotated vault key) may reuse a provider.
        await asyncio.gather(
            *(self.refresh_provider(pid, force=True) for pid in entries if self.get(pid))
        )
        events.publish("providers", package.id)

    async def _poll(self, pid):
        while r := self.get(pid):
            ttl = getattr(r.provider, "refresh_interval", 60)
            await asyncio.sleep(max(1, min(3600, ttl)) if type(ttl) is int else 60)
            await self.refresh_provider(pid)

    def auxiliary_result(self, entry, ok):
        # A static catalog may report healthy even when inference is down.
        with self._lock:
            current = self._entries.get(entry.provider_id)
            if current and current.adapter is entry.adapter:
                failures = 0 if ok else current.aux_failures + 1
                self._entries[entry.provider_id] = replace(current, aux_failures=failures,
                    aux_retry_at=time.monotonic() + 600 if failures >= 2 else 0)

    async def refresh_provider(self, pid, *, force=False):
        entry = self.get(pid)
        if not entry:
            raise KeyError(pid)
        owner = entry.adapter.owner_loop
        if asyncio.get_running_loop() is not owner:
            request = self.refresh_provider(pid, force=force)
            try:
                future = asyncio.run_coroutine_threadsafe(request, owner)
            except RuntimeError:
                request.close()
                raise KeyError(pid) from None
            return await asyncio.wrap_future(future)
        while True:
            with self._lock:
                r = self._entries.get(pid)
                if not r:
                    raise KeyError(pid)
                task = self._refreshes.get(pid)
                if not task:
                    if force:
                        r = self._entries[pid] = replace(r, retry_at=0, failures=0, aux_failures=0, aux_retry_at=0)
                    task = self._refreshes[pid] = asyncio.create_task(
                        self._refresh(pid, r)
                    )

                    def forget(done):
                        with self._lock:
                            if self._refreshes.get(pid) is done:
                                self._refreshes.pop(pid)

                    task.add_done_callback(forget)
            try:
                health = await asyncio.shield(task)
                current = self.get(pid)
                if current and current.adapter is r.adapter:
                    return health
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not task.cancelled():
                    raise
                # Detach cancelled the flight, not its waiter. Retry the current generation.

    async def _refresh(self, pid, r):
        if r.retry_at > time.monotonic():
            return r.health
        models = r.models
        try:
            # Discovery (5s HTTP) and an app-server cold probe (8s) run in series.
            async with asyncio.timeout(16):
                candidate = tuple(await r.provider.list_models())
                if any(
                    not isinstance(m, ModelDescriptor)
                    or not isinstance(m.id, str)
                    or not m.id
                    or len(m.id) > 160
                    for m in candidate
                ):
                    raise ValueError("invalid model descriptor")
                if not models:
                    models = candidate
                try:
                    health = await r.provider.health_check()
                except Exception:
                    if r.refreshed_at or not candidate:
                        raise
                    # No last-known-good health yet. Retry a transient first probe
                    # within the same bounded budget; explicit auth failures stay closed.
                    health = await r.provider.health_check()
                health = ProviderHealth(
                    health.available,
                    health.status,
                    secrets.redact(health.detail),
                    health.auth_required,
                )
                if candidate and (
                    r.adapter.inner is None
                    or health.available
                    and candidate != r.models
                ):
                    r.adapter.bind_runner()
                if health.available:
                    models = candidate
        except Exception:
            health = ProviderHealth(
                bool(models and r.health.available), "degraded", "刷新失败"
            )
        with self._lock:
            current = self._entries.get(pid)
            if current and current.adapter is r.adapter and current.descriptor == r.descriptor:
                r = current
                failures = 0 if health.available and health.status != "degraded" else r.failures + 1
                self._entries[pid] = replace(
                    r,
                    failures=failures,
                    retry_at=time.monotonic() + 600 if failures >= 2 else 0,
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
                r.adapter.stop()
                del self._entries[pid]
                self._retired_ids[pid] = True
                if len(self._retired_ids) > 256:
                    self._retired_ids.pop(next(iter(self._retired_ids)))
                for tasks in (self._pollers, self._refreshes):
                    if task := tasks.pop(pid, None):
                        # Synchronous detach may originate outside the owner loop.
                        with suppress(RuntimeError):
                            task.get_loop().call_soon_threadsafe(task.cancel)
                        self._draining.setdefault(id(r), []).append(task)
                retired.append(r)
        if retired:
            events.publish("providers", plugin_id)
        return retired

    async def remove_plugin(self, plugin_id):
        await self.close(self.detach(plugin_id))

    async def close(self, retired, *, cleanup_profiles=True):
        async def drain(r):
            with self._lock:
                tasks = self._draining.pop(id(r), ())
            await asyncio.gather(*tasks, return_exceptions=True)

            async def cleanup(entry=r):
                if not cleanup_profiles:
                    return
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

        joined = asyncio.gather(*(drain(r) for r in retired))
        try:
            await asyncio.shield(joined)
        except asyncio.CancelledError:
            # Detached entries are no longer discoverable by the next unload.
            await joined
            raise


registry = RuntimeProviderRegistry()
