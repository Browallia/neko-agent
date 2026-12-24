"""Local plugin lifecycle, configuration, hooks and secondary tools."""

import asyncio
import hashlib
import hmac
import importlib
import inspect
import json
import logging
import math
import os
import shutil
import sys
import tempfile
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any

from fastapi import APIRouter
from jsonschema import Draft202012Validator, FormatChecker
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from backend.core import auth_token, config, events, storage
from backend.core.attention import AttentionInbox
from backend.ops import server_runtime
from backend.plugins import docs, installer, secrets
from backend.plugins import views as plugin_views
from backend.plugins.daemon import ServiceSupervisor
from backend.plugins.manifest import (
    EMPTY_SCHEMA,
    MAX_BUNDLED_SKILL_BYTES,
    MAX_WORKBENCH_UI_BYTES,
    PLUGIN_ID,
    briefing_period_config,
    load_manifest,
    markdown_path,
    matches_config,
    normalize_bundled_skill,
    normalize_view_spec,
    skill_path,
    workbench_asset_path,
)
from backend.plugins.modules import PackageModules
from backend.plugins.sdk import (
    ActionResult,
    BriefingRequest,
    BriefingSection,
    DeliveryResult,
    HostRuntimeInfo,
    NotificationMessage,
    PluginBase,
    PluginContext,
    RuntimeExecutionPort,
    ViewRenderContext,
)
from backend.runtime.codex_profiles import HostCodexProfileFactory
from backend.runtime.provider_registry import registry as runtime_registry

