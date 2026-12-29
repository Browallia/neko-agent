"""Plugin snapshots, installation transactions, and on-disk configuration."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from types import MappingProxyType

from jsonschema import Draft202012Validator, FormatChecker

from backend.core import storage
from backend.plugins import docs, installer, secrets, theme_uploads, theme_validator
from backend.plugins.manifest import (
    EMPTY_SCHEMA,
    PLUGIN_ID,
    load_manifest,
    markdown_path,
    permission_diff,
    permission_surface,
    version_key,
    workbench_asset_limit,
    workbench_asset_path,
    workspace_nav_spec,
)
from backend.plugins.models import (
    PLUGIN_HOST_PREFS_PREFIX,
    Package,
    PluginError,
    is_package_ready,
)

logger = logging.getLogger(__name__)


def available(*, builtins, directory):
    available = []
    for source in sorted(builtins.glob("*/plugin.json")):
        plugin_id = source.parent.name
        dest = directory / plugin_id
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


def copy_builtin(source, dest, *, refresh=False, directory, read_package):
    with tempfile.TemporaryDirectory(dir=directory) as staging:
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
        if not read_package(copy).official:
            raise PluginError("内置插件校验失败")
        backup = directory / f".backup-{dest.name}"
        dest.rename(backup)
        try:
            copy.rename(dest)
        except OSError:
            backup.rename(dest)
            raise
        shutil.rmtree(backup)


async def install_builtin(
    plugin_id, *, lock, directory, builtins, copy_builtin, discover, changed, public
):
    async with lock:
        if not PLUGIN_ID.fullmatch(plugin_id):
            raise PluginError("内置插件不存在", 404)
        dest = directory / plugin_id
        if dest.exists() or dest.is_symlink():
            raise PluginError("插件已安装或目录被占用", 409)
        source = builtins / plugin_id
        if not (source / "plugin.json").is_file():
            raise PluginError("内置插件不存在", 404)
        load_manifest(source)
        await asyncio.to_thread(copy_builtin, source, dest)
        try:
            with storage.database() as db:
                db.execute(
                    "UPDATE plugins SET enabled=0, approved_digest='' WHERE id=?",
                    (plugin_id,),
                )
            package = await discover(plugin_id)
            if package is None:
                raise PluginError("无法安装内置插件")
        except Exception:
            await asyncio.to_thread(shutil.rmtree, dest)
            raise
        changed(plugin_id)
        return public(package)


async def registry(location, *, packages):
    _, _, entries = await asyncio.to_thread(installer.read_registry, location)
    items = []
    for plugin_id, entry in entries.items():
        installed = packages.get(plugin_id)
        author = entry.get("author")
        item = {
            "id": plugin_id,
            "version": entry["latest_version"],
            "latest_version": entry["latest_version"],
            "name": entry["name"] if isinstance(entry.get("name"), str) else plugin_id,
            "description": entry["description"]
            if isinstance(entry.get("description"), str)
            else "",
            "min_pa_version": entry["min_pa_version"]
            if isinstance(entry.get("min_pa_version"), str)
            else None,
            "sha256": entry["sha256"].lower(),
            "installed": installed is not None,
            **({"runtime_type": "static_theme"} if entry.get("runtime_type") == "static_theme" else {}),
        }
        # Catalog declarations are preview metadata only. read_package still uses plugin.json.
        if isinstance(author, (str, dict)):
            item["author"] = author
        for key in ("permissions", "capabilities"):
            values = entry.get(key)
            if isinstance(values, list) and all(isinstance(value, str) for value in values):
                item[key] = values
        if installed is not None:
            version = installed.manifest["version"]
            item["installed_version"] = version
            item["newer_version_available"] = (
                version_key(entry["latest_version"]) > version_key(version)
            )
        items.append(item)
    return items


def _approve_surface(db, package):
    db.execute("INSERT OR REPLACE INTO plugin_grants VALUES (?,?)",
               (package.id, json.dumps(permission_surface(package.manifest))))


def _check_surface(db, package):
    row = db.execute("SELECT surface FROM plugin_grants WHERE id=?", (package.id,)).fetchone()
    if not row and (package.approved or package.official):
        _approve_surface(db, package)
        return
    package.added_grants = permission_diff(json.loads(row[0]) if row else [], package.manifest)
    package.escalation = bool(row and package.added_grants)


async def external(
    kind,
    location,
    plugin_id=None,
    *,
    update=False,
    expected_sha256=None,
    get,
    directory,
    lock,
    packages,
    read_package,
    public,
    unload,
    load,
    clear_webhook_buckets,
    invalidate_current_digest_cache,
    changed,
):
    previous = get(plugin_id) if update else None
    if previous and not previous.origin:
        raise PluginError("此插件没有外部更新来源", 409)
    if previous:
        kind, location = previous.origin["kind"], previous.origin["location"]
    with tempfile.TemporaryDirectory(dir=directory) as work:
        worker = asyncio.create_task(
            asyncio.to_thread(
                installer.stage,
                Path(work),
                kind,
                location,
                plugin_id,
                expected_sha256=expected_sha256,
            )
        )
        try:
            source = await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise
        async with lock:
            if previous and packages.get(plugin_id) is not previous:
                raise PluginError("插件在下载期间已变更，请重试", 409)
            package = await asyncio.to_thread(read_package, source)
            destination = directory / package.id
            if not previous and (destination.exists() or destination.is_symlink()):
                raise PluginError("插件已安装或目录被占用", 409)
            if previous and previous.fingerprint == package.fingerprint:
                return public(previous)

            backup = directory / f".backup-{package.id}"
            was_enabled = previous.enabled if previous else False
            if previous:
                await unload(previous)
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
                    _check_surface(db, package)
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
                        await load(previous)
                raise
            package.source = destination
            packages[package.id] = package
            if previous:
                clear_webhook_buckets(package.id)
                shutil.rmtree(backup, ignore_errors=True)
                invalidate_current_digest_cache(package.id, reset_cooldown=True)
            changed(package.id)
            return public(package)


def read_package(source, *, builtins, config_path, vault, validate_values):
    manifest = load_manifest(source)
    plugin_id = manifest["id"]
    files = installer.package_files(source)
    if (
        sum(len(content) for name, content in files.items() if docs.asset_type(name))
        > docs.MAX_ASSETS_BYTES
    ):
        raise ValueError("插件文档图片总大小超限")
    # Validate and fingerprint the same immutable package snapshot.
    if "plugin.json" not in files or json.loads(files["plugin.json"]) != manifest:
        raise ValueError("插件清单读取期间发生变更")
    for path, (_, limit) in workbench_assets(manifest).items():
        if path not in files or len(files[path]) > limit:
            raise ValueError(f"工作台资源文件缺失或过大：{path}")
    palettes = types = None
    manifest_bytes = json.dumps(manifest, sort_keys=True).encode()
    if manifest["runtime"]["type"] == "static_theme":
        palettes = theme_validator.normalize_theme(manifest["theme"])
        types = theme_validator.validate_files(palettes, files, plugin_id)
        digest = hashlib.sha256(b"NEKO-PLUGIN-STATIC-V1\0" + manifest_bytes)
        extra_files = sorted(files.keys() - {"plugin.json"})
    else:
        module = manifest["runtime"]["entry"].split(":")[0]
        entry_name = f"{module}.py"
        if entry_name not in files or f"{module}/__init__.py" in files:
            raise ValueError("缺少有效的插件入口")
        digest = hashlib.sha256(manifest_bytes + b"\0" + files[entry_name])
        extra_files = sorted(files.keys() - {entry_name, "plugin.json"})
        if extra_files:
            digest = hashlib.sha256(b"NEKO-PLUGIN-V2\0" + digest.digest())
    for name in extra_files:
        content = files[name]
        digest.update(b"\0" + name.encode() + b"\0" + hashlib.sha256(content).digest())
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
    builtin = builtins / plugin_id
    if not origin and builtin.is_dir():
        try:
            official = installer.package_files(builtin) == files
        except (OSError, ValueError):
            pass
    config_path = config_path(plugin_id)
    if config_path.is_symlink():
        raise ValueError("配置文件禁止符号链接")
    if palettes is not None:
        saved = theme_uploads.read_config(config_path.parents[2], plugin_id)
    else:
        saved = json.loads(config_path.read_text()) if config_path.exists() else {}
    if not isinstance(saved, dict):
        raise ValueError("无效的插件配置")
    fields = manifest.get("config_schema", EMPTY_SCHEMA).get("properties", {})
    cfg = {key: spec["default"] for key, spec in fields.items() if "default" in spec}
    cfg.update(
        {
            key: value
            for key, value in saved.items()
            if key in fields and not fields[key].get("x-secret")
        }
    )
    values = {
        key: value
        for key, value in vault.read(plugin_id).items()
        if fields.get(key, {}).get("x-secret")
    }
    effects = {}
    uploads = theme_uploads.load(config_path.parents[2], plugin_id) if palettes is not None else {}
    if palettes is None:
        validate_values(manifest.get("config_schema", EMPTY_SCHEMA), cfg | values)
    elif isinstance(saved.get("palettes"), dict):
        # An update may remove a palette or an asset referenced by saved overrides.
        for key, override in saved["palettes"].items():
            try:
                override = prune_theme_override(override, types, uploads)
                compiled = theme_validator.compile_effects(palettes, {key: override})
                theme_validator.compile_theme(palettes, {key: override}, compiled, uploads)
            except ValueError:
                continue
            effects.update(compiled)
            cfg.setdefault("palettes", {})[key] = override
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
        theme_palettes=palettes,
        theme_effects=effects,
        theme_uploads=uploads,
        theme_asset_types=types,
    )


async def discover(plugin_id, *, read_package, directory, packages, load):
    try:
        package = await asyncio.to_thread(read_package, directory / plugin_id)
        with storage.database() as db:
            db.execute("INSERT OR IGNORE INTO plugins (id) VALUES (?)", (plugin_id,))
            row = db.execute(
                "SELECT enabled,approved_digest,builtin_digest FROM plugins WHERE id=?",
                (plugin_id,),
            ).fetchone()
            package.approved = package.fingerprint in (
                row["approved_digest"],
                row["builtin_digest"],
            )
            _check_surface(db, package)
            if package.official and not package.escalation and not row["approved_digest"]:
                db.execute(
                    "UPDATE plugins SET builtin_digest=? WHERE id=?",
                    (package.fingerprint, plugin_id),
                )
            package.enabled = bool(row["enabled"]) and not package.escalation and (
                package.official or package.approved
            )
            if row["enabled"] and not package.enabled:
                db.execute("UPDATE plugins SET enabled=0 WHERE id=?", (plugin_id,))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, PluginError):
        logger.warning("插件 %s 无法读取或校验", plugin_id)
        return None
    packages[plugin_id] = package
    if package.enabled:
        await load(package)
    return package


def config_path(plugin_id, *, root):
    parent = root / "plugin_data"
    directory = parent / plugin_id
    if directory.is_symlink() or parent.is_symlink():
        raise PluginError("插件配置目录禁止使用符号链接")
    return directory / "config.json"


def get(plugin_id, *, packages):
    package = packages.get(plugin_id)
    if package is None:
        raise PluginError("插件不存在", 404)
    return package


async def read_doc(plugin_id, topic=None, path=None, *, get):
    package = get(plugin_id)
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


async def read_doc_asset(plugin_id, path, *, get):
    package = get(plugin_id)
    media_type = docs.asset_type(path)
    if not media_type or path not in package.files:
        raise PluginError("文档图片不存在", 404)
    data = package.files[path]
    if len(data) > docs.MAX_ASSET_BYTES:
        raise PluginError("文档图片大小超限", 413)
    if not docs.matches_magic(data, media_type):
        raise PluginError("文档图片格式无效", 415)
    return data, media_type


def workbench_assets(manifest):
    declared = {}
    for raw_slot in manifest.get("ui_slots", []):
        if raw_slot["slot"] != "workspace.nav":
            continue
        slot = workspace_nav_spec(manifest, raw_slot)
        limit = workbench_asset_limit(slot["isolation"])
        for key, suffix, mime in (
            ("entry", ".js", "text/javascript; charset=utf-8"),
            ("style", ".css", "text/css; charset=utf-8"),
        ):
            path = slot.get(key)
            if workbench_asset_path(path, suffix):
                # A file shared by both tiers must satisfy the stricter limit.
                declared[path] = (mime, min(limit, declared.get(path, (None, limit))[1]))
    return declared


async def read_workbench_asset(plugin_id, path, *, fingerprint=None, get):
    package = get(plugin_id)
    if not is_package_ready(package) or not (package.official or package.approved):
        raise PluginError("插件工作台未启用", 404)
    if fingerprint is not None and fingerprint != package.fingerprint:
        raise PluginError("工作台资源版本已变更，请重新打开", 409)
    asset = workbench_assets(package.manifest).get(path)
    if asset is None or path not in package.files:
        raise PluginError("工作台资源不存在", 404)
    media_type, limit = asset
    data = package.files[path]
    if len(data) > limit:
        raise PluginError("工作台资源大小超限", 413)
    return data, media_type


def validate_values(schema, values):
    # Required fields may be filled over several saves. Their absence is reported separately.
    validator = Draft202012Validator(
        {**schema, "required": [], "additionalProperties": False},
        format_checker=FormatChecker(),
    )
    if not validator.is_valid(values):
        raise PluginError("插件配置不符合 Schema")


def save_config(package, cfg, encoded, values, *, vault, config_path):
    if cfg == package.config:
        if values != package.secrets:
            vault.write_fields(package.id, values)
        return
    path = config_path(package.id)
    if package.is_static_theme:
        theme_uploads.write_config(path.parents[2], package.id, encoded)
        return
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
                vault.write_fields(package.id, values)
            try:
                temporary.replace(path)
            except OSError:
                if values != package.secrets:
                    vault.write_fields(package.id, package.secrets)
                raise
        finally:
            temporary.unlink(missing_ok=True)


def prepare_directory(directory, builtins, copy_builtin):
    directory.mkdir(exist_ok=True)
    if directory.is_symlink():
        raise PluginError("插件目录禁止使用符号链接")
    for backup in directory.glob(".backup-*"):
        plugin_id = backup.name.removeprefix(".backup-")
        if (
            PLUGIN_ID.fullmatch(plugin_id)
            and backup.is_dir()
            and not backup.is_symlink()
        ):
            destination = directory / plugin_id
            if destination.exists() or destination.is_symlink():
                shutil.rmtree(backup)
            else:
                backup.rename(destination)
    for source in sorted(builtins.glob("*/plugin.json")):
        plugin_id = source.parent.name
        if not PLUGIN_ID.fullmatch(plugin_id):
            continue
        with storage.database() as db:
            known = db.execute(
                "SELECT approved_digest FROM plugins WHERE id=?", (plugin_id,)
            ).fetchone()
        dest = directory / plugin_id
        metadata = dest / installer.METADATA
        try:
            if not known and not dest.exists() and not dest.is_symlink():
                copy_builtin(source.parent, dest)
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
                copy_builtin(source.parent, dest, refresh=True)
        except (OSError, installer.SourceError, ValueError, PluginError) as exc:
            logger.warning("内置插件 %s 无法安装：%s", plugin_id, exc)


def prune_theme_override(override, types, uploads):
    def keep(ref, limit):
        item = uploads.get(theme_uploads.user_id(ref))
        return (item is not None and item["size_bytes"] <= limit
                or types.get(ref, "").startswith("image/"))
    return theme_uploads.prune(override, keep)


def prepare_theme_config(package, patch, clear):
    if clear or patch.keys() - {"palettes"}:
        raise PluginError("配置包含未知字段")
    cfg = package.config | patch
    try:
        overrides = cfg.get("palettes", {})
        effects = theme_validator.compile_effects(package.theme_palettes, overrides)
        theme_validator.compile_theme(package.theme_palettes, overrides, effects, package.theme_uploads)
    except ValueError as exc:
        raise PluginError(str(exc)) from None
    return cfg, json.dumps(cfg, ensure_ascii=False, allow_nan=False), {}, effects


def prepare_config(package, patch, clear, validate_values):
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
    validate_values(package.schema, cfg | values)
    encoded = json.dumps(cfg, ensure_ascii=False, allow_nan=False)
    if secrets.redact_data(cfg) != cfg or any(
        secrets.contains(cfg, v) for v in (*package.secrets.values(), *values.values())
    ):
        raise PluginError("普通配置不能包含凭证")
    if package.instance:
        try:
            package.instance.validate_config(MappingProxyType(cfg))
        except ValueError:
            raise PluginError("插件配置值无效") from None
    return cfg, encoded, values


def persist_enabled(package, enabled, fingerprint, *, confirm):
    plugin_id = package.id
    if enabled and (
        (package.escalation and fingerprint != package.fingerprint)
        or (fingerprint is not None and fingerprint != package.fingerprint)
        or (confirm and not (package.official or package.approved) and not fingerprint)
    ):
        raise PluginError("请确认当前插件指纹后启用", 409)
    with storage.database() as db:
        if enabled:
            _approve_surface(db, package)
            db.execute(
                "UPDATE plugins SET enabled=1, approved_digest=? WHERE id=?",
                ("" if package.official else package.fingerprint, plugin_id),
            )
        else:
            db.execute("UPDATE plugins SET enabled=0 WHERE id=?", (plugin_id,))
    if enabled:
        package.approved = True
        package.escalation = False
        package.added_grants = []
    package.enabled = enabled


def remove_package_files(package, *, vault, cleanup_profiles):
    plugin_id = package.id
    vault.write(plugin_id, {})
    cleanup_profiles()
    secrets.forget_plugin(plugin_id)
    shutil.rmtree(package.source)


def record_uninstall(plugin_id):
    # Keep the disabled row so a bundled package stays uninstalled on restart.
    with storage.database() as db:
        db.execute(
            "UPDATE plugins SET enabled=0, approved_digest='' WHERE id=?",
            (plugin_id,),
        )
        db.execute("DELETE FROM plugin_grants WHERE id=?", (plugin_id,))
        db.execute("DELETE FROM plugin_delivery_log WHERE plugin_id=?", (plugin_id,))
        storage.delete_plugin_briefing_sections(db, plugin_id)
        db.execute(
            "DELETE FROM settings WHERE key=?",
            (PLUGIN_HOST_PREFS_PREFIX + plugin_id,),
        )
