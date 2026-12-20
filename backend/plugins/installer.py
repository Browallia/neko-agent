"""Stage external packages without importing their code or invoking Git."""

import gzip
import hashlib
import http.client
import io
import json
import os
import re
import socket
import stat
import tarfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

from backend.core.public_network import is_public_address
from backend.plugins import docs
from backend.plugins.manifest import (
    PLUGIN_ID,
    load_manifest,
    markdown_path,
    version_key,
)

DEFAULT_PLUGIN_REGISTRY_URL = (
    "https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json"
)
MAX_DOWNLOAD = 24 * 1024 * 1024
MAX_PACKAGE = 48 * 1024 * 1024
MAX_FILES = 4096
METADATA = ".install_meta.json"
IGNORED = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__", METADATA}
GITHUB_REPO = re.compile(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/?")
SHA256 = re.compile(r"[a-fA-F0-9]{64}")


class SourceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise SourceError(message)


def https_url(url):
    require(
        len(url) <= 4096
        and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in url),
        "插件下载地址无效",
    )
    parsed = urlsplit(url)
    require(
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment,
        "插件下载源必须是公开的 HTTPS 地址",
    )
    return parsed


def download(url, limit):
    for _ in range(6):
        parsed = https_url(url)
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        require(
            addresses and all(is_public_address(row[4][0]) for row in addresses),
            "插件下载源禁止访问非公开地址",
        )
        # Connect to the checked IP while retaining the original hostname for TLS.
        connection = http.client.HTTPSConnection(parsed.hostname, timeout=10)
        ips = [row[4][0] for row in addresses]
        address = next((ip for ip in ips if ":" not in ip), ips[0])
        connection._create_connection = (
            lambda _target, timeout, source_address, *, address=address: (
                socket.create_connection((address, 443), timeout, source_address)
            )
        )
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            connection.request(
                "GET", path, headers={"User-Agent": "Neko-Plugin-Installer"}
            )
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                require(location, "无效的插件下载跳转")
                url = urljoin(url, location)
                continue
            require(response.status == 200, f"插件下载失败（HTTP {response.status}）")
            data = response.read(limit + 1)
            require(len(data) <= limit, "插件下载超过大小限制")
            return data
        finally:
            connection.close()
    raise SourceError("插件下载跳转过多")


def safe_file(path, limit, *, dir_fd=None):
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
    )
    with os.fdopen(descriptor, "rb") as file:
        require(stat.S_ISREG(os.fstat(file.fileno()).st_mode), "插件只支持普通文件")
        data = file.read(limit + 1)
        require(len(data) <= limit, "插件包超过大小限制")
        return data


def local_registry_archive(base, url):
    path = PurePosixPath(url)
    error = "本地插件下载地址必须位于索引目录内"
    require(
        not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in url
        and path.as_posix() != ".",
        error,
    )
    try:
        base = base.resolve()
        target = base / path
        resolved = target.resolve()
        parent = target.parent.resolve()
        require(
            resolved != base
            and resolved.is_relative_to(base)
            and parent.is_relative_to(base),
            error,
        )
        # Anchor each open to its parent so a directory swap cannot redirect the read.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(base, flags)
        try:
            for part in parent.relative_to(base).parts:
                child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            return safe_file(target.name, MAX_DOWNLOAD, dir_fd=descriptor)
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError) as exc:
        raise SourceError(error) from exc


def package_files(root):
    require(root.is_dir() and not root.is_symlink(), "无效的插件目录")
    files = {}
    remaining = MAX_PACKAGE
    entries = 0
    for directory, dirs, names in os.walk(root, onerror=_raise):
        dirs[:] = [name for name in dirs if name not in IGNORED]
        parent = Path(directory)
        require(
            not any((parent / name).is_symlink() for name in dirs),
            "插件目录禁止符号链接",
        )
        entries += len(dirs) + len(names)
        require(entries <= MAX_FILES, "插件包包含过多文件")
        for name in sorted(set(names) - IGNORED):
            path = parent / name
            data = safe_file(path, remaining)
            remaining -= len(data)
            files[path.relative_to(root).as_posix()] = data
    return files


def _raise(error):
    raise error


def validate_doc_sizes(files):
    for path, content in files.items():
        if len(content) > docs.MAX_DOC_BYTES and markdown_path(path):
            raise SourceError(
                f"文档大小超限：{path}（最多 {docs.MAX_DOC_BYTES // 1024} KiB）"
            )
        if len(content) > docs.MAX_ASSET_BYTES and docs.asset_type(path):
            raise SourceError(
                f"文档图片大小超限：{path}（最多 {docs.MAX_ASSET_BYTES // 1024} KiB）"
            )


def archive_files(data):
    files = {}
    seen = set()
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            raw = compressed.read(MAX_PACKAGE + 4 * 1024 * 1024 + 1)
        require(len(raw) <= MAX_PACKAGE + 4 * 1024 * 1024, "插件压缩包超过解压限制")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for member in archive:
                path = PurePosixPath(member.name)
                name = path.as_posix()
                require(
                    not path.is_absolute()
                    and name != "."
                    and ".." not in path.parts
                    and "\\" not in name
                    and name not in seen
                    and len(path.parts) <= 32,
                    "插件压缩包包含无效路径",
                )
                require(
                    member.isdir() or member.isfile(), "插件压缩包只支持普通文件和目录"
                )
                seen.add(name)
                total += member.size
                require(
                    len(seen) <= MAX_FILES and total <= MAX_PACKAGE,
                    "插件压缩包超过限制",
                )
                if member.isfile():
                    with archive.extractfile(member) as handle:
                        if not IGNORED.intersection(path.parts):
                            files[name] = handle.read()
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise SourceError("无效的 tar.gz 插件包") from exc
    return files


