"""Import validated local bitmaps into the private reply media store."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import stat
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from backend.core import config
from backend.knowledge.router import SECRET
from backend.runtime.step_summary import redact_sensitive

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES = 4
DEFAULT_STORE_BYTES = 1024**3
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
PUBLIC_COLUMNS = ("id", "name", "caption", "mime", "size_bytes", "width", "height")
MEDIA_ID = re.compile(r"img_[0-9a-f]{32}")
_STORED_PATH = re.compile(r"[0-9]{8}/img_[0-9a-f]{32}\.(?:png|jpg|webp|gif)")
_PRIVATE_PARTS = {"secrets", "credentials", "plugin_secrets"}
_PRIVATE_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".env", ".pem", ".key"}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
logger = logging.getLogger(__name__)


class MediaError(ValueError):
    pass


def _settings():
    settings = config.read_toml_config().get("reply_media")
    return settings if isinstance(settings, dict) else {}


def _root():
    return config.ROOT / "media"


def _agent_sources():
    return [config.ROOT / name for name in ("outputs", "reports", "uploads", "router_workspace")]


def _public_parts(parts):
    return all(
        not part.startswith(".") and part.lower() not in _PRIVATE_PARTS
        and Path(part).suffix.lower() not in _PRIVATE_SUFFIXES
        for part in parts
    )


def source_roots(workdir: Path | None = None):
    extra = _settings().get("allowed_roots", [])
    agent_sources = _agent_sources()
    roots = [config.PROJECT_ROOT, *agent_sources]
    if isinstance(extra, list):
        roots.extend(
            Path(entry).expanduser() for entry in extra
            if isinstance(entry, str) and entry.startswith(("/", "~/"))
        )
    if workdir is not None:
        roots.append(workdir)
    home = Path.home().resolve()
    approved = {Path(tempfile.gettempdir()).resolve()}
    for root in roots:
        try:
            resolved = root.resolve()
        except (OSError, RuntimeError):
            continue
        if root in agent_sources and root != resolved:
            continue
        if resolved.is_relative_to(config.ROOT):
            if any(resolved.is_relative_to(base) for base in agent_sources) and _public_parts(
                resolved.relative_to(config.ROOT).parts
            ):
                approved.add(resolved)
        else:
            parts = resolved.relative_to(home).parts if resolved.is_relative_to(home) else resolved.parts[1:]
            if _public_parts(parts) and not home.is_relative_to(resolved) and not config.ROOT.is_relative_to(resolved):
                approved.add(resolved)
    return approved


def parse_source_path(raw: str, workdir: Path) -> Path:
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\x00" in raw or re.match(r"^[a-zA-Z][\w+.-]*:", raw):
        raise MediaError("图片路径无效")
    path = Path(raw)
    if ".." in path.parts or (raw.startswith("~") and not raw.startswith("~/")):
        raise MediaError("图片路径无效")
    return workdir / path.expanduser()


def _open_directory(path: Path) -> int:
    """Walk from the filesystem root so every directory component is link-free."""
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_regular(path: Path) -> tuple[BinaryIO, os.stat_result]:
    directory = _open_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise MediaError("只能导入普通图片文件")
            return os.fdopen(fd, "rb"), info
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(directory)


def is_shared_tmp(path: Path) -> bool:
    return any(path.is_relative_to(root) for root in {
        Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve(), Path("/var/tmp").resolve(),
    })


def is_transient_source(path: Path, workdir: Path) -> bool:
    if any(path.is_relative_to(root) for root in _agent_sources()):
        return True
    temporary = Path(tempfile.gettempdir()).resolve()
    # Repositories can themselves be under /tmp. They still need edit evidence.
    in_workspace = (
        path.is_relative_to(workdir) and workdir != temporary
        or path.is_relative_to(config.PROJECT_ROOT)
    )
    return not in_workspace and is_shared_tmp(path)


def _jpeg_dimensions(data: bytes):
    pos = 2
    while pos < len(data) and data[pos] == 0xff:
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos + 3 > len(data) or data[pos] in (0, 0xd9, 0xda):
            break
        marker = data[pos]
        length = int.from_bytes(data[pos + 1:pos + 3], "big")
        if length < 2 or pos + 1 + length > len(data):
            break
        if marker in (0xc0, 0xc1, 0xc2) and length >= 8:
            height = int.from_bytes(data[pos + 4:pos + 6], "big")
            width = int.from_bytes(data[pos + 6:pos + 8], "big")
            return width, height
        pos += length + 1
    raise MediaError("JPEG 图片头无效")


def _webp_dimensions(data: bytes):
    if len(data) < 20 or int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise MediaError("WebP 图片头无效")
    kind, size = data[12:16], int.from_bytes(data[16:20], "little")
    if size + (size % 2) > len(data) - 20:
        raise MediaError("WebP 图片头无效")
    if kind == b"VP8X" and size == 10:
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if kind == b"VP8L" and size >= 5 and data[20] == 0x2f:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
    if kind == b"VP8 " and size >= 10 and not data[20] & 1 and data[23:26] == b"\x9d\x01\x2a":
        return int.from_bytes(data[26:28], "little") & 0x3fff, int.from_bytes(data[28:30], "little") & 0x3fff
    raise MediaError("WebP 图片头无效")


def bitmap_info(data: bytes) -> tuple[str, int, int]:
    if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR") and len(data) >= 33:
        mime = "image/png"
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
        width, height = _jpeg_dimensions(data)
    elif data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 13:
        mime = "image/gif"
        width, height = int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
        width, height = _webp_dimensions(data)
    else:
        raise MediaError("仅支持有效的 PNG、JPEG、WebP 或 GIF 图片")
    if not (0 < width <= 12000 and 0 < height <= 12000 and width * height <= 40_000_000):
        raise MediaError("图片像素尺寸超限")
    return mime, width, height


def _public(row):
    return {key: row[key] for key in PUBLIC_COLUMNS}


def by_message(db, ids):
    grouped = {}
    if ids:
        placeholders = ",".join("?" for _ in ids)
        for row in db.execute(
            f"SELECT message_id,{','.join(PUBLIC_COLUMNS)} FROM reply_media "
            f"WHERE message_id IN ({placeholders}) ORDER BY message_id,ord", ids,
        ):
            grouped.setdefault(row["message_id"], []).append(_public(row))
    return grouped


def context_lines(items):
    return "\n".join(
        f"[助手附图：{item['name'][:80]} ({item['width']}×{item['height']})"
        + (f"｜{item['caption'][:60]}]" if item["caption"] else "]")
        for item in items
    )


def _slot(db, message_id, subtask_id, digest):
    rows = list(db.execute(
        """SELECT * FROM reply_media
           WHERE message_id IS ? AND (? IS NOT NULL OR subtask_id=?) ORDER BY ord""",
        (message_id, message_id, subtask_id),
    ))
    # A retry of an existing attachment can succeed even when all slots are used.
    matching = next((row for row in rows if row["sha256"] == digest and _available(row)), None)
    if matching is not None:
        return matching, matching["ord"]
    if len(rows) >= MAX_IMAGES:
        raise MediaError("每条回复或子任务最多附 4 张图片")
    return None, max((row["ord"] for row in rows), default=-1) + 1


def _available(row):
    try:
        file = open_stored(row)
    except (OSError, MediaError):
        return False
    file.close()
    return True


def open_stored(row):
    path = row["rel_path"]
    extension = EXTENSIONS.get(row["mime"])
    if not _STORED_PATH.fullmatch(path) or not extension or not path.endswith("." + extension):
        raise MediaError("图片存储记录无效")
    file, info = _open_regular(_root() / path)
    if info.st_uid != os.getuid() or info.st_size != row["size_bytes"]:
        file.close()
        raise MediaError("图片存储记录无效")
    return file


def _write_image(db, rel_path, data):
    root = _root()
    with _directory(root.parent) as home:
        try:
            os.mkdir(root.name, mode=0o700, dir_fd=home)
        except FileExistsError:
            pass
        parent = os.open(root.name, _DIRECTORY_FLAGS, dir_fd=home)
        try:
            day = rel_path.parent.name
            try:
                os.mkdir(day, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            directory = os.open(day, _DIRECTORY_FLAGS, dir_fd=parent)
        finally:
            os.close(parent)
    temp_name = ".import-" + secrets.token_hex(16)
    try:
        with os.fdopen(os.open(
            temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory,
        ), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, rel_path.name, src_dir_fd=directory, dst_dir_fd=directory)
        db.media_paths.append(root / rel_path)
    finally:
        try:
            os.unlink(temp_name, dir_fd=directory)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory)


def ingest_local_image(
    db, source_path: str, *, allowed_roots, workdir: Path, message_id=None, subtask_id=None,
    caption="", fresh_since=None, require_owner=False,
):
    """Import inside the caller's SQLite writer transaction."""
    if (message_id is None) == (subtask_id is None):
        raise ValueError("图片必须关联到一条消息或一个子任务")
    path = parse_source_path(source_path, workdir)
    if (
        not any(path.is_relative_to(root) and _public_parts(path.relative_to(root).parts)
                for root in allowed_roots)
        or (path.is_relative_to(config.ROOT) and not any(path.is_relative_to(root) for root in _agent_sources()))
    ):
        raise MediaError("图片路径不在允许的目录内")
    try:
        file, info = _open_regular(path)
    except OSError as exc:
        raise MediaError("无法安全打开图片文件") from exc
    with file:
        if (require_owner or is_shared_tmp(path)) and info.st_uid != os.getuid():
            raise MediaError("图片文件必须属于当前用户")
        if fresh_since is not None and info.st_mtime < fresh_since:
            raise MediaError("图片文件早于本次任务")
        if info.st_size > MAX_IMAGE_BYTES:
            raise MediaError("图片大小超过 10 MiB")
        data = file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise MediaError("图片大小超过 10 MiB")
    mime, width, height = bitmap_info(data)
    digest = hashlib.sha256(data).hexdigest()
    existing, order = _slot(db, message_id, subtask_id, digest)
    if existing is not None:
        return _public(existing)
    stamp = datetime.now(UTC)
    media_id = "img_" + secrets.token_hex(16)
    name = re.sub(r"[^\w.() -]+", "_", path.name).strip(" .")[:120]
    if not name or SECRET.search(path.name) or redact_sensitive(path.name) != path.name:
        name = "image"
    extension = EXTENSIONS[mime]
    stem, suffix = os.path.splitext(name)
    if suffix.lower() not in ({".jpg", ".jpeg"} if mime == "image/jpeg" else {"." + extension}):
        name = f"{(stem or name)[:115]}.{extension}"
    caption = " ".join(redact_sensitive(caption).split())[:200]
    if SECRET.search(caption):
        caption = "[已隐藏]"
    matches = db.execute(
        "SELECT * FROM reply_media WHERE sha256=? GROUP BY rel_path ORDER BY created_at DESC", (digest,),
    )
    match = next((row for row in matches if _available(row)), None)
    if match is None:
        relative = Path(stamp.strftime("%Y%m%d")) / f"{media_id}.{EXTENSIONS[mime]}"
        try:
            _write_image(db, relative, data)
        except OSError as exc:
            raise MediaError("图片无法写入媒体库") from exc
    else:
        relative = Path(match["rel_path"])
    row = db.execute(
        """INSERT INTO reply_media(id,message_id,subtask_id,ord,name,caption,mime,size_bytes,
                                  width,height,sha256,rel_path,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (media_id, message_id, subtask_id, order, name, caption, mime, len(data),
         width, height, digest, str(relative), stamp.isoformat()),
    ).fetchone()
    return _public(row)


def pending_images(db, tids):
    if not tids:
        return []
    placeholders = ",".join("?" for _ in tids)
    return db.execute(
        f"""SELECT * FROM reply_media WHERE message_id IS NULL AND subtask_id IN ({placeholders})
            ORDER BY subtask_id,ord""", tuple(tids),
    ).fetchall()


def move(db, rows, mid):
    """Append each distinct bitmap to the destination while preserving its gallery limit."""
    existing = list(db.execute("SELECT sha256,ord FROM reply_media WHERE message_id=?", (mid,)))
    hashes = {row["sha256"] for row in existing}
    order = max((row["ord"] for row in existing), default=-1) + 1
    for row in rows:
        if row["sha256"] not in hashes and len(hashes) < MAX_IMAGES:
            db.execute("UPDATE reply_media SET message_id=?,ord=? WHERE id=?", (mid, order, row["id"]))
            hashes.add(row["sha256"])
            order += 1
        else:
            db.execute("DELETE FROM reply_media WHERE id=?", (row["id"],))


def continuation_images(db, tids):
    return [
        {k: row[k] for k in ("id", "name", "caption", "width", "height")}
        for row in pending_images(db, tids)[:16]
    ]


def attach_pending(db, media_id, mid, tids):
    row = next((item for item in pending_images(db, tids) if item["id"] == media_id), None)
    if row is None or not _available(row):
        raise MediaError("图片引用不可用于本次续跑")
    duplicate, order = _slot(db, mid, None, row["sha256"])
    if duplicate is not None:
        return _public(duplicate)
    # Leave the held reference available if the continuation fails or is retried.
    copy = db.execute(
        """INSERT INTO reply_media(id,message_id,subtask_id,ord,name,caption,mime,size_bytes,
                                  width,height,sha256,rel_path,created_at)
           SELECT ?,?,subtask_id,?,name,caption,mime,size_bytes,width,height,sha256,rel_path,?
           FROM reply_media WHERE id=? RETURNING *""",
        ("img_" + secrets.token_hex(16), mid, order, datetime.now(UTC).isoformat(), media_id),
    ).fetchone()
    return _public(copy)


@contextmanager
def _directory(path):
    fd = _open_directory(path)
    try:
        yield fd
    finally:
        os.close(fd)


def cleanup():
    """Remove orphans and trim distinct files to the configured soft byte limit."""
    from backend.core.storage import database

    budget = _settings().get("max_bytes", DEFAULT_STORE_BYTES)
    if type(budget) is not int or budget < 0:
        budget = DEFAULT_STORE_BYTES
    root = _root()
    if not root.exists():
        return
    try:
        with database() as db, _directory(root) as parent:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM reply_media WHERE message_id IS NULL AND subtask_id IS NULL")
            referenced = dict(db.execute("SELECT rel_path,max(created_at) FROM reply_media GROUP BY rel_path"))
            files = []
            for day in os.listdir(parent):
                if not re.fullmatch(r"[0-9]{8}", day):
                    continue
                try:
                    directory = os.open(day, _DIRECTORY_FLAGS, dir_fd=parent)
                except OSError:
                    continue
                with os.scandir(directory) as entries:
                    try:
                        for entry in entries:
                            rel_path = f"{day}/{entry.name}"
                            if _STORED_PATH.fullmatch(rel_path) and entry.is_file(follow_symlinks=False):
                                created = referenced.get(rel_path)
                                if created:
                                    files.append((created, rel_path, entry.stat(follow_symlinks=False).st_size))
                                else:
                                    os.unlink(entry.name, dir_fd=directory)
                            elif re.fullmatch(r"\.import-[0-9a-f]{32}", entry.name) and entry.is_file(follow_symlinks=False):
                                os.unlink(entry.name, dir_fd=directory)
                    finally:
                        os.close(directory)
            used = sum(size for _, _, size in files)
            for _, rel_path, size in sorted(files):
                if used <= budget:
                    break
                day, name = rel_path.split("/")
                with _directory(root / day) as directory:
                    os.unlink(name, dir_fd=directory)
                used -= size
    except OSError:
        logger.warning("回复图片清理未完成")


async def maintenance():
    while True:
        await asyncio.to_thread(cleanup)
        await asyncio.sleep(86400)
