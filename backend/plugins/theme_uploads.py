"""Private, content-addressed bitmap storage. Mutations run under the host lock."""

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import time
import unicodedata
import uuid
import zlib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from backend.core import fs_security
from backend.core.media import MediaError, bitmap_info

from .manifest import PLUGIN_ID
from .models import PluginError
from .secrets import redact

SLOT_BYTES = 1024**2
WALLPAPER_BYTES = 4 * SLOT_BYTES
BODY_BYTES = WALLPAPER_BYTES + 64 * 1024
CONFIG_BYTES = SLOT_BYTES
MAX_COUNT = 32
MAX_BYTES = 32 * SLOT_BYTES
GLOBAL_BYTES = 128 * SLOT_BYTES
ASSET_ID = re.compile(r"usr_[a-f0-9]{24}\.(?:png|jpg|webp)")
TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def user_id(ref):
    if isinstance(ref, str) and ref.startswith("user/") and ASSET_ID.fullmatch(ref[5:]):
        return ref[5:]
    return None


def validate(data, purpose, filename):
    if purpose not in ("slot", "wallpaper"):
        raise PluginError("请选择图片用途")
    limit = SLOT_BYTES if purpose == "slot" else WALLPAPER_BYTES
    if len(data) > limit:
        raise PluginError(f"单张图片不能超过 {limit // SLOT_BYTES} MB", 413)
    try:
        mime, width, height = bitmap_info(data)
    except MediaError as exc:
        if "像素" in str(exc):
            raise PluginError("图片长边不能超过 4096 像素", 422) from None
        raise PluginError("请选择有效的静态 PNG、JPEG 或 WebP 图片") from None
    if max(width, height) > 4096:
        raise PluginError("图片长边不能超过 4096 像素", 422)
    if mime not in TYPES.values() or not _static_container(data, mime, width, height):
        raise PluginError("请选择有效的静态 PNG、JPEG 或 WebP 图片")
    digest = hashlib.sha256(data).hexdigest()
    ext = next(key for key, value in TYPES.items() if value == mime)
    asset_id = f"usr_{digest[:24]}.{ext}"
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = redact("".join(char for char in name if not unicodedata.category(char).startswith("C"))).strip()
    if re.search(r"secret|password|api[-_ ]?key|bearer|token|密码|密钥", name, re.IGNORECASE):
        name = "本地图片"
    return dict(id=asset_id, ref=f"user/{asset_id}", name=name[:80] or "本地图片",
                mime=mime, size_bytes=len(data), width=width, height=height, purpose=purpose,
                created_at=datetime.now(UTC).isoformat(), sha256=digest)


def _static_container(data, mime, width, height):
    # Walk container boundaries without inflating or decoding untrusted pixels.
    if mime == "image/png":
        depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
        if data[24] not in depths.get(data[25], ()) or data[26:28] != b"\0\0" or data[28] not in (0, 1):
            return False
        raw = memoryview(data)
        pos, payload = 8, False
        while pos + 12 <= len(data):
            size = int.from_bytes(data[pos:pos + 4], "big")
            kind = data[pos + 4:pos + 8]
            end = pos + 8 + size
            if end + 4 > len(data) or kind in (b"acTL", b"fcTL", b"fdAT"):
                return False
            if zlib.crc32(raw[pos + 4:end]) != int.from_bytes(data[end:end + 4], "big"):
                return False
            if kind == b"IHDR" and pos != 8:
                return False
            if kind == b"IDAT":
                payload |= size > 0
            if kind == b"IEND":
                return payload and size == 0 and end + 4 == len(data)
            pos = end + 4
        return False
    if mime == "image/jpeg":
        return _jpeg_container(data)
    pos, frames = 12, 0
    while pos + 8 <= len(data):
        kind = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "little")
        end = pos + 8 + size
        if end + size % 2 > len(data) or kind in (b"ANIM", b"ANMF"):
            return False
        if kind == b"VP8X" and (pos != 12 or size != 10 or data[pos + 8] & 2):
            return False
        if kind in (b"VP8 ", b"VP8L"):
            chunk = data[pos:end + size % 2]
            try:
                _, w, h = bitmap_info(b"RIFF" + (len(chunk) + 4).to_bytes(4, "little") + b"WEBP" + chunk)
            except MediaError:
                return False
            if (w, h) != (width, height):
                return False
            frames += 1
        pos = end + size % 2
    return pos == len(data) and frames == 1


def _jpeg_container(data):
    # Validate the marker stream, including multi-scan progressive JPEGs. Do
    # not mistake marker-like bytes in an EXIF segment for image data or EOI.
    pos, scanning, frames, scans = 2, False, 0, 0
    while pos < len(data):
        if scanning:
            pos = data.find(b"\xff", pos)
            if pos < 0:
                return False
        elif data[pos] != 0xff:
            return False
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos >= len(data):
            return False
        marker = data[pos]
        pos += 1
        if scanning and (marker == 0 or 0xd0 <= marker <= 0xd7):
            continue
        scanning = False
        if marker == 0xd9:
            return pos == len(data) and frames == 1 and scans > 0
        if marker < 0xc0 or marker == 0xd8 or 0xd0 <= marker <= 0xd7 or pos + 2 > len(data):
            return False
        size = int.from_bytes(data[pos:pos + 2], "big")
        if size < 2 or pos + size > len(data):
            return False
        if marker in {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}:
            frames += 1
        if marker == 0xda:
            if frames != 1 or size < 6:
                return False
            scans += 1
            scanning = True
        pos += size
    return False


