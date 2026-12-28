"""Separate, atomic credential storage and in-process redaction."""

import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from backend.core import fs_security
from backend.plugins.manifest import PLUGIN_ID

_lock = RLock()
_values: dict[str, tuple[str, ...]] = {}


def register(plugin_id, values):
    with _lock:
        values = tuple(values)
        if values:
            _values[plugin_id] = values
        else:
            _values.pop(plugin_id, None)


def forget_plugin(plugin_id):
    with _lock:
        prefixes = (plugin_id + ":",)
        if plugin_id == "neko-plugin-custom-providers":
            prefixes += ("custom-providers:",)  # Legacy registration namespace.
        for key in list(_values):
            if key == plugin_id or key.startswith(prefixes):
                del _values[key]


def redact(text: str, extra=(), *, preserve_lines=False) -> str:
    with _lock:
        values = {value for group in _values.values() for value in group}
    values.update(extra)
    for value in sorted(values, key=len, reverse=True):
        replacement = "[已脱敏]"
        if preserve_lines:
            replacement += "".join(re.findall(r"\r?\n", value))
        text = text.replace(value, replacement)
    return text


def redact_data(value, extra=()):
    if isinstance(value, str):
        return redact(value, extra)
    if isinstance(value, dict):
        return {
            redact(key, extra): redact_data(item, extra) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_data(item, extra) for item in value]
    return value


def contains(data, secret):
    if isinstance(data, str):
        return secret in data
    if isinstance(data, dict):
        return any(
            secret in key or contains(value, secret) for key, value in data.items()
        )
    if isinstance(data, list):
        return any(contains(value, secret) for value in data)
    return False


class SecretStore:
    def __init__(self, root: Path):
        self.lock = RLock()
        self.path = root / "plugin_secrets"

    @contextmanager
    def directory(self):
        if fs_security.IS_WINDOWS:
            if fs_security.is_symlink_or_reparse(self.path):
                raise ValueError("无效的插件凭证目录")
            self.path.mkdir(mode=0o700, exist_ok=True)
            fs_security.protect_private_path(self.path, is_dir=True)
            yield self.path
            return
        self.path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def filename(plugin_id):
        if not PLUGIN_ID.fullmatch(plugin_id):
            raise ValueError("无效的插件 ID")
        return f"{plugin_id}.json"

    @staticmethod
    def read_file(directory, name):
        if isinstance(directory, Path):
            target = directory / name
            fd = fs_security.open_regular_nofollow(target, os.O_RDONLY)
            with os.fdopen(fd, encoding="utf-8") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("无效的插件凭证文件")
                fs_security.protect_private_fd(file.fileno(), target, is_dir=False)
                data = json.load(file)
        else:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            with os.fdopen(fd, encoding="utf-8") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("无效的插件凭证文件")
                os.fchmod(file.fileno(), 0o600)
                data = json.load(file)
        if not isinstance(data, dict) or any(
            not isinstance(v, str) or not v for v in data.values()
        ):
            raise ValueError("无效的插件凭证")
        return data

    def read(self, plugin_id):
        name = self.filename(plugin_id)
        with self.directory() as directory:
            try:
                return self.read_file(directory, name)
            except FileNotFoundError:
                return {}

    def update(self, plugin_id, changes):
        with self.lock:
            values = self.read(plugin_id)
            for key, value in changes.items():
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value
            self.write(plugin_id, values)

    def write_fields(self, plugin_id, values):
        with self.lock:
            dynamic = {
                k: v
                for k, v in self.read(plugin_id).items()
                if k.startswith(ScopedVault.prefix)
            }
            self.write(plugin_id, values | dynamic)

    def write(self, plugin_id, values):
        name = self.filename(plugin_id)
        with self.directory() as directory:
            try:
                self.read_file(directory, name)
            except FileNotFoundError:
                pass
            if isinstance(directory, Path):
                target = directory / name
                if not values:
                    fs_security.unlink_force(target)
                    return
                fs_security.atomic_write_text(
                    target, json.dumps(values, ensure_ascii=False), private=True
                )
                return
            if not values:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
                return
            temp = f".{name}.{secrets.token_hex(12)}"
            try:
                fd = os.open(
                    temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
                )
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(values, file, ensure_ascii=False)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temp, dir_fd=directory)
                except FileNotFoundError:
                    pass


class ScopedVault:
    """Dynamic entries share the credential file but cannot shadow manifest fields."""

    prefix = "vault:"

    def __init__(self, store, plugin_id):
        self.store, self.plugin_id = store, plugin_id
        self.refresh_redaction()

    def refresh_redaction(self):
        values = self.store.read(self.plugin_id)
        register(
            self.plugin_id + ":vault",
            [v for k, v in values.items() if k.startswith(self.prefix)],
        )

    def list_keys(self):
        return tuple(
            k[len(self.prefix) :]
            for k in self.store.read(self.plugin_id)
            if k.startswith(self.prefix)
        )

    def has(self, name):
        return self.get(name) is not None

    def get(self, name):
        return self.store.read(self.plugin_id).get(self.prefix + name)

    @staticmethod
    def validate_key(name):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
            raise ValueError("invalid vault key")

    def register_redaction(self, scope, values):
        if (
            not isinstance(scope, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*", scope)
            or len(scope) > 100
        ):
            raise ValueError("invalid redaction scope")
        if (
            isinstance(values, (str, bytes))
            or len(values) > 64
            or any(
                not isinstance(value, str) or not value or len(value) > 16384
                for value in values
            )
        ):
            raise ValueError("invalid redaction values")
        register(f"{self.plugin_id}:redaction:{scope}", values)

    async def set(self, name, value):
        self.validate_key(name)
        if not isinstance(value, str) or not value or len(value) > 16384:
            raise ValueError("invalid credential")
        self.store.update(self.plugin_id, {self.prefix + name: value})
        self.refresh_redaction()

    async def delete(self, name):
        self.store.update(self.plugin_id, {self.prefix + name: None})
        self.refresh_redaction()
