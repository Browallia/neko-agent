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
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from backend.core import config, file_lock, fs_security
from backend.knowledge.router import SECRET
from backend.runtime.step_summary import redact_sensitive

MAX_ATTACHMENT_MIB = 30
MAX_ATTACHMENT_BYTES = MAX_ATTACHMENT_MIB * 1024 * 1024
MAX_IMAGE_BYTES = MAX_ATTACHMENT_BYTES
MAX_IMAGES = 4
DEFAULT_STORE_BYTES = 1024**3
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
PUBLIC_COLUMNS = ("id", "name", "caption", "mime", "size_bytes", "width", "height")
MEDIA_ID = re.compile(r"img_[0-9a-f]{32}")
_STORED_PATH = re.compile(r"[0-9]{8}/img_[0-9a-f]{32}\.(?:png|jpg|webp|gif)")
_PRIVATE_PARTS = {"secrets", "credentials", "plugin_secrets"}
_PRIVATE_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".env", ".pem", ".key"}
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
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


def _temp_roots():
    return {Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")}


def source_roots(*workdirs: Path) -> dict[Path, Path]:
    """Map approved spellings to canonical roots without resolving any child paths."""
    extra = _settings().get("allowed_roots", [])
    agent_sources = _agent_sources()
    roots = [config.PROJECT_ROOT, *agent_sources]
    if isinstance(extra, list):
        roots.extend(
            Path(entry).expanduser() for entry in extra
            if isinstance(entry, str) and (
                entry.startswith(("/", "~/"))
                or (fs_security.IS_WINDOWS and Path(entry).is_absolute())
            )
        )
    roots.extend(workdirs)
    home_alias = Path.home()
    home = home_alias.resolve()
    agent_home = config.ROOT.resolve()
    canonical_sources = [agent_home / base.name for base in agent_sources]

    def public_root(path):
        if path.is_relative_to(agent_home):
            return any(path.is_relative_to(base) for base in canonical_sources) and _public_parts(
                path.relative_to(agent_home).parts
            )
        base = home_alias if path.is_relative_to(home_alias) else home
        parts = path.relative_to(base).parts if path.is_relative_to(base) else path.parts[1:]
        return _public_parts(parts) and not base.is_relative_to(path) and not agent_home.is_relative_to(path)

    approved = {}
    temporary_roots = _temp_roots()
    for root in [*temporary_roots, *roots]:
        if not root.is_absolute() or ".." in root.parts:
            continue
        try:
            resolved = root.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if root in temporary_roots and (
            public_root(resolved) or (
                resolved in {Path("/tmp"), Path("/private/tmp"), Path("/var/tmp"), Path("/private/var/tmp")}
                and not home.is_relative_to(resolved)
            )
        ):
            approved[root] = approved[resolved] = resolved
            continue
        if not public_root(resolved):
            continue
        # AGENT_HOME can itself be entered via an OS alias. Its public children
        # must still point to directories inside the canonical AGENT_HOME.
        if root.is_relative_to(config.ROOT):
            if resolved != agent_home / root.relative_to(config.ROOT):
                continue
        elif not public_root(root):
            continue
        approved[root] = approved[resolved] = resolved
    return approved


def parse_source_path(raw: str, workdir: Path) -> Path:
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\x00" in raw or re.match(r"^[a-zA-Z][\w+.-]+:", raw):
        raise MediaError("图片路径无效")
    if re.match(r"^[a-zA-Z]:", raw) and not (fs_security.IS_WINDOWS and Path(raw).is_absolute()):
        raise MediaError("图片路径无效")
    path = Path(raw)
    if ".." in path.parts or (raw.startswith("~") and not raw.startswith("~/")):
        raise MediaError("图片路径无效")
    return workdir / path.expanduser()


def _source_location(path, allowed_roots):
    matches = [root for root in allowed_roots if path.is_relative_to(root)]
    if not matches:
        raise MediaError("图片路径不在允许的目录内")
    alias = max(matches, key=lambda root: len(root.parts))
    root = allowed_roots[alias]
    relative = path.relative_to(alias)
    canonical = root / relative
    agent_home = config.ROOT.resolve()
    if (
        not relative.parts or not _public_parts(relative.parts)
        or (canonical.is_relative_to(agent_home) and not any(
            canonical.is_relative_to(agent_home / base.name) for base in _agent_sources()
        ))
    ):
        raise MediaError("图片路径不在允许的目录内")
    return root, relative


def _open_directory(trusted_root: Path, parts=()) -> int | Path:
    if fs_security.IS_WINDOWS:
        cursor = trusted_root.resolve()
        if fs_security.is_symlink_or_reparse(trusted_root):
            raise OSError("directory must not be a symlink")
        for part in parts:
            cursor = cursor / part
            if fs_security.is_symlink_or_reparse(cursor):
                raise OSError("directory must not be a symlink")
            if not cursor.exists():
                raise FileNotFoundError(str(cursor))
            if not cursor.is_dir():
                raise NotADirectoryError(str(cursor))
        return cursor
    fd = os.open(trusted_root, _DIRECTORY_FLAGS)
    try:
        for part in parts:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_regular(root: Path, relative: Path) -> tuple[BinaryIO, os.stat_result]:
    if fs_security.IS_WINDOWS:
        root_real = root.resolve()
        target = fs_security._check_confined_components(root_real, relative, create_parents=False)
        fd = fs_security.open_regular_nofollow(target, os.O_RDONLY)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise MediaError("只能导入普通图片文件")
            if not fs_security._final_path_for_fd(fd).is_relative_to(root_real):
                raise MediaError("图片路径不在允许的目录内")
            return os.fdopen(fd, "rb"), info
        except BaseException:
            os.close(fd)
            raise
    with _directory(root, relative.parts[:-1]) as directory:
        fd = os.open(relative.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise MediaError("只能导入普通图片文件")
            return os.fdopen(fd, "rb"), info
        except BaseException:
            os.close(fd)
            raise


def is_shared_tmp(path: Path) -> bool:
    return any(path.is_relative_to(root) or path.is_relative_to(root.resolve()) for root in _temp_roots())


def is_transient_source(path: Path, workdir: Path) -> bool:
    if any(path.is_relative_to(root) for root in _agent_sources()):
        return True
    # Repositories can themselves be under a shared temporary directory.
    temp_roots = _temp_roots()
    in_workspace = (
        path.is_relative_to(workdir)
        and not any(workdir in (root, root.resolve()) for root in temp_roots)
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
        if marker == 0x01 or 0xd0 <= marker <= 0xd7:
            pos += 1
            continue
        length = int.from_bytes(data[pos + 1:pos + 3], "big")
        if length < 2 or pos + 1 + length > len(data):
            break
        if marker in {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf} and length >= 8:
            height = int.from_bytes(data[pos + 4:pos + 6], "big")
            width = int.from_bytes(data[pos + 6:pos + 8], "big")
            return width, height
        pos += length + 1
    raise MediaError("JPEG 图片头无效")


def _webp_dimensions(data: bytes):
    end = int.from_bytes(data[4:8], "little") + 8
    if end < 20 or (end != len(data) and not (end % 2 and end + 1 == len(data) and data[-1] == 0)):
        raise MediaError("WebP 图片头无效")
    kind, size = data[12:16], int.from_bytes(data[16:20], "little")
    if size > end - 20 or size + (size % 2) > len(data) - 20:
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
    file, info = _open_regular(config.ROOT.resolve(), Path("media") / path)
    if not fs_security.is_owned_by_current_user(fd=file.fileno(), info=info) or info.st_size != row["size_bytes"]:
        file.close()
        raise MediaError("图片存储记录无效")
    return file


@dataclass(frozen=True)
class StagedImage:
    id: str
    relative: Path
    temporary: str
    directory: int | Path
    name: str
    caption: str
    mime: str
    size: int
    width: int
    height: int
    digest: str
    created_at: str


@contextmanager
def stage_image(source_path, *, allowed_roots, workdir, caption="", fresh_since=None, require_owner=False):
    """Validate, hash and fsync outside the SQLite writer transaction."""
    path = parse_source_path(source_path, workdir)
    root, relative = _source_location(path, allowed_roots)
    try:
        file, info = _open_regular(root, relative)
    except OSError as exc:
        raise MediaError("无法安全打开图片文件") from exc
    with file:
        if (require_owner or is_shared_tmp(root / relative)) and not fs_security.is_owned_by_current_user(
            fd=file.fileno(), info=info
        ):
            raise MediaError("图片文件必须属于当前用户")
        if fresh_since is not None and info.st_mtime < fresh_since:
            raise MediaError("图片文件早于本次任务")
        if info.st_size > MAX_IMAGE_BYTES:
            raise MediaError(f"图片大小超过 {MAX_ATTACHMENT_MIB} MiB")
        data = file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise MediaError(f"图片大小超过 {MAX_ATTACHMENT_MIB} MiB")
    mime, width, height = bitmap_info(data)
    size = len(data)
    digest = hashlib.sha256(data).hexdigest()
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
    relative = Path(stamp.strftime("%Y%m%d")) / f"{media_id}.{extension}"
    trusted_home = config.ROOT.resolve()
    temporary = ".import-" + media_id.removeprefix("img_")
    if fs_security.IS_WINDOWS:
        media_dir = trusted_home / "media"
        day_dir = media_dir / relative.parent.name
        for d in (media_dir, day_dir):
            if fs_security.is_symlink_or_reparse(d):
                raise MediaError("媒体目录不能是符号链接")
            fs_security.ensure_private_dir(d)
        # Create staging file with owner-only DACL BEFORE writing any image bytes.
        fd, temp_path = fs_security.create_private_temp_file(
            day_dir, prefix=f".import-{media_id.removeprefix('img_')}-"
        )
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            del data
            yield StagedImage(media_id, relative, temp_path.name, day_dir, name, caption,
                              mime, size, width, height, digest, stamp.isoformat())
        finally:
            fs_security.unlink_force(temp_path)
        return
    with _directory(trusted_home) as home:
        try:
            os.mkdir("media", mode=0o700, dir_fd=home)
        except FileExistsError:
            pass
    with _directory(trusted_home, ("media",)) as parent:
        try:
            os.mkdir(relative.parent.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with _directory(trusted_home, ("media", relative.parent.name)) as directory:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as file:
            try:
                file_lock.lock_fd(file.fileno(), blocking=False)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
                del data
                yield StagedImage(media_id, relative, temporary, directory, name, caption,
                                  mime, size, width, height, digest, stamp.isoformat())
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass


def commit_image(db, image: StagedImage, *, message_id=None, subtask_id=None):
    if (message_id is None) == (subtask_id is None):
        raise ValueError("图片必须关联到一条消息或一个子任务")
    existing, order = _slot(db, message_id, subtask_id, image.digest)
    if existing is not None:
        return _public(existing)
    matches = db.execute(
        "SELECT * FROM reply_media WHERE sha256=? GROUP BY rel_path ORDER BY created_at DESC", (image.digest,),
    )
    match = next((row for row in matches if _available(row)), None)
    relative = str(image.relative).replace("\\", "/")
    if match is None:
        try:
            if isinstance(image.directory, Path):
                os.replace(image.directory / image.temporary, image.directory / image.relative.name)
            else:
                os.replace(image.temporary, image.relative.name, src_dir_fd=image.directory, dst_dir_fd=image.directory)
        except OSError as exc:
            raise MediaError("图片无法写入媒体库") from exc
        db.media_paths.append(_root() / relative)
    else:
        relative = match["rel_path"]
    row = db.execute(
        """INSERT INTO reply_media(id,message_id,subtask_id,ord,name,caption,mime,size_bytes,
                                  width,height,sha256,rel_path,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
        (image.id, message_id, subtask_id, order, image.name, image.caption, image.mime, image.size,
         image.width, image.height, image.digest, relative, image.created_at),
    ).fetchone()
    return _public(row)


def discard_pending(db, tid):
    db.execute("DELETE FROM reply_media WHERE subtask_id=? AND message_id IS NULL", (tid,))


def pending_images(db, tids):
    if not tids:
        return []
    placeholders = ",".join("?" for _ in tids)
    return db.execute(
        f"""SELECT * FROM reply_media WHERE message_id IS NULL AND subtask_id IN ({placeholders})
            ORDER BY subtask_id,ord""", tuple(tids),
    ).fetchall()


def move(db, rows, mid):
    """Append distinct bitmaps and return the number dropped by the gallery limit."""
    omitted = 0
    existing = list(db.execute("SELECT sha256,ord FROM reply_media WHERE message_id=?", (mid,)))
    hashes = {row["sha256"] for row in existing}
    order = max((row["ord"] for row in existing), default=-1) + 1
    for row in rows:
        if row["sha256"] not in hashes and len(hashes) < MAX_IMAGES:
            db.execute("UPDATE reply_media SET message_id=?,ord=? WHERE id=?", (mid, order, row["id"]))
            hashes.add(row["sha256"])
            order += 1
        else:
            omitted += row["sha256"] not in hashes
            db.execute("DELETE FROM reply_media WHERE id=?", (row["id"],))
    return omitted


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
def _directory(root, parts=()):
    handle = _open_directory(root, parts)
    try:
        yield handle
    finally:
        if isinstance(handle, int):
            os.close(handle)


_IMPORT_NAME = re.compile(r"\.import-[0-9a-f]{32}(?:-[0-9a-f]{16})?")
_IMPORT_GRACE_SECONDS = 300
_PENDING_GRACE_SECONDS = 3600


def _remove_abandoned_stage(directory, name, cutoff):
    if isinstance(directory, Path):
        target = directory / name
        try:
            fd = fs_security.open_regular_nofollow(target, os.O_RDONLY)
        except OSError:
            return
        should_unlink = False
        with os.fdopen(fd, "rb") as file:
            try:
                file_lock.lock_fd(file.fileno(), blocking=False)
            except BlockingIOError:
                return
            info = os.fstat(file.fileno())
            should_unlink = stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff
        if should_unlink:
            with suppress(OSError):
                fs_security.unlink_force(target)
        return
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as file:
        try:
            file_lock.lock_fd(file.fileno(), blocking=False)
        except BlockingIOError:
            return
        info = os.fstat(file.fileno())
        if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
            os.unlink(name, dir_fd=directory)


def _scan_files(trusted_home, cutoff):
    files = {}
    with _directory(trusted_home, ("media",)) as parent:
        for day in os.listdir(parent):
            if not re.fullmatch(r"[0-9]{8}", day):
                continue
            try:
                with _directory(trusted_home, ("media", day)) as directory, os.scandir(directory) as entries:
                    for entry in entries:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                            relative = f"{day}/{entry.name}"
                            if _STORED_PATH.fullmatch(relative):
                                files[relative] = info
                            elif _IMPORT_NAME.fullmatch(entry.name) and info.st_mtime < cutoff:
                                _remove_abandoned_stage(directory, entry.name, cutoff)
                        except FileNotFoundError:
                            continue
            except FileNotFoundError:
                continue
            except NotADirectoryError:
                continue
    return files


def _references(db, relative=None):
    where, params = ("WHERE rel_path=?", (relative,)) if relative else ("", ())
    return dict(
        (row["rel_path"], (row["latest"], row["pending"], row["refs"]))
        for row in db.execute(
            f"""SELECT rel_path,max(created_at) AS latest,max(message_id IS NULL) AS pending,count(*) AS refs
                FROM reply_media {where} GROUP BY rel_path""", params,
        )
    )


def _cleanup_pending(cutoff):
    from backend.core.storage import database
    from backend.runtime.subtasks import has_live_deferred_delivery

    aged_terminal = """status IN ('done','failed','cancelled')
                      AND coalesce(unixepoch(finished_at), unixepoch(created_at)) < ?"""
    with database() as db:
        db.execute("DELETE FROM reply_media WHERE message_id IS NULL AND subtask_id IS NULL")
        candidates = [
            row["id"] for row in db.execute(
                f"""SELECT id FROM subtasks WHERE {aged_terminal} AND EXISTS (
                       SELECT 1 FROM reply_media WHERE subtask_id=subtasks.id AND message_id IS NULL
                   )""", (cutoff,),
            )
        ]
    for tid in candidates:
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                f"SELECT * FROM subtasks WHERE id=? AND {aged_terminal}", (tid, cutoff),
            ).fetchone()
            if row is not None and not has_live_deferred_delivery(db, row):
                discard_pending(db, tid)


def cleanup():
    """Scan without a database lock and recheck each eviction against concurrent imports."""
    from backend.core.storage import database

    budget = _settings().get("max_bytes", DEFAULT_STORE_BYTES)
    if type(budget) is not int or budget < 0:
        budget = DEFAULT_STORE_BYTES
    trusted_home = config.ROOT.resolve()
    now = time.time()
    try:
        files = _scan_files(trusted_home, now - _IMPORT_GRACE_SECONDS)
        _cleanup_pending(now - _PENDING_GRACE_SECONDS)
        with database() as db:
            referenced = _references(db)
        used = sum(info.st_size for relative, info in files.items() if relative in referenced)
        for relative in sorted(files, key=lambda key: referenced.get(key, ("", 0, 0))):
            ref = referenced.get(relative)
            if ref is not None and (used <= budget or ref[1]):
                continue
            day, name = relative.split("/")
            try:
                with _directory(trusted_home, ("media", day)) as directory, database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if _references(db, relative).get(relative) != ref:
                        continue
                    if isinstance(directory, Path):
                        fs_security.unlink_force(directory / name)
                    else:
                        os.unlink(name, dir_fd=directory)
                if ref is not None:
                    used -= files[relative].st_size
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("回复图片清理未完成")


async def maintenance():
    while True:
        await asyncio.to_thread(cleanup)
        await asyncio.sleep(86400)
