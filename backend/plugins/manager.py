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
from backend.plugins import (
    continuation,
    digest_bus,
    package_store,
    preferences,
    quotas,
    secrets,
    theme_uploads,
    view_runtime,
)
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
    PluginGeneration,
    audit_package_imports,
    validate_entry,
)
from backend.plugins.outbound_http import PluginHttpClient
from backend.plugins.sdk import (
    NotificationMessage,
)
from backend.plugins.skill_bridge import SkillBridge
from backend.plugins.tool_bridge import ToolBridge
from backend.runtime.codex_profiles import HostCodexProfileFactory
from backend.runtime.lead import OwnerAccess, owns_tasks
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
        web_online=lambda: False,
        bind_port: int | None = None,
    ):
        self.runtime_executor = runtime_executor
        self._task_pumps = {}
        self.root = root
        self.builtins = BUILTINS if builtins is None else builtins
        self.directory = root / "plugins"
        self.vault = secrets.SecretStore(root)
        self.packages: dict[str, Package] = {}
        self._tool_bridge = ToolBridge()
        self._skill_bridge = SkillBridge()
        self._event_bus = EventBus()
        self.digest_bus = digest_bus.DigestAggregator(
            self.packages, track_call=self.track_call, section_timeout=BRIEFING_TIMEOUT,
        )
        self.lock = asyncio.Lock()
        self.loop = asyncio.get_running_loop()
        self._host_token_digest = (
            hashlib.sha256(token.encode()).digest() if token else None
        )
        self._host_token = token
        self._web_online = web_online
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
        await asyncio.to_thread(theme_uploads.clean, self.root)
        await asyncio.to_thread(package_store.prepare_directory, self.directory, self.builtins, self.copy_builtin)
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

    async def external(
        self, kind, location, plugin_id=None, *, update=False, expected_sha256=None
    ):
        return await package_store.external(
            kind,
            location,
            plugin_id,
            update=update,
            expected_sha256=expected_sha256,
            get=self.get,
            directory=self.directory,
            lock=self.lock,
            packages=self.packages,
            read_package=self.read_package,
            public=self.public,
            unload=self.unload,
            load=self.load,
            clear_webhook_buckets=self.clear_webhook_buckets,
            invalidate_current_digest_cache=self.invalidate_current_digest_cache,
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

    async def read_workbench_asset(self, plugin_id, path, fingerprint=None):
        return await package_store.read_workbench_asset(
            plugin_id, path, fingerprint=fingerprint, get=self.get
        )

    def themes(self):
        return view_runtime.active_themes(self.packages.values())

    async def read_theme_asset(self, plugin_id, path, fingerprint):
        from .models import is_package_active

        async with self.lock:
            package = self.get(plugin_id)
            if (
                not package.is_static_theme
                or not (package.official or package.approved)
                or not is_package_active(package)
            ):
                raise PluginError("主题未启用", 404)
            if fingerprint is not None and fingerprint != package.fingerprint:
                raise PluginError("主题版本已变更", 409)
            types = package.theme_asset_types
            if path not in types:
                raise PluginError("主题资源不存在", 404)
            # Serve the trusted immutable snapshot, without reopening filesystem paths.
            return package.files[path], types[path]

    def _upload_theme(self, plugin_id):
        package = self.get(plugin_id)
        if not package.is_static_theme:
            raise PluginError("找不到主题", 404)
        return package

    async def list_theme_uploads(self, plugin_id):
        async with self.lock:
            return theme_uploads.listing(self._upload_theme(plugin_id).theme_uploads)

    async def upload_theme_asset(self, plugin_id, data, purpose, filename):
        item = await asyncio.to_thread(theme_uploads.validate, data, purpose, filename)
        async with self.lock:
            package = self._upload_theme(plugin_id)
            items, item, duplicate = await asyncio.to_thread(theme_uploads.put, self.root, plugin_id, item, data)
            package.theme_uploads = items
            if not duplicate:
                self.changed(plugin_id)
            return {"item": theme_uploads.public(item), "deduplicated": duplicate, "usage": theme_uploads.usage(items)}

    async def read_theme_upload(self, plugin_id, asset_id):
        async with self.lock:
            package = self._upload_theme(plugin_id)
            if not theme_uploads.ASSET_ID.fullmatch(asset_id) or asset_id not in package.theme_uploads:
                raise PluginError("找不到这张图片", 404)
            return await asyncio.to_thread(theme_uploads.read, self.root, plugin_id, package.theme_uploads[asset_id])

    async def delete_theme_upload(self, plugin_id, asset_id, force):
        async with self.lock:
            package = self._upload_theme(plugin_id)
            if not theme_uploads.ASSET_ID.fullmatch(asset_id) or asset_id not in package.theme_uploads:
                raise PluginError("找不到这张图片", 404)
            references, overrides = [], {}
            for key, override in package.config.get("palettes", {}).items():
                places = []
                overrides[key] = theme_uploads.prune(override, lambda ref, _: ref != f"user/{asset_id}", places)
                if places:
                    references.append({"palette_id": key, "palette_name": package.theme_palettes[key]["name"], "places": places})
            if references and not force:
                return {"detail": "这张图片还在使用，删除后这些位置会恢复默认。", "references": references}
            if references:
                cfg, encoded, values, effects = await asyncio.to_thread(
                    package_store.prepare_theme_config, package, {"palettes": overrides}, [],
                )
                await asyncio.to_thread(self.save_config, package, cfg, encoded, values)
                package.config, package.theme_effects = cfg, effects
            package.theme_uploads = await asyncio.to_thread(theme_uploads.delete, self.root, plugin_id, asset_id)
            self.changed(plugin_id)
            return {**theme_uploads.listing(package.theme_uploads), "overrides": package.config.get("palettes", {})}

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

    def public(self, package, *, detail=False):
        return view_runtime.public(
            package,
            navigation=self.navigation,
            host_preferences=self.host_preferences,
            package_skills_view=self.package_skills_view,
            package_views_view=self.package_views_view,
            detail=detail,
        )

    validate_values = staticmethod(package_store.validate_values)

    async def configure(self, plugin_id, patch, clear):
        async with self.lock:
            package = self.get(plugin_id)
            if package.is_static_theme:
                cfg, encoded, values, effects = await asyncio.to_thread(
                    package_store.prepare_theme_config, package, patch, clear
                )
            else:
                cfg, encoded, values = package_store.prepare_config(
                    package, patch, clear, self.validate_values
                )
            if package.instance and package.manifest["runtime"]["type"] == "python_process":
                await self.perform(package, package.instance, package.instance.rpc, "validate_config", cfg)
            await asyncio.to_thread(self.save_config, package, cfg, encoded, values)
            try:
                old_config, old_values = package.config, package.secrets
                package.config, package.secrets = cfg, values
                if package.is_static_theme:
                    package.theme_effects = effects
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
            finally:
                self.invalidate_current_digest_cache(plugin_id, reset_cooldown=True)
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

    def _crashed(self, package, instance):
        if package.instance is not instance:
            return
        package.broken = True
        for remove in package.unsubscribe:
            remove()
        package.unsubscribe.clear()
        if package.worker:
            package.worker.cancel()
        if package.http_client:
            client, package.http_client = package.http_client, None
            cleanup = asyncio.create_task(client.aclose())
            package.provider_drains.add(cleanup)
            cleanup.add_done_callback(package.provider_drains.discard)
        package.failures = FAILURE_LIMIT - 1
        self.note_result(package, False)
        # Keep the enabled preference for explicit reload, but revoke all live bindings.
        package.instance = None
        self.rebuild_tools()

    async def load(self, package):
        if package.is_static_theme:
            package.broken = False
            package.failures = 0
            return
        module, cls = package.manifest["runtime"]["entry"].split(":")
        module_name = f"_neko_plugin_{id(self)}_{package.id.replace('-', '_')}"
        instance = None
        generation = package.generation = PluginGeneration(
            package,
            deliver=self.deliver,
            perform=self.perform,
            note_result=self.note_result,
        )
        owners = OwnerAccess(self, generation) if owns_tasks(package) else None
        secrets.register(package.id, package.secrets.values())
        try:
            if not package.audit_complete:
                package.audit_warnings = await asyncio.to_thread(audit_package_imports, package.files)
                package.audit_complete = True
                if package.audit_warnings:
                    logger.warning(
                        "插件 %s 使用旧版 SDK 边界（%d 条兼容性提示）",
                        package.id,
                        len(package.audit_warnings),
                    )
            if package.audit_warnings and os.getenv("NEKO_STRICT_PLUGIN_SDK") == "1":
                raise PluginError("插件不符合 SDK 导入边界")
            if package.manifest["runtime"]["type"] == "python_process":
                from backend.plugins.process_runner import ProcessPlugin

                plugin_class = partial(ProcessPlugin, package=package, on_crash=partial(self._crashed, package))
            else:
                package.modules = PackageModules(module_name, package.source, package.files)
                plugin_class = package.modules.load_entry(module, cls)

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
            instance = generation.instance = plugin_class(
                generation.context(
                    root=self.root,
                    data_dir=data_dir,
                    secret_store=self.vault,
                    runtime_executor=self.runtime_executor,
                    owners=owners,
                    continuations=continuation.Signals(self, generation) if continuation.PERMISSION in permissions else None,
                    host_info=self.runtime_info,
                    host_credentials=self._service_credentials,
                    changed=partial(self.changed, package.id),
                    badge=partial(self.set_badge, package),
                    invalidate_digest_cache=partial(
                        self._invalidate_plugin_digest_cache, generation
                    ),
                    emit_domain_event=partial(
                        self._publish_plugin_domain_event,
                        generation,
                    ),
                )
            )
            async with asyncio.timeout(package.timeout):
                await asyncio.to_thread(validate_entry, package, instance, self.channel)
                await quotas.call(instance.on_load)
                if "api" in package.manifest["capabilities"]:
                    package.router = instance.get_api_router()
                    if package.router is not None and not isinstance(
                        package.router, APIRouter
                    ):
                        raise TypeError("插件 API 必须使用 APIRouter")
                await generation.sync()
                if not generation.current():
                    raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as exc:
            generation.loading = False
            await runtime_registry.close(runtime_registry.detach(package.id))
            logger.warning("插件 %s 加载失败", package.id)
            try:
                if instance:
                    await self.close_instance(package, instance)
            finally:
                try:
                    await self.close_runtime(package)
                finally:
                    secrets.forget_plugin(package.id)
                    package.broken = True
            if isinstance(exc, asyncio.CancelledError):
                raise
            return
        generation.loading = False
        package.instance = instance
        package.broken = False
        package.failures = 0
        generation.owner_ready.set()
        hook_events = {hook["event"] for hook in package.manifest.get("hooks", [])}
        if hook_events:
            package.worker = asyncio.create_task(self.consume(package))
            enqueue = partial(self.enqueue, package, instance)
            package.unsubscribe = [
                events.add_listener(event, enqueue) for event in sorted(hook_events)
            ]
        self.rebuild_tools()
        self.rebuild_skills()
        if owners and owners.active() and package.id not in self._task_pumps:
            from backend.runtime import owned_tasks

            self._task_pumps[package.id] = asyncio.create_task(owned_tasks.pump(self.deliver_task, package.id))

    async def deliver_task(self, owner, payload):
        """A receipt is valid only for the currently authorized plugin generation."""
        refused = {"accepted": False, "status": "failed"}
        if not isinstance(owner, str):
            return refused
        plugin_id, _, owner_id = owner.partition("/")
        package = self.packages.get(plugin_id)
        if not package or not package.generation or not owns_tasks(package):
            return refused
        access = OwnerAccess(self, package.generation)
        try:
            access.owner(owner_id)
            handler = getattr(package.instance, "on_task_delivery", None)
            if not callable(handler):
                return refused
            from backend.runtime import session_input

            with session_input.incoming(package, payload, [owner_id], source="task",
                                        reference=payload.get("delivery_id")):
                receipt = await self.perform(package, package.instance, handler, owner_id, payload)
            if (
                access.active() and isinstance(receipt, dict)
                and type(receipt.get("accepted")) is bool
                and receipt.get("status") in ("queued", "running", "done", "failed", "archived")
            ):
                return receipt
        except (PermissionError, ValueError, PluginError, HTTPException, ClientDisconnect):
            pass
        return refused

    def _service_credentials(self):
        return tuple(
            filter(None, (self._host_token, auth_token.read_probe_token(self.root)))
        )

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
                await quotas.call(instance.on_unload)
        except Exception:
            logger.warning("插件 %s 卸载失败", package.id)

    async def unload(self, package, *, shutdown=False):
        if package.is_static_theme:
            return
        package.generation = None
        pump = self._task_pumps.pop(package.id, None)
        if pump:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        instance, package.instance = package.instance, None
        package.call_released.set()
        retired = runtime_registry.detach(package.id)
        if retired and not shutdown:
            with storage.database() as db:
                for r in retired:
                    db.execute(
                        "DELETE FROM settings WHERE key GLOB ?",
                        (f"provider_thread:{r.descriptor.provider_id}:*",),
                    )
        await runtime_registry.close(retired, cleanup_profiles=not shutdown)
        await asyncio.gather(*package.provider_drains)
        for remove in package.unsubscribe:
            remove()
        package.unsubscribe.clear()
        self.rebuild_tools()
        self.rebuild_skills()
        package.router = None
        tasks = package.calls | package.active_streams | package.owner_turns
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
                secrets.forget_plugin(package.id)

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
                package, enabled, fingerprint, confirm=confirm or package.is_static_theme
            )
            if enabled:
                if package.broken and package.generation:
                    await self.unload(package)
                if not package.instance:
                    await self.load(package)
                if package.instance:
                    self.invalidate_current_digest_cache(plugin_id, reset_cooldown=True)
            else:
                try:
                    await self.unload(package)
                finally:
                    self.invalidate_current_digest_cache(plugin_id)
            self.changed(plugin_id)
            return self.public(package)

    async def reload(self, plugin_id):
        async with self.lock:
            if not PLUGIN_ID.fullmatch(plugin_id):
                raise PluginError("无效的插件 ID")
            try:
                package = self.packages.get(plugin_id)
                if package:
                    await self.unload(package)
                    self.packages.pop(plugin_id)
                self.clear_webhook_buckets(plugin_id)
                self._event_bus.clear_publish_buckets(plugin_id)
                if not await self.discover(plugin_id):
                    if package and package.is_static_theme:
                        self.changed(plugin_id)
                    raise PluginError("插件包不存在或校验失败", 404)
            finally:
                self.invalidate_current_digest_cache(plugin_id, reset_cooldown=True)
            self.changed(plugin_id)
            return self.public(self.get(plugin_id))

    async def uninstall(self, plugin_id, *, purge_uploads=True):
        async with self.lock:
            package = self.get(plugin_id)
            if package.is_static_theme and purge_uploads:
                await asyncio.to_thread(theme_uploads.purge, self.root, plugin_id)
            await self.unload(package)
            package_store.remove_package_files(
                package,
                vault=self.vault,
                cleanup_profiles=partial(self._cleanup_profiles, plugin_id),
            )
            self.packages.pop(plugin_id)
            self.clear_webhook_buckets(plugin_id)
            self._event_bus.clear_publish_buckets(plugin_id)
            package_store.record_uninstall(plugin_id)
            self.invalidate_current_digest_cache(plugin_id, uninstall=True)
            self.changed(plugin_id)

    def _cleanup_profiles(self, plugin_id):
        HostCodexProfileFactory(self.root, plugin_id).cleanup_all()

    async def close(self):
        async with self.lock:
            for package in self.packages.values():
                await self.unload(package, shutdown=True)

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

    def web_online(self):
        return bool(self._web_online())

    async def deliver(self, package, channel, message, *, prepared=None):
        return await self._event_bus.deliver(
            package,
            channel,
            message,
            clock=time.time,
            reserve=self.reserve,
            settle=self.settle,
            prepared=prepared,
            web_online=self.web_online(),
        )

    async def notify_user(self, message: NotificationMessage, channels=None, *, prepared=None):
        return await self._event_bus.notify_user(
            message,
            channels,
            packages=self.packages,
            resolve_channel=self.channel,
            notify_channel=self.notify_channel,
            prepared=prepared,
            web_online=self.web_online(),
        )

    async def notify_channel(self, package, instance, channel, message, *, prepared=None):
        return await self._event_bus.notify_channel(
            package,
            instance,
            channel,
            message,
            perform=self.perform,
            deliver=self.deliver,
            note_result=self.note_result,
            prepared=prepared,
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
            package.call_released.set()

    async def perform(self, package, instance, operation, *args, read_request=False, control=False):
        if package.instance is not instance:
            raise PluginError("插件已停用或重载", 409)
        limit = package.manifest["runtime"].get("max_concurrency", 4)
        owner = owns_tasks(package)
        # A dashboard refresh must leave room for e.g. stopping a turn.
        if owner and read_request and limit > 1:
            limit -= 1
        if owner and control:
            if package.control_calls >= 8:
                raise PluginError("正在处理其他项目请求，请稍后重试", 429)
            package.control_calls += 1
            task = asyncio.create_task(quotas.call(operation, *args))
            package.calls.add(task)

            def release_control(done):
                package.control_calls -= 1
                package.calls.discard(done)
                package.call_released.set()
                if not done.cancelled():
                    done.exception()

            # Keep a timed-out or disconnected request accounted for until
            # the handler actually exits. Retries must use the original ID.
            task.add_done_callback(release_control)
            try:
                async with asyncio.timeout(min(2, package.timeout)):
                    return await asyncio.shield(task)
            except TimeoutError:
                raise PluginError("请求结果尚未确认，请用原编号重试", 503) from None
            except PermissionError:
                raise PluginError("无法核实本次项目请求", 403) from None
        if len(package.calls) + len(package.active_streams) >= limit:
            if not owner or package.waiting_calls >= 32:
                raise PluginError("插件并发调用已满", 429)
            # Briefly absorb simultaneous reads. Never run a stale handler after
            # unload and never enqueue an operation that has already started.
            package.waiting_calls += 1
            try:
                async with asyncio.timeout(0.25):
                    while len(package.calls) + len(package.active_streams) >= limit:
                        package.call_released.clear()
                        await package.call_released.wait()
                        if package.instance is not instance:
                            raise PluginError("插件已停用或重载", 409)
            except TimeoutError:
                raise PluginError("插件正忙，请稍后重试", 429) from None
            finally:
                package.waiting_calls -= 1
        task = asyncio.create_task(quotas.call(operation, *args))
        with self.track_call(package, task):
            try:
                async with asyncio.timeout(package.timeout):
                    result = await task
                    if isinstance(result, (dict, list, str)):
                        await asyncio.to_thread(quotas.check_size, result)
                    return result
            except (HTTPException, ClientDisconnect, PluginError):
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
            self.invalidate_current_digest_cache(plugin_id)
            self.changed(package.id)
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

    def _invalidate_plugin_digest_cache(self, generation: PluginGeneration) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self.loop:
            package = generation.package
            if self.packages.get(package.id) is package and generation.current():
                self.invalidate_current_digest_cache(package.id, detach_dreaming=False)
        elif self.loop.is_running():
            try:
                self.loop.call_soon_threadsafe(
                    self._invalidate_plugin_digest_cache, generation
                )
            except RuntimeError:
                if not self.loop.is_closed():
                    raise

    def _publish_plugin_domain_event(
        self, generation: PluginGeneration, event_name: str, data
    ) -> bool:
        from concurrent.futures import Future
        from contextvars import copy_context

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self.loop:
            return self._event_bus.publish_domain_event(
                generation, event_name, data, packages=self.packages
            )
        if not self.loop.is_running():
            return False
        # Keep the incoming event and causal chain together across worker threads.
        context = copy_context()
        result: Future[bool] = Future()

        def _run():
            if result.cancelled():
                return
            try:
                value = self._event_bus.publish_domain_event(
                    generation,
                    event_name,
                    data,
                    packages=self.packages,
                )
            except BaseException as exc:
                result.set_exception(exc)
            else:
                result.set_result(value)

        try:
            self.loop.call_soon_threadsafe(_run, context=context)
        except RuntimeError:
            return False
        return bool(result.result(timeout=5.0))

    def invalidate_current_digest_cache(self, plugin_id, **kwargs):
        self.digest_bus.invalidate_current_digest_cache(plugin_id, **kwargs)
        events.publish("briefing")

    def briefing_providers(self, period_type: str) -> list[tuple[Package, dict]]:
        return self.digest_bus.providers(period_type)

    _sanitize_briefing_section = staticmethod(digest_bus._sanitize_briefing_section)

    async def collect_briefing_sections(self, **kwargs) -> list[dict]:
        request, options = digest_bus.pull_request(**kwargs)
        return await self.digest_bus.collect_display(request, **options)

    def collect_briefing_sections_sync(self, **kwargs) -> list[dict]:
        return digest_bus.collect_sync(
            loop=self.loop, collect=self.collect_briefing_sections, timeout=BRIEFING_TIMEOUT, **kwargs,
        )


_host: PluginManager | None = None


def host():
    return _host


def set_host(manager):
    global _host
    _host = manager


def schemas():
    return _host.schemas() if _host else []