@contextmanager
def directory(root, parts, *, create=False):
    if fs_security.IS_WINDOWS:
        cursor = Path(root).resolve()
        if fs_security.is_symlink_or_reparse(Path(root)):
            raise PermissionError("图片目录不可用")
        for part in parts:
            cursor = cursor / part
            if fs_security.is_symlink_or_reparse(cursor):
                raise PermissionError("图片目录不可用")
            if create:
                cursor.mkdir(mode=0o700, exist_ok=True)
            elif not cursor.exists():
                raise FileNotFoundError(str(cursor))
            elif not cursor.is_dir():
                raise NotADirectoryError(str(cursor))
            if not fs_security.is_owned_by_current_user(cursor):
                raise PermissionError("图片目录不可用")
        yield cursor
        return
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_uid != os.getuid():
                raise PermissionError("图片目录不可用")
        yield fd
    finally:
        os.close(fd)


def _parts(plugin_id):
    if not PLUGIN_ID.fullmatch(plugin_id):
        raise PluginError("找不到主题", 404)
    return "plugin_data", plugin_id, "theme_uploads"


@contextmanager
def _regular(fd, name, limit, size=None):
    if isinstance(fd, Path):
        target = fd / name
        entry = fs_security.open_regular_nofollow(target, os.O_RDONLY)
        with os.fdopen(entry, "rb") as file:
            meta = os.fstat(file.fileno())
            if (not stat.S_ISREG(meta.st_mode)
                    or not fs_security.is_owned_by_current_user(fd=file.fileno(), info=meta)
                    or not 0 < meta.st_size <= limit or (size is not None and meta.st_size != size)):
                raise OSError("图片文件不可用")
            yield file
        return
    entry = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(entry, "rb") as file:
        meta = os.fstat(file.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or not 0 < meta.st_size <= limit or (size is not None and meta.st_size != size)):
            raise OSError("图片文件不可用")
        yield file


