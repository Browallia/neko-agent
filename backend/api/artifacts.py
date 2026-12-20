import codecs
import errno
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from backend.core import config
from backend.runtime.step_summary import redact_sensitive

router = APIRouter(prefix="/api/artifacts")
MAX_MARKDOWN_BYTES = 512 * 1024
_PRIVATE_DIRS = frozenset({"secrets", "credentials", "plugin_secrets"})
_PRIVATE_FILES = frozenset({"secrets.md", "credentials.md"})
_PRIVATE_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db", ".env", ".pem", ".key"})


def _public_parts(path: Path) -> bool:
    return (
        path.name.lower() not in _PRIVATE_FILES
        and all(not part.startswith(".") and Path(part).suffix.lower() not in _PRIVATE_SUFFIXES for part in path.parts)
        and all(part.lower() not in _PRIVATE_DIRS for part in path.parts[:-1])
    )


def _read_markdown(root: Path, relative: Path) -> tuple[bytes, os.stat_result]:
    # Open the resolved path without following links introduced after validation.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(
            relative.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise HTTPException(403, "只能预览普通 Markdown 文件")
            return file.read(MAX_MARKDOWN_BYTES + 1), info
    finally:
        os.close(directory)


@router.get("/markdown")
def markdown_artifact(
    path: Annotated[str, Query(min_length=1, max_length=4096)], response: Response
):
    if "\x00" in path:
        raise HTTPException(400, "Markdown 路径格式无效")
    requested_path = Path(path)
    if path.startswith("~/"):
        candidate = Path.home() / path[2:]
    elif requested_path.is_absolute():
        candidate = requested_path
    elif requested_path.parts and requested_path.parts[0] in ("memory", "reports"):
        candidate = config.ROOT / requested_path
    else:
        candidate = config.PROJECT_ROOT / path
    if ".." in candidate.parts:
        raise HTTPException(403, "该路径不在允许预览的范围内")
    if candidate.suffix.lower() != ".md":
        raise HTTPException(400, "仅支持 .md 文件")

    home_roots = (config.ROOT / "reports", config.ROOT / "memory")
    roots = (*home_roots, config.PROJECT_ROOT)
    root = next((folder for folder in roots if candidate.is_relative_to(folder)), None)
    project_data_roots = (config.PROJECT_ROOT / "memory", config.PROJECT_ROOT / "reports")
    if root == config.PROJECT_ROOT and any(candidate.is_relative_to(folder) for folder in project_data_roots):
        raise HTTPException(403, "该路径不在允许预览的范围内")
    if root is None or not _public_parts(candidate.relative_to(root)):
        raise HTTPException(403, "该路径不在允许预览的范围内")

    try:
        target = candidate.resolve()
        if not target.is_relative_to(root) or not _public_parts(target.relative_to(root)):
            raise HTTPException(403, "该路径不在允许预览的范围内")
        if (
            root == config.PROJECT_ROOT
            and config.ROOT != root
            and (candidate.is_relative_to(config.ROOT) or target.is_relative_to(config.ROOT))
        ):
            raise HTTPException(403, "该路径不在允许预览的范围内")
        if root == config.PROJECT_ROOT and any(target.is_relative_to(folder) for folder in project_data_roots):
            raise HTTPException(403, "该路径不在允许预览的范围内")
        if target.suffix.lower() != ".md":
            raise HTTPException(403, "只能预览 Markdown 文件")
        data, info = _read_markdown(root, target.relative_to(root))
    except FileNotFoundError as exc:
        raise HTTPException(404, "Markdown 文件不存在或已移动") from exc
    except (PermissionError, RuntimeError) as exc:
        raise HTTPException(403, "无法访问该 Markdown 文件") from exc
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise HTTPException(400, "Markdown 路径过长") from exc
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
            raise HTTPException(403, "只能预览可访问的普通 Markdown 文件") from exc
        raise

    truncated = len(data) > MAX_MARKDOWN_BYTES
    try:
        decoder = codecs.getincrementaldecoder("utf-8-sig")()
        content = decoder.decode(data[:MAX_MARKDOWN_BYTES], final=not truncated)
    except UnicodeDecodeError as exc:
        raise HTTPException(400, "Markdown 文件需要使用 UTF-8 编码") from exc

    display_root = config.ROOT if root in home_roots else config.PROJECT_ROOT
    safe_content = redact_sensitive(content, str(display_root)) + ("\n" if content.endswith("\n") else "")
    response.headers["Cache-Control"] = "no-store"
    return {
        "path": target.relative_to(display_root).as_posix(),
        "name": target.name,
        "content": safe_content,
        "size": info.st_size,
        "updated_at": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
        "truncated": truncated,
    }
