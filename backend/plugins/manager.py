"""Local plugin lifecycle, configuration, hooks and secondary tools."""

import asyncio
import hashlib
import logging
import os
import time
from collections.abc import Mapping
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from backend.core import auth_token, events, storage
from backend.core.attention import AttentionInbox
from backend.plugins import (
    briefing_bus,
    package_store,
    preferences,
    secrets,
    view_runtime,
)
from backend.plugins.daemon import ServiceSupervisor
from backend.plugins.event_bus import EventBus
from backend.plugins.manifest import NETWORK_TIERS, PLUGIN_ID
from backend.plugins.models import BRIEFING_TIMEOUT as BRIEFING_TIMEOUT
from backend.plugins.models import BUILTINS as BUILTINS
from backend.plugins.models import DELIVERY_WINDOW as DELIVERY_WINDOW
from backend.plugins.models import FAILURE_LIMIT as FAILURE_LIMIT
from backend.plugins.models import LEASE as LEASE
from backend.plugins.models import PLUGIN_HOST_PREFS_PREFIX as PLUGIN_HOST_PREFS_PREFIX
from backend.plugins.models import WEBHOOK_WINDOW as WEBHOOK_WINDOW
from backend.plugins.models import Package as Package
from backend.plugins.models import PluginError as PluginError
from backend.plugins.models import PluginSkillRecord as PluginSkillRecord
from backend.plugins.models import make_runtime_info
from backend.plugins.modules import (
    PackageModules,
    audit_package_imports,
    validate_entry,
)
from backend.plugins.outbound_http import PluginHttpClient
from backend.plugins.sdk import (
    DeliveryResult,
    NotificationMessage,
    PluginContext,
    RuntimeExecutionPort,
)
from backend.plugins.skill_bridge import SkillBridge
from backend.plugins.tool_bridge import ToolBridge
from backend.runtime.codex_profiles import HostCodexProfileFactory
from backend.runtime.provider_registry import registry as runtime_registry

logger = logging.getLogger(__name__)