logger = logging.getLogger(__name__)
BUILTINS = config.PROJECT_ROOT / "plugins"
DELIVERY_WINDOW = 30 * 86400
LEASE = 180
FAILURE_LIMIT = 5
WEBHOOK_WINDOW = 60
BRIEFING_TIMEOUT = 3.0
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
    instance: PluginBase | None = None
    modules: PackageModules | None = None
    services: ServiceSupervisor | None = None
    origin: dict = field(default_factory=dict)
    worker: asyncio.Task | None = None
    unsubscribe: list = field(default_factory=list)
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    calls: set[asyncio.Task] = field(default_factory=set)
    active_streams: set[asyncio.Task] = field(default_factory=set)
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
    def module_name(self):
        module = self.manifest["runtime"]["entry"].split(":")[0]
        return f"{self.modules.namespace}.{module}" if self.modules else ""

    def actions(self):
        return {
            action["id"]: action
            for slot in self.manifest.get("ui_slots", [])
            if slot["slot"] in {"settings.panel", "settings.status_card"}
            for action in slot.get("actions", [])
        }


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
        self.tools: dict[str, tuple[Package, dict, PluginBase]] = {}
        self.plugin_skills: dict[str, PluginSkillRecord] = {}
        self.lock = asyncio.Lock()
        self.loop = asyncio.get_running_loop()
        self.webhook_buckets: OrderedDict[tuple[str, str, bool], deque[float]] = (
            OrderedDict()
        )
        self._host_token_digest = (
            hashlib.sha256(token.encode()).digest() if token else None
        )
        self._host_token = token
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
        self.runtime_info = HostRuntimeInfo(
            bool(token),
            ("strong" if strong else "weak") if token else "none",
            bind_host or os.getenv("HOST") or server_runtime.DEFAULT_HOST,
            int(bind_port if bind_port is not None else (os.getenv("PORT") or server_runtime.DEFAULT_PORT)),
            trusted_lan,
        )

    async def start(self):
        self.directory.mkdir(exist_ok=True)
        if self.directory.is_symlink():
            raise PluginError("插件目录禁止使用符号链接")
        for backup in self.directory.glob(".backup-*"):
            plugin_id = backup.name.removeprefix(".backup-")
            if (
                PLUGIN_ID.fullmatch(plugin_id)
                and backup.is_dir()
                and not backup.is_symlink()
            ):
                destination = self.directory / plugin_id
                if destination.exists() or destination.is_symlink():
                    shutil.rmtree(backup)
                else:
                    backup.rename(destination)
        for source in sorted(self.builtins.glob("*/plugin.json")):
            plugin_id = source.parent.name
            if not PLUGIN_ID.fullmatch(plugin_id):
                continue
            with storage.database() as db:
                known = db.execute(
                    "SELECT approved_digest FROM plugins WHERE id=?", (plugin_id,)
                ).fetchone()
            dest = self.directory / plugin_id
            metadata = dest / installer.METADATA
            try:
                if not known and not dest.exists() and not dest.is_symlink():
                    self.copy_builtin(source.parent, dest)
                elif (
                    known
                    and not known["approved_digest"]
                    and dest.is_dir()
                    and not dest.is_symlink()
                    and not metadata.exists()
                    and not metadata.is_symlink()
                    and installer.package_files(source.parent)
                    != installer.package_files(dest)
                ):
                    self.copy_builtin(source.parent, dest, refresh=True)
            except (OSError, installer.SourceError, ValueError, PluginError) as exc:
                logger.warning("内置插件 %s 无法安装：%s", plugin_id, exc)
        for package in sorted(self.directory.iterdir()):
            if PLUGIN_ID.fullmatch(package.name):
                await self.discover(package.name)

    def available(self):
        available = []
        for source in sorted(self.builtins.glob("*/plugin.json")):
            plugin_id = source.parent.name
            dest = self.directory / plugin_id
            if dest.exists() or dest.is_symlink():
                continue
            try:
                manifest = load_manifest(source.parent)
            except (ValueError, OSError):
                continue
            available.append(
                {
                    "id": plugin_id,
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "description": manifest["description"],
                }
            )
        return available

    def copy_builtin(self, source, dest, *, refresh=False):
        with tempfile.TemporaryDirectory(dir=self.directory) as staging:
            copy = Path(staging) / dest.name
            shutil.copytree(
                source,
                copy,
                symlinks=True,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            installer.validate_doc_sizes(installer.package_files(copy))
            if not refresh:
                os.rename(copy, dest)
                return
            if not self.read_package(copy).official:
                raise PluginError("内置插件校验失败")
            backup = self.directory / f".backup-{dest.name}"
            dest.rename(backup)
            try:
                copy.rename(dest)
            except OSError:
                backup.rename(dest)
                raise
            shutil.rmtree(backup)

    async def install_builtin(self, plugin_id):
        async with self.lock:
            if not PLUGIN_ID.fullmatch(plugin_id):
                raise PluginError("内置插件不存在", 404)
            dest = self.directory / plugin_id
            if dest.exists() or dest.is_symlink():
                raise PluginError("插件已安装或目录被占用", 409)
            source = self.builtins / plugin_id
            if not (source / "plugin.json").is_file():
                raise PluginError("内置插件不存在", 404)
            load_manifest(source)
            await asyncio.to_thread(self.copy_builtin, source, dest)
            try:
                with storage.database() as db:
                    db.execute(
                        "UPDATE plugins SET enabled=0, approved_digest='' WHERE id=?",
                        (plugin_id,),
                    )
                package = await self.discover(plugin_id)
                if package is None:
                    raise PluginError("无法安装内置插件")
            except Exception:
                await asyncio.to_thread(shutil.rmtree, dest)
                raise
            self.changed(plugin_id)
            return self.public(package)

    async def registry(self, location):
        _, _, entries = await asyncio.to_thread(installer.read_registry, location)
        return [
            {
                "id": plugin_id,
                "version": entry["latest_version"],
                "latest_version": entry["latest_version"],
                "name": entry["name"]
                if isinstance(entry.get("name"), str)
                else plugin_id,
                "description": entry["description"]
                if isinstance(entry.get("description"), str)
                else "",
                "min_pa_version": entry["min_pa_version"]
                if isinstance(entry.get("min_pa_version"), str)
                else None,
                "sha256": entry["sha256"].lower(),
                "installed": plugin_id in self.packages,
            }
            for plugin_id, entry in entries.items()
        ]

    async def external(self, kind, location, plugin_id=None, *, update=False):
        previous = self.get(plugin_id) if update else None
        if previous and not previous.origin:
            raise PluginError("此插件没有外部更新来源", 409)
        if previous:
            kind, location = previous.origin["kind"], previous.origin["location"]
        with tempfile.TemporaryDirectory(dir=self.directory) as work:
            worker = asyncio.create_task(
                asyncio.to_thread(
                    installer.stage,
                    Path(work),
                    kind,
                    location,
                    plugin_id,
                )
            )
            try:
                source = await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.gather(worker, return_exceptions=True)
                raise
            async with self.lock:
                if previous and self.packages.get(plugin_id) is not previous:
                    raise PluginError("插件在下载期间已变更，请重试", 409)
                package = self.read_package(source)
                destination = self.directory / package.id
                if not previous and (destination.exists() or destination.is_symlink()):
                    raise PluginError("插件已安装或目录被占用", 409)
                if previous and previous.fingerprint == package.fingerprint:
                    return self.public(previous)

                backup = self.directory / f".backup-{package.id}"
                was_enabled = previous.enabled if previous else False
                if previous:
                    await self.unload(previous)
                try:
                    with storage.database() as db:
                        db.execute(
                            "INSERT OR IGNORE INTO plugins (id) VALUES (?)",
                            (package.id,),
                        )
                        db.execute(
                            "UPDATE plugins SET enabled=0, approved_digest='' WHERE id=?",
                            (package.id,),
                        )
                        if previous:
                            destination.rename(backup)
                        source.rename(destination)
                except Exception:
                    if not source.exists() and destination.exists():
                        destination.rename(source)
                    if previous:
                        if backup.exists():
                            backup.rename(destination)
                        if was_enabled:
                            await self.load(previous)
                    raise
                package.source = destination
                self.packages[package.id] = package
                if previous:
                    self.clear_webhook_buckets(package.id)
                    shutil.rmtree(backup, ignore_errors=True)
                self.changed(package.id)
                return self.public(package)

    def read_package(self, source):
        manifest = load_manifest(source)
        plugin_id = manifest["id"]
        files = installer.package_files(source)
        if (
            sum(
                len(content) for name, content in files.items() if docs.asset_type(name)
            )
            > docs.MAX_ASSETS_BYTES
        ):
            raise ValueError("插件文档图片总大小超限")
        # Validate and fingerprint the same immutable package snapshot.
        if "plugin.json" not in files or json.loads(files["plugin.json"]) != manifest:
            raise ValueError("插件清单读取期间发生变更")
        module = manifest["runtime"]["entry"].split(":")[0]
        entry_name = f"{module}.py"
        if entry_name not in files or f"{module}/__init__.py" in files:
            raise ValueError("缺少有效的插件入口")
        manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
        digest = hashlib.sha256(manifest_bytes + b"\0" + files[entry_name])
        extra_files = sorted(files.keys() - {entry_name, "plugin.json"})
        if extra_files:
            digest = hashlib.sha256(b"NEKO-PLUGIN-V2\0" + digest.digest())
        for name in extra_files:
            content = files[name]
            digest.update(
                b"\0" + name.encode() + b"\0" + hashlib.sha256(content).digest()
            )
        origin = {}
        metadata = source / installer.METADATA
        if metadata.is_file():
            origin = json.loads(installer.safe_file(metadata, 8192))
            if (
                not isinstance(origin, dict)
                or origin.get("kind") not in {"local", "github", "registry", "archive"}
                or not isinstance(origin.get("location"), str)
            ):
                raise ValueError("无效的插件安装记录")
        official = False
        builtin = self.builtins / plugin_id
        if not origin and builtin.is_dir():
            try:
                official = installer.package_files(builtin) == files
            except (OSError, ValueError):
                pass
        config_path = self.config_path(plugin_id)
        if config_path.is_symlink():
            raise ValueError("配置文件禁止符号链接")
        saved = json.loads(config_path.read_text()) if config_path.exists() else {}
        if not isinstance(saved, dict):
            raise ValueError("无效的插件配置")
        fields = manifest.get("config_schema", EMPTY_SCHEMA).get("properties", {})
        cfg = {
            key: spec["default"] for key, spec in fields.items() if "default" in spec
        }
        cfg.update(
            {
                key: value
                for key, value in saved.items()
                if key in fields and not fields[key].get("x-secret")
            }
        )
        values = {
            key: value
            for key, value in self.vault.read(plugin_id).items()
            if fields.get(key, {}).get("x-secret")
        }
        self.validate_values(manifest.get("config_schema", EMPTY_SCHEMA), cfg | values)
        return Package(
            manifest,
            source,
            official,
            MappingProxyType(files),
            digest.hexdigest(),
            False,
            cfg,
            values,
            origin=origin,
        )

    async def discover(self, plugin_id):
        try:
            package = self.read_package(self.directory / plugin_id)
            with storage.database() as db:
                db.execute(
                    "INSERT OR IGNORE INTO plugins (id) VALUES (?)", (plugin_id,)
                )
                row = db.execute(
                    "SELECT enabled,approved_digest,builtin_digest FROM plugins WHERE id=?",
                    (plugin_id,),
                ).fetchone()
                package.approved = package.fingerprint in (
                    row["approved_digest"],
                    row["builtin_digest"],
                )
                if package.official and not row["approved_digest"]:
                    db.execute(
                        "UPDATE plugins SET builtin_digest=? WHERE id=?",
                        (package.fingerprint, plugin_id),
                    )
                package.enabled = bool(row["enabled"]) and (
                    package.official or package.approved
                )
                if row["enabled"] and not package.enabled:
                    db.execute("UPDATE plugins SET enabled=0 WHERE id=?", (plugin_id,))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, PluginError):
            logger.warning("插件 %s 无法读取或校验", plugin_id)
            return None
        self.packages[plugin_id] = package
        if package.enabled:
            await self.load(package)
        return package

    def config_path(self, plugin_id):
        parent = self.root / "plugin_data"
        directory = parent / plugin_id
        if directory.is_symlink() or parent.is_symlink():
            raise PluginError("插件配置目录禁止使用符号链接")
        return directory / "config.json"

    def get(self, plugin_id):
        package = self.packages.get(plugin_id)
        if package is None:
            raise PluginError("插件不存在", 404)
        return package

    async def read_doc(self, plugin_id, topic=None, path=None):
        package = self.get(plugin_id)
        meta = docs.metadata(package.manifest, package.files)
        if not meta or (topic is not None and path is not None):
            raise PluginError("文档不存在", 404)
        topics = meta.get("topics", [])
        selected = next(
            (item for item in topics if item["id"] == topic or item["path"] == path),
            None,
        )
        if topic is not None and selected is None:
            raise PluginError("文档不存在", 404)
        path = selected["path"] if selected else meta["entry"] if path is None else path
        if not markdown_path(path) or path not in package.files:
            raise PluginError("文档不存在", 404)
        content = package.files[path]
        if len(content) > docs.MAX_DOC_BYTES:
            raise PluginError("文档大小超限", 413)
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise PluginError("文档编码无效", 422) from None
        title = (selected or meta)["title"]
        return secrets.redact_data(
            {
                "plugin_id": plugin_id,
                "title": title,
                "path": path,
                "topics": topics,
                "quick_links": meta.get("quick_links", []),
                "content": text,
                "base_dir": path.rpartition("/")[0],
            },
            package.secrets.values(),
        )

    async def read_doc_asset(self, plugin_id, path):
        package = self.get(plugin_id)
        media_type = docs.asset_type(path)
        if not media_type or path not in package.files:
            raise PluginError("文档图片不存在", 404)
        data = package.files[path]
        if len(data) > docs.MAX_ASSET_BYTES:
            raise PluginError("文档图片大小超限", 413)
        if not docs.matches_magic(data, media_type):
            raise PluginError("文档图片格式无效", 415)
        return data, media_type

    async def read_workbench_asset(self, plugin_id, path):
        package = self.get(plugin_id)
        if (
            not package.enabled
            or package.instance is None
            or not (package.official or package.approved)
            or package.broken
            or package.failures >= FAILURE_LIMIT
            or package.missing()
        ):
            raise PluginError("插件工作台未启用", 404)
        declared = {}
        for slot in package.manifest.get("ui_slots", []):
            if slot.get("slot") != "workspace.nav":
                continue
            if entry := slot.get("entry"):
                declared[entry] = "text/javascript; charset=utf-8"
            if style := slot.get("style"):
                declared[style] = "text/css; charset=utf-8"
        media_type = declared.get(path)
        if (
            not media_type
            or not (
                workbench_asset_path(path, ".js") or workbench_asset_path(path, ".css")
            )
            or path not in package.files
        ):
            raise PluginError("工作台资源不存在", 404)
        data = package.files[path]
        if len(data) > MAX_WORKBENCH_UI_BYTES:
            raise PluginError("工作台资源大小超限", 413)
        return data, media_type

    def navigation(self, package):
        return [
            dict(
                plugin_id=package.id,
                id=slot["id"],
                label=slot["label"],
                route_hash=slot["route_hash"],
                workbench=slot.get("workbench", ""),
                entry=slot.get("entry", ""),
                style=slot.get("style", ""),
                fingerprint=package.fingerprint,
                order=slot.get("order", 0),
                icon=slot.get("icon", ""),
                **package.badge,
            )
            for slot in package.manifest.get("ui_slots", [])
            if slot["slot"] == "workspace.nav"
        ]

    def set_badge(self, package, count, label, tone):
        from backend.safety.secret_detector import redact_secrets

        if not package.enabled or self.packages.get(package.id) is not package:
            return
        package.badge = dict(
            badge_count=count,
            badge_label=secrets.redact(redact_secrets(label)),
            badge_tone=tone,
        )
        for nav in self.navigation(package):
            events.publish(
                "plugin_nav",
                package.id,
                dict(plugin_id=package.id, nav_id=nav["id"], **package.badge),
            )

    def public(self, package):
        fields = package.schema.get("properties", {})
        cfg = dict(package.config)
        for key, spec in fields.items():
            if spec.get("x-secret"):
                cfg[key] = ""
                cfg[f"{key}_configured"] = bool(package.secrets.get(key))
        status = "disabled"
        if package.enabled:
            status = (
                "degraded"
                if package.broken or package.failures >= FAILURE_LIMIT
                else "needs_config"
                if package.missing()
                else "active"
            )
        panel = None
        if package.instance and any(
            slot["slot"] == "settings.status_card"
            for slot in package.manifest.get("ui_slots", [])
        ):
            try:
                result = package.instance.get_status_panel()
                if isinstance(result, dict):
                    panel = json.loads(json.dumps(result, allow_nan=False))
            except Exception:
                logger.warning("插件 %s 状态面板读取失败", package.id)
        docs_meta = docs.metadata(package.manifest, package.files)
        return {
            "workspace_nav": secrets.redact_data(self.navigation(package))
            if status == "active" and package.instance
            else [],
            "has_docs": docs_meta is not None,
            "docs_meta": secrets.redact_data(docs_meta, package.secrets.values()),
            "manifest": secrets.redact_data(package.manifest, package.secrets.values()),
            "config": secrets.redact_data(cfg, package.secrets.values()),
            "host_preferences": self.host_preferences(package),
            "bundled_skills": self.package_skills_view(package),
            "views": self.package_views_view(package),
            "enabled": package.enabled,
            "status": status,
            "trust_level": "official" if package.official else "local",
            "requires_trust": not (package.official or package.approved),
            "fingerprint": package.fingerprint,
            "update_source": package.origin.get("kind"),
            "status_panel": secrets.redact_data(panel, package.secrets.values()),
            "actions": {
                name: action["label"] for name, action in package.actions().items()
            },
            "actions_without_config": [
                name
                for name, action in package.actions().items()
                if not action.get("requires_configured", True)
            ],
            "missing": package.missing(),
        }

    @staticmethod
    def validate_values(schema, values):
        # Required fields may be filled over several saves. Their absence is reported separately.
        validator = Draft202012Validator(
            {**schema, "required": [], "additionalProperties": False},
            format_checker=FormatChecker(),
        )
        if not validator.is_valid(values):
            raise PluginError("插件配置不符合 Schema")

    async def configure(self, plugin_id, patch, clear):
        async with self.lock:
            package = self.get(plugin_id)
            fields = package.schema.get("properties", {})
            secret_fields = {k for k, v in fields.items() if v.get("x-secret")}
            if not patch.keys() <= fields.keys() or not set(clear) <= secret_fields:
                raise PluginError("配置包含未知字段")
            cfg = dict(package.config)
            values = dict(package.secrets)
            for key in clear:
                values.pop(key, None)
            for key, value in patch.items():
                if key in secret_fields:
                    if isinstance(value, str):
                        # A declared pattern applies to the credential as entered.
                        if "pattern" not in fields[key]:
                            value = value.strip()
                        if not value:
                            continue
                    values[key] = value
                else:
                    cfg[key] = value
            self.validate_values(package.schema, cfg | values)
            encoded = json.dumps(cfg, ensure_ascii=False, allow_nan=False)
            if secrets.redact_data(cfg) != cfg or any(
                secrets.contains(cfg, v)
                for v in (*package.secrets.values(), *values.values())
            ):
                raise PluginError("普通配置不能包含凭证")
            if package.instance:
                try:
                    package.instance.validate_config(MappingProxyType(cfg))
                except ValueError:
                    raise PluginError("插件配置值无效") from None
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
        if cfg == package.config:
            if values != package.secrets:
                self.vault.write_fields(package.id, values)
            return
        path = self.config_path(package.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            raise PluginError("配置文件禁止符号链接")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            try:
                file.write(encoded)
                file.flush()
                if values != package.secrets:
                    self.vault.write_fields(package.id, values)
                try:
                    temporary.replace(path)
                except OSError:
                    if values != package.secrets:
                        self.vault.write_fields(package.id, package.secrets)
                    raise
            finally:
                temporary.unlink(missing_ok=True)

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
            package.modules = PackageModules(module_name, package.source, package.files)
            sys.meta_path.insert(0, package.modules)
            entry = importlib.import_module(f"{module_name}.{module}")
            plugin_class = getattr(entry, cls)
            if not issubclass(plugin_class, PluginBase):
                raise TypeError("插件入口必须继承 PluginBase")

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
            vault = secrets.ScopedVault(self.vault, package.id) if 'secrets:own' in permissions else None

            def current():
                return package.generation is generation and (
                    loading or (package.instance is instance and package.failures < FAILURE_LIMIT)
                )

            def result(ok):
                if not loading and current():
                    self.note_result(package, ok)

            async def refresh(pid):
                entry = runtime_registry.get(pid)
                if not current() or not entry or entry.plugin_id != package.id:
                    raise ValueError('provider is not active')
                return await runtime_registry.refresh_provider(pid)

            async def sync():
                if current() and 'runtime:provider' in permissions:
                    await runtime_registry.sync_plugin(package, instance, result, current)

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
                    if 'runtime:codex_profile' in permissions else None,
                    notify_providers_changed=sync,
                    refresh_runtime_provider=refresh if "runtime:provider" in permissions else None,
                    data_dir=data_dir if "storage:own" in permissions else None,
                    services=package.services,
                    notify_state_changed=partial(self.changed, package.id),
                    spawn_allowed=package.services.allowed
                    if package.services
                    else frozenset(),
                )
            )
            instance.validate_config(instance.ctx.config)
            for hook in package.manifest.get("hooks", []):
                if not callable(getattr(instance, hook["handler"], None)):
                    raise ValueError("缺少 Hook")
            for webhook in package.manifest.get("webhooks", []):
                if not inspect.iscoroutinefunction(
                    getattr(instance, webhook["handler"], None)
                ):
                    raise ValueError("缺少异步 Webhook 处理器")
            if package.manifest.get("tools") and not callable(
                getattr(instance, "invoke_tool", None)
            ):
                raise ValueError("缺少工具入口")
            if "briefing" in package.manifest.get(
                "capabilities", []
            ) and not inspect.iscoroutinefunction(
                getattr(instance, "build_briefing_section", None)
            ):
                raise ValueError("缺少异步简报构建入口")
            for channel in package.manifest.get("channels", []):
                self.channel(instance, channel["id"])
            async with asyncio.timeout(package.timeout):
                await instance.on_load()
                if "api" in package.manifest["capabilities"]:
                    package.router = instance.get_api_router()
                    if package.router is not None and not isinstance(
                        package.router, APIRouter
                    ):
                        raise TypeError("插件 API 必须使用 APIRouter")
                if 'runtime:provider' in permissions:
                    await sync()
                if not current():
                    raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as exc:
            loading = False
            await runtime_registry.close(runtime_registry.detach(package.id))
            logger.warning("插件 %s 加载失败", package.id)
            if instance:
                await self.close_instance(package, instance)
            await self.close_runtime(package)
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
                    db.execute('DELETE FROM settings WHERE key GLOB ?', (f'provider_thread:{r.descriptor.provider_id}:*',))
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
        if instance:
            await self.close_instance(package, instance)
        await self.close_runtime(package)
        secrets.register(package.id, ())

    async def close_runtime(self, package):
        try:
            if package.services:
                await package.services.close()
        finally:
            package.services = None
            if package.modules:
                namespace = package.modules.namespace
                for name in list(sys.modules):
                    if name == namespace or name.startswith(namespace + "."):
                        sys.modules.pop(name, None)
                if package.modules in sys.meta_path:
                    sys.meta_path.remove(package.modules)
                package.modules = None

    async def enable(self, plugin_id, enabled, fingerprint=None, *, confirm=False):
        async with self.lock:
            package = self.get(plugin_id)
            if enabled and (
                (fingerprint is not None and fingerprint != package.fingerprint)
                or (
                    confirm
                    and not (package.official or package.approved)
                    and not fingerprint
                )
            ):
                raise PluginError("请确认当前插件指纹后启用", 409)
            with storage.database() as db:
                if enabled:
                    db.execute(
                        "UPDATE plugins SET enabled=1, approved_digest=? WHERE id=?",
                        ("" if package.official else package.fingerprint, plugin_id),
                    )
                else:
                    db.execute("UPDATE plugins SET enabled=0 WHERE id=?", (plugin_id,))
            if enabled:
                package.approved = True
            package.enabled = enabled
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
            self.vault.write(plugin_id, {})
            HostCodexProfileFactory(self.root, plugin_id).cleanup_all()
            secrets.forget_plugin(plugin_id)
            shutil.rmtree(package.source)
            self.packages.pop(plugin_id)
            self.clear_webhook_buckets(plugin_id)
            # Keep the disabled row so a bundled package stays uninstalled on restart.
            with storage.database() as db:
                db.execute(
                    "UPDATE plugins SET enabled=0, approved_digest='' WHERE id=?",
                    (plugin_id,),
                )
                db.execute(
                    "DELETE FROM plugin_delivery_log WHERE plugin_id=?", (plugin_id,)
                )
                storage.delete_plugin_briefing_sections(db, plugin_id)
                db.execute(
                    "DELETE FROM settings WHERE key=?",
                    (PLUGIN_HOST_PREFS_PREFIX + plugin_id,),
                )
            self.changed(plugin_id)

    async def close(self):
        async with self.lock:
            for package in self.packages.values():
                await self.unload(package)

    @staticmethod
    def enqueue(package, instance, event, data):
        if (
            package.instance is not instance
            or package.missing()
            or package.failures >= FAILURE_LIMIT
        ):
            return
        try:
            package.queue.put_nowait((event, data))
        except asyncio.QueueFull:
            logger.warning("插件 %s 事件队列已满", package.id)

    async def consume(self, package):
        queue = package.queue
        while True:
            event, data = await queue.get()
            try:
                if package.failures < FAILURE_LIMIT:
                    await self.dispatch_hooks(package, event, secrets.redact_data(data))
            except Exception:
                logger.warning("插件 %s Hook 执行失败", package.id)
                self.note_result(package, False)
            finally:
                queue.task_done()

    async def dispatch_hooks(self, package, event, data):
        for hook in package.manifest["hooks"]:
            if hook["event"] != event or any(
                data.get(k) != v for k, v in hook.get("filter", {}).items()
            ):
                continue
            async with asyncio.timeout(package.timeout):
                handler = getattr(package.instance, hook["handler"])
                outcome = await handler(event, dict(data))
            if isinstance(outcome, DeliveryResult):
                self.note_result(package, outcome.ok, outcome.skipped_reason)
            elif outcome is not None:
                self.note_result(package, True)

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

    @staticmethod
    def reserve(key, stamp):
        with storage.database() as db:
            db.execute(
                "DELETE FROM plugin_delivery_log WHERE stamp<?",
                (stamp - DELIVERY_WINDOW,),
            )
            return (
                db.execute(
                    """INSERT INTO plugin_delivery_log VALUES (?,?,?,'pending',?)
                   ON CONFLICT(plugin_id,channel_id,dedup_key) DO UPDATE
                   SET state='pending',stamp=excluded.stamp
                   WHERE state IN ('failed','skipped') OR (state='pending' AND stamp<?)
                   RETURNING stamp""",
                    (*key, stamp, stamp - LEASE),
                ).fetchone()
                is not None
            )

    @staticmethod
    def settle(key, stamp, state):
        with storage.database() as db:
            db.execute(
                """UPDATE plugin_delivery_log SET state=?
                   WHERE plugin_id=? AND channel_id=? AND dedup_key=? AND stamp=?""",
                (state, *key, stamp),
            )

    async def deliver(self, package, channel, message):
        if not message.dedup_key:
            return await channel.send(message)
        key = (package.id, channel.channel_id, message.dedup_key)
        stamp = time.time()
        reservation = asyncio.create_task(asyncio.to_thread(self.reserve, key, stamp))
        try:
            reserved = await asyncio.shield(reservation)
        except asyncio.CancelledError:
            if await reservation:
                await asyncio.to_thread(self.settle, key, stamp, "failed")
            raise
        if not reserved:
            return DeliveryResult(
                True, channel.channel_id, skipped_reason="deduplicated"
            )
        state = "failed"
        try:
            result = await channel.send(message)
            state = (
                "skipped"
                if result.skipped_reason
                else "sent"
                if result.ok
                else "failed"
            )
            return result
        finally:
            await asyncio.to_thread(self.settle, key, stamp, state)

    async def notify_user(self, message: NotificationMessage, channels=None):
        selected = []
        for package in self.packages.values():
            if (
                not package.instance
                or package.missing()
                or package.failures >= FAILURE_LIMIT
            ):
                continue
            for declaration in package.manifest.get("channels", []):
                channel_id = declaration["id"]
                categories = declaration.get("categories")
                if channels is not None and channel_id not in channels:
                    continue
                if (
                    channels is None
                    and categories
                    and message.category not in categories
                ):
                    continue
                channel = self.channel(package.instance, channel_id)
                selected.append(
                    self.notify_channel(package, package.instance, channel, message)
                )
        return await asyncio.gather(*selected)

    async def notify_channel(self, package, instance, channel, message):
        try:
            result = await self.perform(
                package, instance, self.deliver, package, channel, message
            )
        except PluginError as exc:
            return DeliveryResult(False, channel.channel_id, error=str(exc))
        self.note_result(package, result.ok, result.skipped_reason)
        return result

    def get_webhook(self, plugin_id, endpoint):
        package = self.get(plugin_id)
        for webhook in package.manifest.get("webhooks", []):
            if webhook["endpoint"] == endpoint:
                break
        else:
            raise PluginError("Webhook 不存在", 404)
        if (
            not package.enabled
            or not package.instance
            or package.failures >= FAILURE_LIMIT
        ):
            raise PluginError("Webhook 插件未启用或不可用", 409)
        return package, webhook

    def webhook_secret(self, package, webhook):
        value = package.secrets.get(webhook["auth"]["secret_field"], "")
        if len(value) < 24 or (
            self._host_token_digest is not None
            and hmac.compare_digest(
                hashlib.sha256(value.encode()).digest(), self._host_token_digest
            )
        ):
            raise PluginError("Webhook 凭证未配置或不可用", 503)
        return value

    def clear_webhook_buckets(self, plugin_id):
        for key in list(self.webhook_buckets):
            if key[0] == plugin_id:
                del self.webhook_buckets[key]

    def reserve_webhook(self, plugin_id, endpoint, limit, *, authenticated):
        # Ingress runs on the manager's event loop. There are no awaits between
        # pruning, checking and reserving a slot.
        now = time.monotonic()
        cutoff = now - WEBHOOK_WINDOW
        buckets = self.webhook_buckets
        while buckets and next(iter(buckets.values()))[-1] <= cutoff:
            buckets.popitem(last=False)
        key = (plugin_id, endpoint, authenticated)
        bucket = buckets.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return max(1, math.ceil(bucket[len(bucket) - limit] - cutoff))
        bucket.append(now)
        buckets.move_to_end(key)
        return 0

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
        package = self.get(plugin_id)
        if action not in package.actions():
            raise PluginError("插件动作不存在", 404)
        if not package.instance:
            raise PluginError("请先启用插件", 409)
        if (
            package.actions()[action].get("requires_configured", True)
            and package.missing()
        ):
            raise PluginError("请先填写插件必填配置", 409)
        handler = getattr(package.instance, action, None)
        if not callable(handler):
            raise PluginError("插件动作不存在", 404)
        result = await self.perform(package, package.instance, handler)
        if isinstance(result, DeliveryResult):
            self.note_result(package, result.ok, result.skipped_reason)
            return secrets.redact_data(asdict(result))
        if isinstance(result, ActionResult):
            result = asdict(result)
        return secrets.redact_data(result)

    def rebuild_tools(self):
        from backend.agent.tool_schemas import TOOLS

        tools = {}
        reserved = {schema["function"]["name"] for schema in TOOLS} | {
            "invoke_app_tool"
        }
        for package in self.packages.values():
            if not package.instance or package.missing():
                continue
            for tool in package.manifest.get("tools", []):
                name = tool["name"]
                # API providers accept letters, digits, underscores and hyphens in tool names.
                canonical = f"plugin__{package.id}__{name}"
                tools[canonical] = (package, tool, package.instance)
                if package.official and name not in reserved and name not in tools:
                    tools[name] = (package, tool, package.instance)
        self.tools = tools

    def schemas(self):
        found = []
        for name, (package, tool, instance) in self.tools.items():
            if package.failures >= FAILURE_LIMIT:
                continue
            if name.startswith("plugin__") and self.tools.get(tool["name"]) == (
                package,
                tool,
                instance,
            ):
                continue
            found.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": tool["description"],
                        "parameters": tool["parameters"],
                    },
                }
            )
        return found

    def invoke_sync(self, name, args, binding):
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is self.loop:
            raise PluginError("插件工具必须从工作线程调用", 500)
        future = asyncio.run_coroutine_threadsafe(
            self.invoke(name, args, binding), self.loop
        )
        return future.result()

    def binding(self, name):
        binding = self.tools.get(name)
        if binding and binding[0].failures < FAILURE_LIMIT:
            return binding
        return None

    async def invoke(self, name, args, expected):
        binding = self.binding(name)
        if binding is not expected:
            # Re-check identity after policy evaluation and any approval wait.
            if (
                not binding
                or binding[0] is not expected[0]
                or binding[1] is not expected[1]
                or binding[2] is not expected[2]
            ):
                raise PluginError("插件工具已停用或重载", 409)
        package, tool, instance = binding
        if not Draft202012Validator(tool["parameters"]).is_valid(args):
            raise PluginError("插件工具参数无效")
        args = secrets.redact_data(args)
        result = await self.perform(
            package, instance, instance.invoke_tool, tool["name"], args
        )
        if not isinstance(result, dict):
            raise PluginError("插件工具返回无效", 502)
        self.note_result(package, bool(result.get("ok")), result.get("skipped", ""))
        return secrets.redact_data(result)

    @staticmethod
    def _parse_bundled_skill(raw_bytes: bytes, fallback_slug: str) -> dict | None:
        from backend.knowledge import skills as knowledge_skills

        if len(raw_bytes) > MAX_BUNDLED_SKILL_BYTES:
            return None
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        parsed = knowledge_skills.parse_skill_markdown(text, fallback_slug=fallback_slug)
        if not parsed:
            return None
        try:
            knowledge_skills.validate(
                parsed["title"],
                parsed["trigger"],
                parsed["executor"],
                parsed["content"],
            )
        except Exception:
            return None
        return parsed

    def rebuild_skills(self):
        previous_keys = set(self.plugin_skills)
        previous_signatures = {
            k: (v.title, v.trigger, v.executor, v.priority, v.content)
            for k, v in self.plugin_skills.items()
        }
        rebuilt: dict[str, PluginSkillRecord] = {}
        now_iso = datetime.now(UTC).isoformat()
        for package in self.packages.values():
            if (
                not package.enabled
                or not package.instance
                or package.broken
                or package.failures >= FAILURE_LIMIT
                or package.missing()
            ):
                continue
            declared = package.manifest.get("bundled_skills", [])
            if not declared or "skills" not in package.manifest.get("capabilities", []):
                continue
            for raw_entry in declared:
                entry = normalize_bundled_skill(raw_entry)
                if not entry or not skill_path(entry["path"]):
                    continue
                if entry["match_config"] and not matches_config(
                    entry["match_config"], package.config
                ):
                    continue
                raw_bytes = package.files.get(entry["path"])
                if raw_bytes is None:
                    logger.warning(
                        "插件 %s 缺少内置 Skill 文件：%s", package.id, entry["path"]
                    )
                    continue
                parsed = self._parse_bundled_skill(raw_bytes, entry["slug"])
                if not parsed:
                    logger.warning(
                        "插件 %s 内置 Skill 格式或内容校验失败：%s",
                        package.id,
                        entry["path"],
                    )
                    continue
                canonical = f"{package.id}:{entry['slug']}"
                existing = self.plugin_skills.get(canonical)
                rebuilt[canonical] = PluginSkillRecord(
                    canonical_slug=canonical,
                    slug=entry["slug"],
                    plugin_id=package.id,
                    plugin_name=package.manifest.get("name", package.id),
                    path=entry["path"],
                    priority=entry["priority"],
                    title=parsed["title"],
                    trigger=parsed["trigger"],
                    executor=parsed["executor"],
                    content=parsed["content"],
                    updated_at=existing.updated_at if existing else now_iso,
                )
        self.plugin_skills = rebuilt
        new_signatures = {
            k: (v.title, v.trigger, v.executor, v.priority, v.content)
            for k, v in rebuilt.items()
        }
        if previous_keys != set(rebuilt) or previous_signatures != new_signatures:
            events.publish("skills")

    def skills(self) -> Mapping[str, PluginSkillRecord]:
        return MappingProxyType(self.plugin_skills)

    @staticmethod
    def declared_views(package: Package) -> list[dict]:
        if "views" not in package.manifest.get("capabilities", []):
            return []
        raw_views = package.manifest.get("views", [])
        if not isinstance(raw_views, list):
            return []
        return [normalize_view_spec(v) for v in raw_views if isinstance(v, dict)]

    def default_host_preferences(self, package: Package) -> dict:
        daily_cfg = briefing_period_config(package.manifest, "daily")
        weekly_cfg = briefing_period_config(package.manifest, "weekly")
        view_items = {
            spec["id"]: {
                "enabled": bool(spec["enabled_by_default"]),
                "live_render": bool(spec["default_live_render"]),
                "quick_entry": bool(spec["quick_entry"]),
            }
            for spec in self.declared_views(package)
        }
        return {
            "briefing": {
                "daily_enabled": bool(daily_cfg["enabled_by_default"]) if daily_cfg else False,
                "weekly_enabled": bool(weekly_cfg["enabled_by_default"]) if weekly_cfg else False,
                "density": "detailed",
                "show_metrics": True,
                "show_highlights": True,
                "show_alerts": True,
                "show_sparkline": True,
            },
            "views": {
                "quick_entry_enabled": True,
                "default_renderer": "auto",
                "items": view_items,
            },
        }

    def host_preferences(self, package: Package) -> dict:
        defaults = self.default_host_preferences(package)
        try:
            with storage.database() as db:
                row = db.execute(
                    "SELECT value FROM settings WHERE key=?",
                    (PLUGIN_HOST_PREFS_PREFIX + package.id,),
                ).fetchone()
        except Exception:
            return defaults
        if not row:
            return defaults
        try:
            saved = json.loads(row["value"])
        except (ValueError, TypeError):
            return defaults
        if not isinstance(saved, dict):
            return defaults
        merged = {
            "briefing": dict(defaults["briefing"]),
            "views": {
                "quick_entry_enabled": defaults["views"]["quick_entry_enabled"],
                "default_renderer": defaults["views"]["default_renderer"],
                "items": {
                    vid: dict(vpref)
                    for vid, vpref in defaults["views"]["items"].items()
                },
            },
        }
        saved_brief = saved.get("briefing")
        if isinstance(saved_brief, dict):
            for key in (
                "daily_enabled",
                "weekly_enabled",
                "show_metrics",
                "show_highlights",
                "show_alerts",
                "show_sparkline",
            ):
                if type(saved_brief.get(key)) is bool:
                    merged["briefing"][key] = saved_brief[key]
            if saved_brief.get("density") in ("compact", "detailed"):
                merged["briefing"]["density"] = saved_brief["density"]
        saved_views = saved.get("views")
        if isinstance(saved_views, dict):
            if type(saved_views.get("quick_entry_enabled")) is bool:
                merged["views"]["quick_entry_enabled"] = saved_views["quick_entry_enabled"]
            if saved_views.get("default_renderer") in ("auto", "declarative", "sandbox_html"):
                merged["views"]["default_renderer"] = saved_views["default_renderer"]
            saved_items = saved_views.get("items")
            if isinstance(saved_items, dict):
                for vid, vpref in merged["views"]["items"].items():
                    override = saved_items.get(vid)
                    if not isinstance(override, dict):
                        continue
                    for key in ("enabled", "live_render", "quick_entry"):
                        if type(override.get(key)) is bool:
                            vpref[key] = override[key]
        return merged

    async def update_host_preferences(self, plugin_id: str, patch: dict) -> dict:
        async with self.lock:
            package = self.get(plugin_id)
            if not isinstance(patch, dict) or not (patch.keys() <= {"briefing", "views"}):
                raise PluginError("无效的插件展示偏好设置")
            current = self.host_preferences(package)
            if "briefing" in patch:
                bpatch = patch["briefing"]
                if not isinstance(bpatch, dict):
                    raise PluginError("无效的简报偏好设置")
                allowed_b = {
                    "daily_enabled",
                    "weekly_enabled",
                    "density",
                    "show_metrics",
                    "show_highlights",
                    "show_alerts",
                    "show_sparkline",
                }
                if not (bpatch.keys() <= allowed_b):
                    raise PluginError("简报偏好包含未知字段")
                for key in (
                    "daily_enabled",
                    "weekly_enabled",
                    "show_metrics",
                    "show_highlights",
                    "show_alerts",
                    "show_sparkline",
                ):
                    if key in bpatch:
                        if type(bpatch[key]) is not bool:
                            raise PluginError(f"{key} 必须为布尔值")
                        current["briefing"][key] = bpatch[key]
                if "density" in bpatch:
                    if bpatch["density"] not in ("compact", "detailed"):
                        raise PluginError("density 必须为 compact 或 detailed")
                    current["briefing"]["density"] = bpatch["density"]
            if "views" in patch:
                vpatch = patch["views"]
                if not isinstance(vpatch, dict):
                    raise PluginError("无效的看板偏好设置")
                allowed_v = {"quick_entry_enabled", "default_renderer", "items"}
                if not (vpatch.keys() <= allowed_v):
                    raise PluginError("无效的看板偏好设置")
                if "quick_entry_enabled" in vpatch:
                    if type(vpatch["quick_entry_enabled"]) is not bool:
                        raise PluginError("quick_entry_enabled 必须为布尔值")
                    current["views"]["quick_entry_enabled"] = vpatch["quick_entry_enabled"]
                if "default_renderer" in vpatch:
                    if vpatch["default_renderer"] not in ("auto", "declarative", "sandbox_html"):
                        raise PluginError("default_renderer 无效")
                    current["views"]["default_renderer"] = vpatch["default_renderer"]
                if "items" in vpatch:
                    ipatch = vpatch["items"]
                    if not isinstance(ipatch, dict):
                        raise PluginError("views.items 必须为对象")
                    declared_ids = set(current["views"]["items"].keys())
                    for vid, vov in ipatch.items():
                        if vid not in declared_ids:
                            raise PluginError(f"插件未声明视图：{vid}")
                        if not isinstance(vov, dict) or not (
                            vov.keys() <= {"enabled", "live_render", "quick_entry"}
                        ):
                            raise PluginError(f"视图 {vid} 偏好包含未知字段")
                        for key in ("enabled", "live_render", "quick_entry"):
                            if key in vov:
                                if type(vov[key]) is not bool:
                                    raise PluginError(f"{vid}.{key} 必须为布尔值")
                                current["views"]["items"][vid][key] = vov[key]

            with storage.database() as db:
                db.execute(
                    """INSERT INTO settings(key, value) VALUES (?, ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (
                        PLUGIN_HOST_PREFS_PREFIX + package.id,
                        json.dumps(current, ensure_ascii=False),
                    ),
                )
            self.changed(package.id)
            events.publish("briefing")
            return self.public(package)

    def view_preferences(self, package: Package, view_id: str) -> dict[str, bool]:
        prefs = self.host_preferences(package)["views"]
        item = prefs.get("items", {}).get(view_id)
        if isinstance(item, dict):
            return {
                "enabled": bool(item.get("enabled", True)),
                "live_render": bool(item.get("live_render", True)),
                "quick_entry": bool(
                    prefs.get("quick_entry_enabled", True)
                    and item.get("enabled", True)
                    and item.get("quick_entry", False)
                ),
            }
        return {"enabled": True, "live_render": True, "quick_entry": False}

    def package_views_view(self, package: Package) -> list[dict]:
        prefs = self.host_preferences(package)["views"]
        items_prefs = prefs.get("items", {})
        ready = (
            package.enabled
            and package.instance is not None
            and not package.broken
            and package.failures < FAILURE_LIMIT
            and not package.missing()
        )
        result = []
        for spec in self.declared_views(package):
            vid = spec["id"]
            vpref = items_prefs.get(
                vid,
                {
                    "enabled": spec["enabled_by_default"],
                    "live_render": spec["default_live_render"],
                    "quick_entry": spec["quick_entry"],
                },
            )
            result.append(
                {
                    **spec,
                    "enabled": bool(vpref.get("enabled", True)),
                    "live_render": bool(vpref.get("live_render", True)),
                    "quick_entry_active": bool(
                        prefs.get("quick_entry_enabled", True)
                        and vpref.get("enabled", True)
                        and vpref.get("quick_entry", False)
                    ),
                    "quick_entry_pref": bool(vpref.get("quick_entry", False)),
                    "ready": ready,
                }
            )
        return result

    def _get_view_spec(self, package: Package, view_id: str) -> dict:
        for spec in self.declared_views(package):
            if spec["id"] == view_id:
                return spec
        raise PluginError("插件视图不存在", 404)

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
        package = self.get(plugin_id)
        spec = self._get_view_spec(package, view_id)
        vpref = self.view_preferences(package, view_id)
        if not allow_disabled and not vpref["enabled"]:
            raise PluginError("该视图已在插件展示设置中关闭", 409)
        if not package.enabled or not package.instance:
            raise PluginError("请先启用插件", 409)
        if package.missing():
            raise PluginError("请先填写插件必填配置", 409)
        if package.failures >= FAILURE_LIMIT:
            raise PluginError("插件已熔断降级，请检查诊断后重载", 503)

        merged_params = dict(spec.get("default_params") or {})
        if params is not None:
            if not isinstance(params, dict):
                raise PluginError("视图参数必须为对象", 400)
            merged_params.update(params)
        if not Draft202012Validator(spec["params_schema"]).is_valid(merged_params):
            raise PluginError("视图参数不符合 Schema 校验", 400)
        merged_params = secrets.redact_data(merged_params, package.secrets.values())

        ctx = ViewRenderContext(
            theme="dark" if theme == "dark" else "light",
            viewport="mobile" if viewport == "mobile" else "desktop",
            surface=surface
            if surface in ("chat_card", "briefing_card", "briefing_drawer", "plugin_preview")
            else "chat_card",
            locale=locale or "zh-CN",
        )
        instance = package.instance
        if not callable(getattr(instance, "render_view", None)):
            raise PluginError("插件未实现视图渲染接口", 501)

        task = asyncio.create_task(instance.render_view(view_id, merged_params, ctx))
        with self.track_call(package, task):
            try:
                async with asyncio.timeout(package.timeout):
                    raw = await task
            except TimeoutError:
                self.note_result(package, False)
                raise PluginError("插件视图渲染超时", 504) from None
            except PluginError:
                raise
            except Exception:
                self.note_result(package, False)
                raise PluginError("插件视图渲染失败", 502) from None

        if raw is None:
            raise PluginError("插件未返回视图内容", 502)
        try:
            payload = plugin_views.sanitize_view_payload(
                raw,
                plugin_id=package.id,
                plugin_name=package.manifest.get("name", package.id),
                view_spec=spec,
                params=merged_params,
                extra_secrets=tuple(package.secrets.values()),
                live_render=vpref["live_render"],
            )
        except plugin_views.ViewValidationError as exc:
            raise PluginError(str(exc), 422) from None

        self.note_result(package, True)
        return payload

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
        if not self.loop:
            raise PluginError("插件宿主尚未启动", 503)
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is self.loop:
            raise PluginError("同步渲染不可在事件循环线程调用", 500)
        future = asyncio.run_coroutine_threadsafe(
            self.render_view(
                plugin_id,
                view_id,
                params,
                theme=theme,
                viewport=viewport,
                surface=surface,
                locale=locale,
            ),
            self.loop,
        )
        return future.result(timeout=max(5.0, float(self.get(plugin_id).timeout) + 2.0))

    def resolve_tool_ui_view_sync(
        self, package: Package, raw_ui_view: Any
    ) -> dict[str, Any] | None:
        """Resolve a tool's `_ui_view` attachment into a safe, persisted ui_card."""
        if not isinstance(raw_ui_view, dict):
            return None
        view_id = raw_ui_view.get("view_id")
        spec = None
        if isinstance(view_id, str) and view_id:
            try:
                spec = self._get_view_spec(package, view_id)
            except PluginError:
                spec = None
        if spec is not None:
            vpref = self.view_preferences(package, view_id)
            if not vpref["enabled"]:
                return None
            raw_params = raw_ui_view.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}
            merged_params = {**(spec.get("default_params") or {}), **params}
            if not vpref["live_render"]:
                return plugin_views.make_deferred_view_card(
                    plugin_id=package.id,
                    plugin_name=package.manifest.get("name", package.id),
                    view_spec=spec,
                    params=merged_params,
                    fallback_markdown=str(raw_ui_view.get("fallback_markdown") or ""),
                    ask_prompt=str(raw_ui_view.get("ask_prompt") or ""),
                )
            if "spec" in raw_ui_view or "html" in raw_ui_view:
                try:
                    return plugin_views.sanitize_view_payload(
                        raw_ui_view,
                        plugin_id=package.id,
                        plugin_name=package.manifest.get("name", package.id),
                        view_spec=spec,
                        params=merged_params,
                        extra_secrets=tuple(package.secrets.values()),
                        live_render=True,
                    )
                except plugin_views.ViewValidationError:
                    logger.warning("插件 %s 视图 %s 校验未通过，已忽略", package.id, view_id)
                    return None
            try:
                return self.render_view_sync(
                    package.id,
                    view_id,
                    merged_params,
                    surface="chat_card",
                )
            except Exception:
                logger.warning("插件 %s 视图 %s 渲染失败，已忽略", package.id, view_id)
                return None

        if "views" not in package.manifest.get("capabilities", []):
            return None
        if "spec" not in raw_ui_view and "html" not in raw_ui_view:
            return None
        try:
            return plugin_views.sanitize_view_payload(
                raw_ui_view,
                plugin_id=package.id,
                plugin_name=package.manifest.get("name", package.id),
                extra_secrets=tuple(package.secrets.values()),
                live_render=True,
            )
        except plugin_views.ViewValidationError:
            logger.warning("插件 %s 内联 _ui_view 校验未通过，已忽略", package.id)
            return None

    def package_skills_view(self, package: Package) -> list[dict]:
        from backend.knowledge import skills as knowledge_skills

        declared = package.manifest.get("bundled_skills", [])
        if not declared or "skills" not in package.manifest.get("capabilities", []):
            return []
        disabled = knowledge_skills.disabled_plugin_skills()
        user_slugs = knowledge_skills._user_skill_slugs()
        items = []
        for raw_entry in declared:
            entry = normalize_bundled_skill(raw_entry)
            if not entry:
                continue
            canonical = f"{package.id}:{entry['slug']}"
            active_record = self.plugin_skills.get(canonical)
            if active_record:
                title = active_record.title
                trigger = active_record.trigger
                executor = active_record.executor
                active = True
            else:
                raw_bytes = package.files.get(entry["path"])
                parsed = (
                    self._parse_bundled_skill(raw_bytes, entry["slug"])
                    if raw_bytes is not None
                    else None
                )
                title = parsed["title"] if parsed else entry["slug"]
                trigger = parsed["trigger"] if parsed else ""
                executor = parsed["executor"] if parsed else "main"
                active = False
            items.append(
                {
                    "slug": canonical,
                    "local_slug": entry["slug"],
                    "title": title,
                    "trigger": trigger,
                    "executor": executor,
                    "priority": entry["priority"],
                    "enabled": canonical not in disabled,
                    "active": active,
                    "overridden_by_user": entry["slug"] in user_slugs,
                }
            )
        return items

    def briefing_providers(self, period_type: str) -> list[tuple[Package, dict]]:
        providers = []
        for package in self.packages.values():
            if (
                not package.enabled
                or not package.instance
                or package.broken
                or package.failures >= FAILURE_LIMIT
                or package.missing()
            ):
                continue
            period_cfg = briefing_period_config(package.manifest, period_type)
            if not period_cfg:
                continue
            prefs = self.host_preferences(package)["briefing"]
            if period_type == "daily" and not prefs.get("daily_enabled", True):
                continue
            if period_type == "weekly" and not prefs.get("weekly_enabled", True):
                continue
            providers.append((package, {**period_cfg, "display": prefs}))
        providers.sort(key=lambda pair: (pair[1]["priority"], pair[0].id))
        return providers

    @staticmethod
    def _sanitize_briefing_section(
        package: Package, period_cfg: dict, raw: BriefingSection | dict
    ) -> dict | None:
        if isinstance(raw, BriefingSection):
            data = asdict(raw)
        elif isinstance(raw, dict):
            data = dict(raw)
        else:
            return None
        section_id = data.get("section_id")
        title = data.get("title") or period_cfg.get("title") or package.manifest.get("name", package.id)
        if not isinstance(section_id, str) or not section_id.strip():
            section_id = "default"
        if not isinstance(title, str) or not title.strip():
            return None
        status = data.get("status", "ok")
        if status not in ("ok", "empty", "stale", "error"):
            status = "ok"
        subtitle = str(data.get("subtitle") or "")[:160]
        summary = str(data.get("summary") or "")[:320]
        badge = data.get("badge")
        clean_badge = None
        if isinstance(badge, dict) and isinstance(badge.get("label"), str) and badge["label"].strip():
            tone = badge.get("tone", "neutral")
            if tone not in ("ok", "warn", "danger", "neutral", "info"):
                tone = "neutral"
            clean_badge = {"label": badge["label"].strip()[:40], "tone": tone}
        metrics = []
        for m in (data.get("metrics") or [])[:4]:
            if isinstance(m, dict) and isinstance(m.get("label"), str) and m.get("value") is not None:
                tone = m.get("tone", "neutral")
                if tone not in ("ok", "warn", "danger", "neutral", "info"):
                    tone = "neutral"
                item = {
                    "label": m["label"].strip()[:32],
                    "value": str(m["value"])[:40],
                    "tone": tone,
                }
                if m.get("delta") is not None and str(m["delta"]).strip():
                    item["delta"] = str(m["delta"]).strip()[:32]
                metrics.append(item)
        highlights = [
            str(h).strip()[:160]
            for h in (data.get("highlights") or [])[:3]
            if isinstance(h, str) and h.strip()
        ]
        alerts = []
        for a in (data.get("alerts") or [])[:3]:
            if isinstance(a, dict) and isinstance(a.get("text"), str) and a["text"].strip():
                tone = a.get("tone", "warn")
                if tone not in ("ok", "warn", "danger", "neutral", "info"):
                    tone = "warn"
                alerts.append({"tone": tone, "text": a["text"].strip()[:180]})
        sparkline = None
        raw_spark = data.get("sparkline")
        if isinstance(raw_spark, dict) and isinstance(raw_spark.get("values"), list):
            vals = [
                float(v)
                for v in raw_spark["values"][:31]
                if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            ]
            if vals:
                sparkline = {
                    "label": str(raw_spark.get("label") or "")[:40],
                    "values": vals,
                    "unit": str(raw_spark.get("unit") or "")[:16],
                }
        detail_view = None
        raw_view = data.get("detail_view")
        if isinstance(raw_view, dict) and isinstance(raw_view.get("view_id"), str) and raw_view["view_id"].strip():
            detail_view = {
                "view_id": raw_view["view_id"].strip()[:64],
                "params": raw_view.get("params") if isinstance(raw_view.get("params"), dict) else {},
                "label": str(raw_view.get("label") or "查看详细看板")[:40],
            }
        cleaned = {
            "plugin_id": package.id,
            "plugin_name": package.manifest.get("name", package.id),
            "icon": period_cfg.get("icon", ""),
            "section_id": section_id.strip()[:64],
            "title": title.strip()[:80],
            "subtitle": subtitle,
            "status": status,
            "badge": clean_badge,
            "summary": summary,
            "metrics": metrics,
            "highlights": highlights,
            "alerts": alerts,
            "sparkline": sparkline,
            "detail_view": detail_view,
            "ask_prompt": str(data.get("ask_prompt") or "")[:300],
            "data_as_of": str(data.get("data_as_of") or "")[:64],
            "priority": period_cfg.get("priority", 50),
            "display": {
                "density": period_cfg.get("display", {}).get("density", "detailed"),
                "show_metrics": period_cfg.get("display", {}).get("show_metrics", True),
                "show_highlights": period_cfg.get("display", {}).get("show_highlights", True),
                "show_alerts": period_cfg.get("display", {}).get("show_alerts", True),
                "show_sparkline": period_cfg.get("display", {}).get("show_sparkline", True),
            },
        }
        return secrets.redact_data(cleaned, package.secrets.values())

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
        from datetime import date as Date
        from datetime import timedelta

        providers = self.briefing_providers(period_type)
        if plugin_id:
            providers = [(pkg, cfg) for pkg, cfg in providers if pkg.id == plugin_id]
        if plugin_ids is not None:
            providers = [(pkg, cfg) for pkg, cfg in providers if pkg.id in plugin_ids]
        if history_only:
            providers = [(pkg, cfg) for pkg, cfg in providers if cfg.get("supports_history", True)]
        if not providers:
            return []

        async def run_one(package: Package, period_cfg: dict) -> dict | None:
            instance = package.instance
            if not instance:
                return None
            req_start, req_end = start_date, end_date
            if period_type == "daily" and base_date:
                offset = period_cfg.get("target_offset_days", -1)
                target = (Date.fromisoformat(base_date) + timedelta(days=offset)).isoformat()
                req_start, req_end = target, target
            request = BriefingRequest(
                period_type=period_type,
                period_key=period_key,
                start_date=req_start,
                end_date=req_end,
                timezone=timezone_name,
                force_refresh=force_refresh,
            )
            task = asyncio.create_task(instance.build_briefing_section(request))
            with self.track_call(package, task):
                try:
                    async with asyncio.timeout(BRIEFING_TIMEOUT):
                        raw = await task
                except TimeoutError:
                    logger.warning(
                        "插件 %s 简报构建超时（>%.1fs）", package.id, BRIEFING_TIMEOUT
                    )
                    return None
                except Exception:
                    logger.warning("插件 %s 简报构建异常", package.id, exc_info=True)
                    return None
            if raw is None:
                return None
            sanitized = self._sanitize_briefing_section(package, period_cfg, raw)
            if sanitized is None:
                return None
            return sanitized

        results = await asyncio.gather(
            *(run_one(pkg, cfg) for pkg, cfg in providers),
            return_exceptions=True,
        )
        sections = []
        for item in results:
            if isinstance(item, dict):
                sections.append(item)
        sections.sort(key=lambda s: (s.get("priority", 50), s["plugin_id"], s["section_id"]))
        return sections

    def collect_briefing_sections_sync(self, **kwargs) -> list[dict]:
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is self.loop:
            raise PluginError("简报同步收集必须在工作线程调用", 500)
        future = asyncio.run_coroutine_threadsafe(
            self.collect_briefing_sections(**kwargs), self.loop
        )
        return future.result(timeout=BRIEFING_TIMEOUT + 5.0)


_host: PluginManager | None = None


def host():
    return _host


def set_host(manager):
    global _host
    _host = manager


def schemas():
    return _host.schemas() if _host else []