def pick_package(files, plugin_id):
    roots = [
        PurePosixPath(name).parent
        for name in files
        if PurePosixPath(name).name == "plugin.json"
    ]
    candidates = []
    for root in roots:
        try:
            manifest = json.loads(files[(root / "plugin.json").as_posix()])
            candidate = manifest["id"]
        except (ValueError, KeyError, TypeError):
            continue
        if (
            isinstance(candidate, str)
            and PLUGIN_ID.fullmatch(candidate)
            and (not plugin_id or candidate == plugin_id)
        ):
            candidates.append((root, candidate))
    require(candidates, "来源中找不到指定插件")
    require(len(candidates) == 1, "来源包含多个匹配插件，请指定唯一插件 ID")
    root, candidate = candidates[0]
    return candidate, {
        PurePosixPath(name).relative_to(root).as_posix(): content
        for name, content in files.items()
        if PurePosixPath(name).is_relative_to(root)
    }


def registry_entries(raw):
    index = json.loads(raw)
    require(
        isinstance(index, dict)
        and index.get("registry_version") == "1.0"
        and isinstance(index.get("plugins"), list),
        "无效的 registry.json 索引",
    )
    entries = {}
    for item in index["plugins"]:
        require(isinstance(item, dict), "无效的索引条目")
        plugin_id = item.get("id")
        require(
            isinstance(plugin_id, str)
            and PLUGIN_ID.fullmatch(plugin_id)
            and plugin_id not in entries
            and isinstance(item.get("download_url"), str)
            and isinstance(item.get("sha256"), str)
            and SHA256.fullmatch(item["sha256"]),
            "索引条目缺少有效 ID、下载地址或 SHA-256",
        )
        version_key(item.get("latest_version"))
        entries[plugin_id] = item
    return entries


def read_registry(location):
    remote = bool(urlsplit(location).scheme)
    if remote:
        require(not https_url(location).query, "索引地址禁止携带查询参数")
        raw = download(location, 1024 * 1024)
    else:
        path = Path(location).expanduser()
        require(path.is_absolute(), "本地索引须使用宿主机绝对路径")
        location = str(path)
        raw = safe_file(path, 1024 * 1024)
    return location, remote, registry_entries(raw)


def stage(directory, kind, location, plugin_id):
    require(not plugin_id or PLUGIN_ID.fullmatch(plugin_id), "无效的插件 ID")
    index_version = None
    if kind == "local":
        path = Path(location).expanduser()
        require(path.is_absolute(), "本地插件须使用宿主机绝对路径")
        location = str(path)
        files = package_files(path)
    elif kind == "archive":
        path = Path(location).expanduser()
        require(path.is_absolute(), "本地归档须使用宿主机绝对路径")
        location = str(path)
        files = archive_files(safe_file(path, MAX_DOWNLOAD))
    elif kind == "github":
        parsed = https_url(location)
        match = GITHUB_REPO.fullmatch(parsed.path)
        require(
            parsed.hostname == "github.com" and match and not parsed.query,
            "请提供 GitHub 仓库 URL",
        )
        owner, repo = match.groups()
        repo = repo.removesuffix(".git")
        require(repo not in {"", ".", ".."}, "无效的 GitHub 仓库名")
        location = f"https://github.com/{owner}/{repo}"
        files = archive_files(
            download(
                f"https://api.github.com/repos/{owner}/{repo}/tarball", MAX_DOWNLOAD
            )
        )
    elif kind == "registry":
        location, remote, entries = read_registry(location)
        require(plugin_id in entries, "请选择索引中要安装的插件")
        entry = entries[plugin_id]
        url = (
            urljoin(location, entry["download_url"])
            if remote
            else entry["download_url"]
        )
        if remote or urlsplit(url).scheme:
            archive = download(url, MAX_DOWNLOAD)
        else:
            archive = local_registry_archive(Path(location).parent, url)
        require(
            hashlib.sha256(archive).hexdigest() == entry["sha256"].lower(),
            "插件包 SHA-256 校验失败",
        )
        index_version = entry["latest_version"]
        files = archive_files(archive)
    else:
        raise ValueError("未知的插件来源")

    actual_id, selected = pick_package(files, plugin_id)
    validate_doc_sizes(selected)
    destination = directory / actual_id
    destination.mkdir(mode=0o700)
    for name, content in selected.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    manifest = load_manifest(destination)
    entry = manifest["runtime"]["entry"].split(":")[0] + ".py"
    require(entry in selected, "缺少有效的插件入口")
    try:
        compile(selected[entry], entry, "exec")
    except (SyntaxError, ValueError) as exc:
        raise SourceError("插件入口含有无效的 Python 语法") from exc
    require(
        not index_version or manifest["version"] == index_version, "清单版本与索引不符"
    )
    (destination / METADATA).write_text(
        json.dumps({"kind": kind, "location": location}, ensure_ascii=False),
        encoding="utf-8",
    )
    return destination