class PluginManager:
    def __init__(
        self,
        root: Path,
        builtins: Path | None = None,
        *,
        token: str = "",
        trusted_lan: bool = False,
        runtime_executor=None,
        bind_host: str | None = None,
        bind_port: int | None = None,
    ):
        self.runtime_executor = runtime_executor
        self.root = root
        self.builtins = BUILTINS if builtins is None else builtins
        self.directory = root / "plugins"
        self.vault = secrets.SecretStore(root)
        self.packages: dict[str, Package] = {}
        self._tool_bridge = ToolBridge()
        self._skill_bridge = SkillBridge()
        self._event_bus = EventBus()
        self.lock = asyncio.Lock()
        self.loop = asyncio.get_running_loop()
        self._host_token_digest = (
            hashlib.sha256(token.encode()).digest() if token else None
        )
        self._host_token = token
        self.runtime_info = make_runtime_info(token, bind_host, bind_port, trusted_lan)

    @property
    def tools(self):
        return self._tool_bridge.tools

    @tools.setter
    def tools(self, value):
        self._tool_bridge.tools = value

    @property
    def plugin_skills(self):
        return self._skill_bridge.records

    @plugin_skills.setter
    def plugin_skills(self, value):
        self._skill_bridge.records = value

    @property
    def webhook_buckets(self):
        return self._event_bus.webhook_buckets

    @webhook_buckets.setter
    def webhook_buckets(self, value):
        self._event_bus.webhook_buckets = value

    async def start(self):
        package_store.prepare_directory(
            self.directory, self.builtins, self.copy_builtin
        )
        for package in sorted(self.directory.iterdir()):
            if PLUGIN_ID.fullmatch(package.name):
                await self.discover(package.name)

    def available(self):
        return package_store.available(builtins=self.builtins, directory=self.directory)

    def copy_builtin(self, source, dest, *, refresh=False):
        return package_store.copy_builtin(
            source,
            dest,
            refresh=refresh,
            directory=self.directory,
            read_package=self.read_package,
        )

    async def install_builtin(self, plugin_id):
        return await package_store.install_builtin(
            plugin_id,
            lock=self.lock,
            directory=self.directory,
            builtins=self.builtins,
            copy_builtin=self.copy_builtin,
            discover=self.discover,
            changed=self.changed,
            public=self.public,
        )

    async def registry(self, location):
        return await package_store.registry(location, packages=self.packages)

    async def external(self, kind, location, plugin_id=None, *, update=False):
        return await package_store.external(
            kind,
            location,
            plugin_id,
            update=update,
            get=self.get,
            directory=self.directory,
            lock=self.lock,
            packages=self.packages,
            read_package=self.read_package,
            public=self.public,
            unload=self.unload,
            load=self.load,
            clear_webhook_buckets=self.clear_webhook_buckets,
            changed=self.changed,
        )

    def read_package(self, source):
        return package_store.read_package(
            source,
            builtins=self.builtins,
            config_path=self.config_path,
            vault=self.vault,
            validate_values=self.validate_values,
        )

    async def discover(self, plugin_id):
        return await package_store.discover(
            plugin_id,
            read_package=self.read_package,
            directory=self.directory,
            packages=self.packages,
            load=self.load,
        )

    def config_path(self, plugin_id):
        return package_store.config_path(plugin_id, root=self.root)

    def get(self, plugin_id):
        return package_store.get(plugin_id, packages=self.packages)

    async def read_doc(self, plugin_id, topic=None, path=None):
        return await package_store.read_doc(plugin_id, topic, path, get=self.get)

    async def read_doc_asset(self, plugin_id, path):
        return await package_store.read_doc_asset(plugin_id, path, get=self.get)

    async def read_workbench_asset(self, plugin_id, path):
        return await package_store.read_workbench_asset(plugin_id, path, get=self.get)

    def navigation(self, package):
        return view_runtime.navigation(package)

    def set_badge(self, package, count, label, tone):
        view_runtime.set_badge(
            package,
            count,
            label,
            tone,
            packages=self.packages,
            navigation=self.navigation,
        )

    def public(self, package):
        return view_runtime.public(
            package,
            navigation=self.navigation,
            host_preferences=self.host_preferences,
            package_skills_view=self.package_skills_view,
            package_views_view=self.package_views_view,
        )

    validate_values = staticmethod(package_store.validate_values)

    async def configure(self, plugin_id, patch, clear):
        async with self.lock:
            package = self.get(plugin_id)
            cfg, encoded, values = package_store.prepare_config(
                package, patch, clear, self.validate_values
            )
            await asyncio.to_thread(self.save_config, package, cfg, encoded, values)
            old_config, old_values = package.config, package.secrets
            package.config, package.secrets = cfg, values
            if package.instance:
                secrets.register(plugin_id, (*old_values.values(), *values.values()))
                package.instance.ctx.config = MappingProxyType(cfg)
                package.instance.ctx.secrets = MappingProxyType(values)
                try:
                    await self.perform(
                        package,
                        package.instance,
                        package.instance.on_config_changed,
                        MappingProxyType(old_config),
                        MappingProxyType(cfg),
                    )
                    await package.instance.ctx.notify_providers_changed()
                except Exception:
                    await self.unload(package)
                    package.broken = True
                    self.changed(plugin_id)
                    raise PluginError("配置已保存，插件应用配置失败", 502) from None
            if package.enabled and package.broken:
                await self.load(package)
            self.rebuild_tools()
            self.rebuild_skills()
            self.changed(plugin_id)
            return self.public(package)

    def save_config(self, package, cfg, encoded, values):
        return package_store.save_config(
            package,
            cfg,
            encoded,
            values,
            vault=self.vault,
            config_path=self.config_path,
        )

    def changed(self, plugin_id):
        events.publish("plugins", plugin_id)

    async def load(self, package):
        module, cls = package.manifest["runtime"]["entry"].split(":")
        module_name = f"_neko_plugin_{id(self)}_{package.id.replace('-', '_')}"
        instance = None
        generation = package.generation = object()
        loading = True
        secrets.register(package.id, package.secrets.values())
        try:
            if not package.audit_complete:
                package.audit_warnings = audit_package_imports(package.files)
                package.audit_complete = True
                if package.audit_warnings:
                    logger.warning(
                        "插件 %s 使用旧版 SDK 边界（%d 条兼容性提示）",
                        package.id,
                        len(package.audit_warnings),
                    )
            if package.audit_warnings and os.getenv("NEKO_STRICT_PLUGIN_SDK") == "1":
                raise PluginError("插件不符合 SDK 导入边界")
            package.modules = PackageModules(module_name, package.source, package.files)
            plugin_class = package.modules.load_entry(module, cls)

            async def deliver(channel, message):
                if package.instance is not instance:
                    return DeliveryResult(
                        False, channel.channel_id, skipped_reason="disabled"
                    )
                task = asyncio.current_task()
                if task is package.worker or task in package.calls:
                    return await self.deliver(package, channel, message)
                return await self.perform(
                    package, instance, self.deliver, package, channel, message
                )

            permissions = package.manifest["permissions"]
            data_dir = self.config_path(package.id).parent
            if NETWORK_TIERS.intersection(permissions) or preferences.outbound_network(
                package
            ):
                package.http_client = PluginHttpClient(
                    permissions,
                    proxy_allowed=lambda: (
                        os.getenv("NEKO_PLUGIN_ALLOW_ENV_PROXY") == "1"
                        or self.host_preferences(package)
                        .get("network", {})
                        .get("allow_env_proxy")
                        is True
                    ),
                )
            if "service" in package.manifest["capabilities"]:
                package.services = ServiceSupervisor(
                    [
                        p.removeprefix("process:spawn:")
                        for p in permissions
                        if p.startswith("process:spawn:")
                    ],
                    data_dir,
                    lambda: package.secrets,
                    partial(self.changed, package.id),
                    host_credentials=lambda: tuple(
                        value
                        for value in (
                            self._host_token,
                            auth_token.read_probe_token(self.root),
                        )
                        if value
                    ),
                )
            vault = (
                secrets.ScopedVault(self.vault, package.id)
                if "secrets:own" in permissions
                else None
            )

            def current():
                return package.generation is generation and (
                    loading
                    or (
                        package.instance is instance
                        and package.failures < FAILURE_LIMIT
                    )
                )

            def result(ok):
                if not loading and current():
                    self.note_result(package, ok)

            async def refresh(pid):
                entry = runtime_registry.get(pid)
                if not current() or not entry or entry.plugin_id != package.id:
                    raise ValueError("provider is not active")
                return await runtime_registry.refresh_provider(pid)

            async def sync():
                if current() and "runtime:provider" in permissions:
                    await runtime_registry.sync_plugin(
                        package, instance, result, current
                    )

            instance = plugin_class(
                PluginContext(
                    package.id,
                    MappingProxyType(package.config),
                    MappingProxyType(package.secrets),
                    deliver,
                    runtime=RuntimeExecutionPort(self.runtime_executor)
                    if "runtime:invoke" in permissions
                    else None,
                    attention=AttentionInbox(package.id)
                    if "attention:publish" in permissions
                    else None,
                    update_badge=partial(self.set_badge, package),
                    host_info=self.runtime_info if "host:info" in permissions else None,
                    secret_vault=vault,
                    codex_profiles=HostCodexProfileFactory(self.root, package.id, vault)
                    if "runtime:codex_profile" in permissions
                    else None,
                    notify_providers_changed=sync,
                    refresh_runtime_provider=refresh
                    if "runtime:provider" in permissions
                    else None,
                    data_dir=data_dir if "storage:own" in permissions else None,
                    services=package.services,
                    http=package.http_client,
                    notify_state_changed=partial(self.changed, package.id),
                    spawn_allowed=package.services.allowed
                    if package.services
                    else frozenset(),
                )
            )
            validate_entry(package, instance, self.channel)
            async with asyncio.timeout(package.timeout):
                await instance.on_load()
                if "api" in package.manifest["capabilities"]:
                    package.router = instance.get_api_router()
                    if package.router is not None and not isinstance(
                        package.router, APIRouter
                    ):
                        raise TypeError("插件 API 必须使用 APIRouter")
                if "runtime:provider" in permissions:
                    await sync()
                if not current():
                    raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as exc:
            loading = False
            await runtime_registry.close(runtime_registry.detach(package.id))
            logger.warning("插件 %s 加载失败", package.id)
            try:
                if instance:
                    await self.close_instance(package, instance)
            finally:
                try:
                    await self.close_runtime(package)
                finally:
                    secrets.register(package.id, ())
                    package.broken = True
            if isinstance(exc, asyncio.CancelledError):
                raise
            return
        loading = False
        package.instance = instance
        package.broken = False
        package.failures = 0
        hook_events = {hook["event"] for hook in package.manifest.get("hooks", [])}
        if hook_events:
            package.worker = asyncio.create_task(self.consume(package))
            enqueue = partial(self.enqueue, package, instance)
            package.unsubscribe = [
                events.add_listener(event, enqueue) for event in sorted(hook_events)
            ]
        self.rebuild_tools()
        self.rebuild_skills()

    @staticmethod
    def channel(instance, channel_id):
        channels = getattr(instance, "channels", {})
        channel = (
            instance
            if getattr(instance, "channel_id", None) == channel_id
            else channels.get(channel_id)
        )
        if not callable(getattr(channel, "send", None)):
            raise ValueError("缺少通知通道")
        return channel

    async def close_instance(self, package, instance):
        if instance.ctx.attention:
            instance.ctx.attention.close()
        try:
            async with asyncio.timeout(package.timeout):
                await instance.on_unload()
        except Exception:
            logger.warning("插件 %s 卸载失败", package.id)

    async def unload(self, package):
        package.generation = None
        instance, package.instance = package.instance, None
        retired = runtime_registry.detach(package.id)
        if retired:
            with storage.database() as db:
                for r in retired:
                    db.execute(
                        "DELETE FROM settings WHERE key GLOB ?",
                        (f"provider_thread:{r.descriptor.provider_id}:*",),
                    )
        await runtime_registry.close(retired)
        await asyncio.gather(*package.provider_drains)
        for remove in package.unsubscribe:
            remove()
        package.unsubscribe.clear()
        self.rebuild_tools()
        self.rebuild_skills()
        package.router = None
        tasks = package.calls | package.active_streams
        if package.worker:
            tasks.add(package.worker)
            package.worker = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        package.queue = asyncio.Queue(maxsize=64)
        try:
            if instance:
                await self.close_instance(package, instance)
        finally:
            try:
                await self.close_runtime(package)
            finally:
                secrets.register(package.id, ())

    async def close_runtime(self, package):
        try:
            if package.http_client:
                await package.http_client.aclose()
        finally:
            package.http_client = None
            try:
                if package.services:
                    await package.services.close()
            finally:
                package.services = None
                if package.modules:
                    package.modules.close()
                    package.modules = None

    async def enable(self, plugin_id, enabled, fingerprint=None, *, confirm=False):
        async with self.lock:
            package = self.get(plugin_id)
            package_store.persist_enabled(
                package, enabled, fingerprint, confirm=confirm
            )
            if enabled and not package.instance:
                await self.load(package)
            elif not enabled:
                await self.unload(package)
            self.changed(plugin_id)
            return self.public(package)

    async def reload(self, plugin_id):
        async with self.lock:
            package = self.packages.get(plugin_id)
            if package:
                await self.unload(package)
                self.packages.pop(plugin_id)
            if not PLUGIN_ID.fullmatch(plugin_id):
                raise PluginError("无效的插件 ID")
            self.clear_webhook_buckets(plugin_id)
            if not await self.discover(plugin_id):
                raise PluginError("插件包不存在或校验失败", 404)
            self.changed(plugin_id)
            return self.public(self.get(plugin_id))

    async def uninstall(self, plugin_id):
        async with self.lock:
            package = self.get(plugin_id)
            await self.unload(package)
            package_store.remove_package_files(
                package,
                vault=self.vault,
                cleanup_profiles=partial(self._cleanup_profiles, plugin_id),
            )
            self.packages.pop(plugin_id)
            self.clear_webhook_buckets(plugin_id)
            package_store.record_uninstall(plugin_id)
            self.changed(plugin_id)

    def _cleanup_profiles(self, plugin_id):
        HostCodexProfileFactory(self.root, plugin_id).cleanup_all()

    async def close(self):
        async with self.lock:
            for package in self.packages.values():
                await self.unload(package)

    enqueue = staticmethod(EventBus.enqueue)

    async def consume(self, package):
        return await self._event_bus.consume(
            package, dispatch_hooks=self.dispatch_hooks, note_result=self.note_result
        )

    async def dispatch_hooks(self, package, event, data):
        return await self._event_bus.dispatch_hooks(
            package, event, data, note_result=self.note_result
        )

    def note_result(self, package, ok, skipped=""):
        if skipped:
            return
        before = package.failures >= FAILURE_LIMIT
        package.failures = 0 if ok else package.failures + 1
        if before != (package.failures >= FAILURE_LIMIT):
            if package.failures >= FAILURE_LIMIT:
                retired = runtime_registry.detach(package.id)
                if retired:
                    drain = asyncio.create_task(runtime_registry.close(retired))
                    package.provider_drains.add(drain)
                    drain.add_done_callback(package.provider_drains.discard)
            self.rebuild_skills()
            self.changed(package.id)

    reserve = staticmethod(EventBus.reserve)

    settle = staticmethod(EventBus.settle)

    async def deliver(self, package, channel, message):
        return await self._event_bus.deliver(package, channel, message)

    async def notify_user(self, message: NotificationMessage, channels=None):
        return await self._event_bus.notify_user(
            message,
            channels,
            packages=self.packages,
            resolve_channel=self.channel,
            notify_channel=self.notify_channel,
        )

    async def notify_channel(self, package, instance, channel, message):
        return await self._event_bus.notify_channel(
            package,
            instance,
            channel,
            message,
            perform=self.perform,
            note_result=self.note_result,
        )

    def get_webhook(self, plugin_id, endpoint):
        return self._event_bus.get_webhook(plugin_id, endpoint, get=self.get)

    def webhook_secret(self, package, webhook):
        return self._event_bus.webhook_secret(
            package, webhook, host_token_digest=self._host_token_digest
        )

    def clear_webhook_buckets(self, plugin_id):
        return self._event_bus.clear_webhook_buckets(plugin_id)

    def reserve_webhook(self, plugin_id, endpoint, limit, *, authenticated):
        return self._event_bus.reserve_webhook(
            plugin_id,
            endpoint,
            limit,
            authenticated=authenticated,
            now=time.monotonic(),
        )

    @staticmethod
    @contextmanager
    def track_call(package, task):
        package.calls.add(task)
        try:
            yield
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise PluginError("插件已停用", 409) from None
        finally:
            package.calls.discard(task)

    async def perform(self, package, instance, operation, *args):
        if package.instance is not instance:
            raise PluginError("插件已停用或重载", 409)
        task = asyncio.create_task(operation(*args))
        with self.track_call(package, task):
            try:
                async with asyncio.timeout(package.timeout):
                    return await task
            except (HTTPException, ClientDisconnect):
                raise
            except Exception:
                self.note_result(package, False)
                raise PluginError("插件操作失败", 502) from None

    async def action(self, plugin_id, action):
        return await self._tool_bridge.action(
            plugin_id,
            action,
            get=self.get,
            perform=self.perform,
            note_result=self.note_result,
        )

    def rebuild_tools(self):
        return self._tool_bridge.rebuild_tools(packages=self.packages)

    def schemas(self):
        return self._tool_bridge.schemas()

    def invoke_sync(self, name, args, binding):
        return self._tool_bridge.invoke_sync(
            name, args, binding, loop=self.loop, invoke=self.invoke
        )

    def binding(self, name):
        return self._tool_bridge.binding(name)

    async def invoke(self, name, args, expected):
        return await self._tool_bridge.invoke(
            name, args, expected, perform=self.perform, note_result=self.note_result
        )

    _parse_bundled_skill = staticmethod(SkillBridge._parse_bundled_skill)

    def rebuild_skills(self):
        return self._skill_bridge.rebuild_skills(packages=self.packages)

    def skills(self) -> Mapping[str, PluginSkillRecord]:
        return self._skill_bridge.skills()

    declared_views = staticmethod(preferences.declared_views)

    default_host_preferences = staticmethod(preferences.default_host_preferences)

    host_preferences = staticmethod(preferences.host_preferences)

    async def update_host_preferences(self, plugin_id: str, patch: dict) -> dict:
        async with self.lock:
            package = self.get(plugin_id)
            preferences.update_host_preferences(package, patch)
            self.changed(package.id)
            events.publish("briefing")
            return self.public(package)

    view_preferences = staticmethod(preferences.view_preferences)

    def package_views_view(self, package: Package) -> list[dict]:
        return view_runtime.package_views_view(package)

    def _get_view_spec(self, package: Package, view_id: str) -> dict:
        return view_runtime._get_view_spec(package, view_id)

    async def render_view(
        self,
        plugin_id: str,
        view_id: str,
        params: dict[str, Any] | None = None,
        *,
        theme: str = "light",
        viewport: str = "desktop",
        surface: str = "chat_card",
        locale: str = "zh-CN",
        allow_disabled: bool = False,
    ) -> dict[str, Any]:
        return await view_runtime.render_view(
            plugin_id,
            view_id,
            params,
            theme=theme,
            viewport=viewport,
            surface=surface,
            locale=locale,
            allow_disabled=allow_disabled,
            get=self.get,
            track_call=self.track_call,
            note_result=self.note_result,
        )

    def render_view_sync(
        self,
        plugin_id: str,
        view_id: str,
        params: dict[str, Any] | None = None,
        *,
        theme: str = "light",
        viewport: str = "desktop",
        surface: str = "chat_card",
        locale: str = "zh-CN",
    ) -> dict[str, Any]:
        return view_runtime.render_view_sync(
            plugin_id,
            view_id,
            params,
            theme=theme,
            viewport=viewport,
            surface=surface,
            locale=locale,
            get=self.get,
            loop=self.loop,
            render_view=self.render_view,
        )

    def resolve_tool_ui_view_sync(
        self, package: Package, raw_ui_view: Any
    ) -> dict[str, Any] | None:
        """Resolve a tool attachment into a safe, persisted UI card."""
        return view_runtime.resolve_tool_ui_view_sync(
            package, raw_ui_view, render_view_sync=self.render_view_sync
        )

    def package_skills_view(self, package: Package) -> list[dict]:
        return self._skill_bridge.package_skills_view(package)

    def briefing_providers(self, period_type: str) -> list[tuple[Package, dict]]:
        return briefing_bus.briefing_providers(period_type, packages=self.packages)

    _sanitize_briefing_section = staticmethod(briefing_bus._sanitize_briefing_section)

    async def collect_briefing_sections(
        self,
        *,
        period_type: str,
        period_key: str,
        start_date: str,
        end_date: str,
        timezone_name: str = "UTC",
        force_refresh: bool = False,
        plugin_id: str | None = None,
        plugin_ids: set[str] | None = None,
        history_only: bool = False,
        base_date: str | None = None,
    ) -> list[dict]:
        return await briefing_bus.collect_briefing_sections(
            period_type=period_type,
            period_key=period_key,
            start_date=start_date,
            end_date=end_date,
            timezone_name=timezone_name,
            force_refresh=force_refresh,
            plugin_id=plugin_id,
            plugin_ids=plugin_ids,
            history_only=history_only,
            base_date=base_date,
            briefing_providers=self.briefing_providers,
            track_call=self.track_call,
            section_timeout=BRIEFING_TIMEOUT,
        )

    def collect_briefing_sections_sync(self, **kwargs) -> list[dict]:
        return briefing_bus.collect_briefing_sections_sync(
            loop=self.loop,
            collect_briefing_sections=self.collect_briefing_sections,
            timeout=BRIEFING_TIMEOUT,
            **kwargs,
        )


_host: PluginManager | None = None


def host():
    return _host


def set_host(manager):
    global _host
    _host = manager


def schemas():
    return _host.schemas() if _host else []