def _atomic(fd, name, data):
    if isinstance(fd, Path):
        fs_security.atomic_write_bytes(fd / name, data, private=True)
        return
    temp = f".tmp-{uuid.uuid4().hex}"
    entry = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(entry, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        _unlink(fd, temp)


def _unlink(fd, name):
    if isinstance(fd, Path):
        fs_security.unlink_force(fd / name)
        return
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass


def read_config(root, plugin_id):
    try:
        with directory(root, _parts(plugin_id)[:-1]) as fd, _regular(fd, "config.json", CONFIG_BYTES) as file:
            return json.loads(file.read(CONFIG_BYTES + 1))
    except FileNotFoundError:
        return {}


def write_config(root, plugin_id, encoded):
    data = encoded.encode()
    if len(data) > CONFIG_BYTES:
        raise PluginError("主题设置太大，请精简后重试")
    with directory(root, _parts(plugin_id)[:-1], create=True) as fd:
        _atomic(fd, "config.json", data)


def _index(fd):
    try:
        with _regular(fd, "index.json", 128 * 1024) as file:
            items = json.loads(file.read(128 * 1024 + 1))
    except FileNotFoundError:
        return {}
    if not isinstance(items, dict) or len(items) > MAX_COUNT:
        raise ValueError("图片列表不可用")
    for key, item in items.items():
        if (not ASSET_ID.fullmatch(key) or not isinstance(item, dict) or item.get("id") != key
                or item.get("ref") != f"user/{key}" or item.get("mime") != TYPES[key.rsplit('.', 1)[1]]
                or type(item.get("size_bytes")) is not int or not 0 < item["size_bytes"] <= WALLPAPER_BYTES
                or not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
                or item["sha256"][:24] != key[4:28] or not isinstance(item.get("name"), str)
                or not 0 < len(item["name"]) <= 80 or item.get("purpose") not in ("slot", "wallpaper")
                or not isinstance(item.get("created_at"), str)
                or any(type(item.get(dim)) is not int or not 0 < item[dim] <= 4096 for dim in ("width", "height"))):
            raise ValueError("图片列表不可用")
    return items


def _available(fd, items):
    result = {}
    for key, item in items.items():
        try:
            with _regular(fd, key, WALLPAPER_BYTES, item["size_bytes"]):
                result[key] = item
        except OSError:
            continue
    return result


def load(root, plugin_id):
    try:
        with directory(root, _parts(plugin_id)) as fd, directory(root, (*_parts(plugin_id), "blobs")) as blobs:
            return _available(blobs, _index(fd))
    except (OSError, ValueError):
        return {}


def usage(items):
    return dict(count=len(items), max_count=MAX_COUNT, used_bytes=sum(x["size_bytes"] for x in items.values()),
                max_bytes=MAX_BYTES)


def public(item):
    return {key: item[key] for key in ("id", "ref", "name", "mime", "size_bytes", "width", "height", "purpose", "created_at")}


def listing(items):
    return {"items": [public(item) for item in reversed(items.values())], "usage": usage(items)}


def _global_usage(root):
    with directory(root, ("plugin_data",)) as fd:
        return sum(usage(load(root, name))["used_bytes"] for name in os.listdir(fd) if PLUGIN_ID.fullmatch(name))


def put(root, plugin_id, item, data):
    parts = _parts(plugin_id)
    key = item["id"]
    with directory(root, parts, create=True) as fd, directory(root, (*parts, "blobs"), create=True) as blobs:
        items = _available(blobs, _index(fd))
        if key in items:
            if items[key]["sha256"] != item["sha256"]:
                raise PluginError("无法保存这张图片", 409)
            try:
                read(root, plugin_id, items[key])
            except PluginError:
                del items[key]  # A fresh upload can repair damaged bytes.
            else:
                return items, items[key], True
        if (len(items) >= MAX_COUNT or usage(items)["used_bytes"] + len(data) > MAX_BYTES
                or _global_usage(root) + len(data) > GLOBAL_BYTES):
            raise PluginError("已存图片过多，请先删除不再使用的图片", 413)
        _atomic(blobs, key, data)
        items[key] = item
        try:
            _atomic(fd, "index.json", json.dumps(items, ensure_ascii=False).encode())
        except OSError:
            _unlink(blobs, key)
            raise
        return items, item, False


def read(root, plugin_id, item):
    try:
        with directory(root, (*_parts(plugin_id), "blobs")) as fd:
            with _regular(fd, item["id"], WALLPAPER_BYTES, item["size_bytes"]) as file:
                data = file.read(item["size_bytes"] + 1)
        if hashlib.sha256(data).hexdigest() == item["sha256"]:
            return data, item["mime"]
    except OSError:
        pass
    raise PluginError("找不到这张图片", 404)


def delete(root, plugin_id, key):
    parts = _parts(plugin_id)
    with directory(root, parts) as fd, directory(root, (*parts, "blobs")) as blobs:
        items = _index(fd)
        items.pop(key, None)
        _atomic(fd, "index.json", json.dumps(items, ensure_ascii=False).encode())
        _unlink(blobs, key)
        if not isinstance(blobs, Path):
            os.fsync(blobs)
        return _available(blobs, items)


def purge(root, plugin_id):
    try:
        with directory(root, _parts(plugin_id)[:-1]) as fd:
            if isinstance(fd, Path):
                target = fd / "theme_uploads"
                if not target.exists() and not target.is_symlink():
                    raise FileNotFoundError(str(target))
                if not fs_security.is_symlink_or_reparse(target) and target.is_dir():
                    shutil.rmtree(target)
                else:
                    fs_security.unlink_force(target)
            else:
                if stat.S_ISDIR(os.stat("theme_uploads", dir_fd=fd, follow_symlinks=False).st_mode):
                    shutil.rmtree("theme_uploads", dir_fd=fd)
                else:
                    os.unlink("theme_uploads", dir_fd=fd)
                os.fsync(fd)
    except FileNotFoundError:
        pass


def clean(root):
    try:
        with directory(root, ("plugin_data",)) as parent:
            names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        if not PLUGIN_ID.fullmatch(name):
            continue
        parts = _parts(name)
        for path in (parts[:-1], parts, (*parts, "blobs")):
            try:
                with directory(root, path) as fd:
                    indexed = set()
                    if path[-1] == "blobs":
                        with directory(root, parts) as index:
                            indexed = _index(index).keys()
                    for entry in os.listdir(fd):
                        if (re.fullmatch(r"\.tmp-[a-f0-9]{32}", entry)
                                or path[-1] == "blobs" and ASSET_ID.fullmatch(entry) and entry not in indexed):
                            st = (
                                (fd / entry).lstat()
                                if isinstance(fd, Path)
                                else os.stat(entry, dir_fd=fd, follow_symlinks=False)
                            )
                            if st.st_mtime < time.time() - 300:
                                _unlink(fd, entry)
            except (OSError, ValueError):
                continue


def prune(override, keep, places=None):
    """Drop only missing refs, retaining unrelated customization and other modes."""
    if not isinstance(override, dict):
        return override
    result = copy.deepcopy(override)
    assets = result.get("assets")
    if isinstance(assets, dict):
        for slot, ref in list(assets.items()):
            if isinstance(ref, str) and not keep(ref, SLOT_BYTES):
                del assets[slot]
                if places is not None:
                    places.append(slot)
    wallpaper = result.get("wallpaper")
    if isinstance(wallpaper, dict):
        for mode in ("light", "dark"):
            view = wallpaper.get(mode)
            if isinstance(view, dict) and isinstance(ref := view.get("image"), str) and not keep(ref, WALLPAPER_BYTES):
                view["image"] = None
                if places is not None:
                    places.append(f"wallpaper_{mode}")
    return result
