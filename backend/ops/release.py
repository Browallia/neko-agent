"""Validate and stage Phase 1 Release artifacts."""

import gzip
import hashlib
import http.client
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import urljoin

from backend.core import fs_security, public_network

RELEASES = "https://github.com/Browallia/neko-agent/releases"
DEFAULT_MANIFEST = f"{RELEASES}/latest/download/release-manifest.json"
VERSION_PATTERN = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_DOWNLOAD = 64 << 20
MAX_EXPANDED = 256 << 20
MAX_FILES = 8192
MAX_HIGHLIGHTS = 5
MAX_HIGHLIGHT_LENGTH = 140
MAX_RAW_HIGHLIGHT_LENGTH = 4096
BULLET = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+)")
LINK_TARGET = r"(?:[^()\n]|\([^()\n]*\))*"
logger = logging.getLogger(__name__)


class UpdateError(ValueError):
    pass


def version_key(version):
    if not isinstance(version, str) or len(version) > 40 or not re.fullmatch(VERSION_PATTERN, version):
        raise UpdateError("invalid stable Release version")
    return tuple(map(int, version.split(".")))


def manifest_url():
    return os.getenv("NEKO_UPDATE_MANIFEST_URL") or DEFAULT_MANIFEST


def discovery_enabled():
    return os.getenv("NEKO_UPDATE_ENABLED", "1").lower() not in {"0", "false", "off"}


def fetch(url, limit, *, etag=None):
    for attempt in range(3):
        try:
            return public_network.download(url, limit, etag=etag, prefer_ipv4=attempt != 0)
        except (OSError, http.client.HTTPException):
            if attempt == 2:
                raise UpdateError("Release download failed") from None


def sanitize_highlight(text):
    text = "".join(
        " " if char.isspace() else char for char in text
        if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )
    text = BULLET.sub("", text)
    text = re.sub(rf"!?\[([^\[\]]*)\]\({LINK_TARGET}\)",
                  lambda match: "" if match[0].startswith("!") else match[1], text)
    text = re.sub(r"<\/?[A-Za-z][^<>]*>", "", text)
    text = text.replace("`", "")
    for marker in ("**", "__", "~~", "*"):
        token = re.escape(marker)
        text = re.sub(rf"{token}(?=\S)(.+?)(?<=\S){token}", r"\1", text)
    text = re.sub(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)", r"\1", text)
    text = re.sub(r"\s+by\s+@[\w-]+\s+in\s+https?://\S+\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"https?://[^\s<>，。；！？]+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*\(#\d+\)\s*$", "", text)
    return " ".join(text.split())


def sanitize_highlights(items):
    highlights = []
    truncated = False
    for raw in items:
        if not isinstance(raw, str) or not (item := sanitize_highlight(raw[:MAX_RAW_HIGHLIGHT_LENGTH])):
            continue
        truncated |= len(raw) > MAX_RAW_HIGHLIGHT_LENGTH
        if len(item) > MAX_HIGHLIGHT_LENGTH:
            item = item[:MAX_HIGHLIGHT_LENGTH - 1].rstrip() + "…"
            truncated = True
        if item in highlights:
            continue
        if len(highlights) == MAX_HIGHLIGHTS:
            return highlights, True
        highlights.append(item)
    return highlights, truncated


def sanitize_release_notes_url(url, source, tag):
    if source == DEFAULT_MANIFEST:
        official = f"{RELEASES}/tag/{tag}"
        if url is None:
            return official
        if url != official:
            return None
    try:
        public_network.https_url(url)
    except public_network.PublicNetworkError:
        return None
    if not url.startswith("https://") or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in url):
        return None
    return url


def published_at(value):
    if isinstance(value, str) and len(value) <= 40 and re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T", value):
        try:
            if datetime.fromisoformat(value).tzinfo is not None:
                return value
        except ValueError:
            pass
    return None


def validate_manifest(raw, source):
    if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise UpdateError("unsupported Release manifest schema")
    version = raw.get("version")
    version_key(version)
    tag = f"v{version}"
    if raw.get("tag") != tag or raw.get("channel") != "stable":
        raise UpdateError("Release tag or channel does not match the manifest")
    artifact = raw.get("artifact")
    if not isinstance(artifact, dict):
        raise UpdateError("Release artifact is missing")
    name = f"neko-agent-{tag}.tar.gz"
    url = artifact.get("url")
    parsed = public_network.https_url(url)
    if (
        parsed.path.rsplit("/", 1)[-1] != name or url != raw.get("tarball_url")
        or (source == DEFAULT_MANIFEST and url != f"{RELEASES}/download/{tag}/{name}")
    ):
        raise UpdateError("invalid Release artifact URL")
    for digest in (artifact.get("sha256"), raw.get("deps_sha256")):
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise UpdateError("invalid Release SHA-256")
    if raw.get("sha256") != artifact["sha256"]:
        raise UpdateError("Release SHA-256 fields disagree")
    size = artifact.get("size")
    schema = raw.get("db_schema_version")
    minimum = raw.get("min_python")
    if type(size) is not int or not 0 < size <= MAX_DOWNLOAD:
        raise UpdateError("invalid Release artifact size")
    if type(schema) is not int or not 1 <= schema <= 2**31 - 1:
        raise UpdateError("invalid Release database schema version")
    if not isinstance(minimum, str) or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}", minimum):
        raise UpdateError("invalid Release minimum Python version")
    items = raw.get("highlights")
    if not isinstance(items, list):
        items = next((raw[key].splitlines() for key in ("release_notes", "summary")
                      if isinstance(raw.get(key), str) and raw[key].strip()), [])
    highlights, truncated = sanitize_highlights(items)
    return {
        **raw,
        "published_at": published_at(raw.get("published_at")),
        "highlights": highlights,
        "highlights_truncated": truncated or raw.get("highlights_truncated") is True,
        "release_notes_url": sanitize_release_notes_url(raw.get("release_notes_url"), source, tag),
    }


def discover(etag=""):
    source = manifest_url()
    data, new_etag = fetch(source, 64 << 10, etag=etag)
    if data is None:
        return None, new_etag
    try:
        return validate_manifest(json.loads(data), source), new_etag
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise UpdateError("Release manifest is not valid JSON") from None


def artifact_bytes(manifest):
    artifact = manifest["artifact"]
    name = f'neko-agent-{manifest["tag"]}.tar.gz'
    sums = fetch(urljoin(artifact["url"], "SHA256SUMS.txt"), 64 << 10).decode("ascii")
    matches = [
        fields[0] for line in sums.splitlines() if len(fields := line.split()) == 2
        and fields[1].removeprefix("*") == name
    ]
    if matches != [artifact["sha256"]]:
        raise UpdateError("Release SHA-256 does not match SHA256SUMS.txt")
    data = fetch(artifact["url"], artifact["size"])
    if len(data) != artifact["size"] or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
        raise UpdateError("Release artifact size or SHA-256 did not match")
    return data


WINDOWS_DEVICES = {
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"{prefix}{n}" for prefix in ("com", "lpt") for n in "123456789¹²³"),
}


def _windows_archive_parts(path, spellings):
    # Record implicit parent directories too: Foo/a and foo/b would merge.
    folded = []
    for part in path.parts:
        name = part.casefold()
        if (part.endswith((".", " ")) or any(c in '<>:"|?*' or ord(c) < 32 for c in part)
                or name.split(".", 1)[0].rstrip(" ") in WINDOWS_DEVICES):
            raise UpdateError("unsafe Windows Release archive member")
        folded.append(name)
        spelling, spellings = spellings.setdefault(name, (part, {}))
        if spelling != part:
            raise UpdateError("unsafe case collision in Windows Release archive")
    return tuple(folded)


def unpack(data, target):
    # Bound the entire gzip stream, including metadata records parsed by tarfile.
    with tempfile.TemporaryFile() as expanded, gzip.GzipFile(fileobj=io.BytesIO(data)) as zipped:
        remaining = MAX_EXPANDED
        while chunk := zipped.read(min(1 << 20, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise UpdateError("unpacked Release exceeds size limit")
            expanded.write(chunk)
        expanded.seek(0)
        with tarfile.open(fileobj=expanded, mode="r:") as archive:
            seen = set()
            spellings = {}
            target = target.resolve(strict=True)
            windows = sys.platform == "win32"
            for count, member in enumerate(archive, 1):
                path = PurePosixPath(member.name)
                if (
                    count > MAX_FILES or path.is_absolute() or ".." in path.parts
                    or not path.parts or "\\" in member.name or len(member.name) > 4096
                    or member.size < 0 or not (member.isdir() or member.type in tarfile.REGULAR_TYPES)
                    or member.issparse()
                ):
                    raise UpdateError("unsafe Release archive member")
                parts = _windows_archive_parts(path, spellings) if windows else path.parts
                if parts in seen or any(part in {".git", ".venv", ".env", ".neko-venv"} for part in parts):
                    raise UpdateError("unsafe Release archive member")
                seen.add(parts)
                dst = target.joinpath(*path.parts)
                resolved = dst.resolve()
                if not resolved.is_relative_to(target) or resolved == target:
                    raise UpdateError("unsafe Release archive path")
                if member.isdir():
                    dst.mkdir(parents=True, exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, dst.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    dst.chmod(0o700 if member.mode & 0o111 else 0o600)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def validate_slot(slot, manifest):
    metadata = json.loads((slot / "RELEASE_META.json").read_bytes())
    if not isinstance(metadata, dict) or any(metadata.get(key) != manifest[key] for key in ("version", "deps_sha256", "db_schema_version")):
        raise UpdateError("Release metadata differs from manifest")
    if not isinstance(metadata.get("git_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", metadata["git_sha"]):
        raise UpdateError("Release commit identity is missing")
    if metadata.get("build_id") != f'{manifest["version"]}+{metadata["git_sha"][:12]}':
        raise UpdateError("Release build identity differs from its commit")
    if digest(slot / "requirements.txt") != manifest["deps_sha256"]:
        raise UpdateError("Release requirements SHA-256 did not match")
    launcher = ((slot / "start.ps1").is_file() if sys.platform == "win32"
                else os.access(slot / "start.sh", os.X_OK))
    if not (slot / "frontend/dist/index.html").is_file() or not launcher:
        raise UpdateError("Release is missing its frontend or executable launcher")
    return metadata


# Match known diagnostics and emit fixed text. Raw output can contain local paths,
# authenticated package-index URLs, or arbitrary text emitted by a build step.
COMMAND_DIAGNOSTICS = (
    (r"ensurepip (?:is )?(?:not available|disabled)|no module named ['\"]?ensurepip", "ensurepip is unavailable"),
    (r"\bensurepip\b", "ensurepip failed to install pip"),
    (r"no module named ['\"]?(venv|virtualenv|pip)\b", "Python module {0} is unavailable"),
    (r"permission denied|operation not permitted", "permission denied"),
    (r"no space left on device|disk quota exceeded", "insufficient disk space"),
    (r"read-only file system", "read-only filesystem"),
    (r"\brequires .+?, which is not installed\b", "pip check found a missing dependency"),
    (r"\bhas requirement .+? but you have \S+", "pip check found an incompatible dependency version"),
    (r"no matching distribution found|could not find a version that satisfies", "no matching package distribution found"),
    (r"failed building wheel|failed to build (?:installable )?wheels?", "failed to build a package wheel"),
    (r"release version/schema mismatch", "Release version/schema mismatch"),
    (r"modulenotfounderror:|importerror:", "Python import failed"),
    (r"certificate verify failed", "TLS certificate verification failed"),
    (r"temporary failure in name resolution|network is unreachable|connection refused|failed to download", "network or download failure"),
)


def _output_diagnostic(output):
    if not output:
        return None
    # Inspect bounded samples of the setup messages and final error independently.
    samples = (output,) if len(output) <= 8192 else (output[:4096], output[-4096:])
    for sample in samples:
        if isinstance(sample, bytes):  # TimeoutExpired captures bytes even with text=True.
            sample = sample.decode(errors="replace")
        sample = " ".join(sample.lower().split())
        for pattern, summary in COMMAND_DIAGNOSTICS:
            if match := re.search(pattern, sample):
                return summary.format(*match.groups())
    return None


def command_diagnostic(exc):
    for output in (exc.stderr, exc.stdout):
        if summary := _output_diagnostic(output):
            return summary
    return f"exit status {exc.returncode}"


def run(argv, *, cwd=None, env=None, capture=False, timeout=300, operation=None):
    command = os.path.basename(argv[0])
    details = []
    try:
        result = subprocess.run(
            argv, check=True, cwd=cwd, env=env, timeout=timeout, text=True, errors="replace",
            stdin=subprocess.DEVNULL, capture_output=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            reason = command_diagnostic(exc)
            status = f"exit status {exc.returncode}"
        else:
            status = reason = "timed out"
        for stream, output in (("stderr", exc.stderr), ("stdout", exc.stdout)):
            if output:
                # Log only recognized diagnostics. Build tooling can print arbitrary credentials.
                summary = _output_diagnostic(output) or "unrecognized output"
                details.append(f"{stream}: {summary}")
    except OSError as exc:
        status = reason = os.strerror(exc.errno) if exc.errno else "could not start command"
    else:
        return result.stdout if capture else None
    logger.warning("%s failed during update (%s)", operation or command, "; ".join([status, *details]))
    raise UpdateError(f"{command} command failed during update ({reason})")


def venv_commands(path):
    yield "venv", [sys.executable, "-m", "venv", str(path)]
    # uv resolves the dependencies of its seed packages. virtualenv can seed pip
    # offline, but its bundled packages are installed without resolving dependencies.
    if uv := shutil.which("uv"):
        yield "uv", [uv, "venv", "--python", sys.executable, "--seed", str(path)]
    pip_seed = ["--no-periodic-update", "--no-setuptools", "--no-wheel", str(path)]
    if virtualenv := shutil.which("virtualenv"):
        yield "virtualenv", [virtualenv, "-p", sys.executable, *pip_seed]
    yield "python -m virtualenv", [sys.executable, "-m", "virtualenv", *pip_seed]


def create_venv(path, python):
    failures = []
    for method, argv in venv_commands(path):
        try:
            run(argv, operation=method)
            run([str(python), "-I", "-m", "pip", "--version"], operation=f"{method} pip probe")
        except UpdateError as exc:
            failures.append(f"{method}: {exc}")
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                pass
            except OSError:
                raise UpdateError(
                    "Could not remove the incomplete Python virtual environment. "
                    "Check the dependency cache permissions and retry."
                ) from None
        else:
            return
    details = "; ".join(failures)
    raise UpdateError(
        "Could not create a Python virtual environment with pip. "
        "On Debian/Ubuntu, install python3-venv or "
        f"python{sys.version_info.major}.{sys.version_info.minor}-venv for the Python running Neko. "
        "Alternatively, install virtualenv and make it available to the service. "
        f"Attempts: {details}."
    )


def venv_python(path):
    return path / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def prepare_venv(path, requirements):
    python = venv_python(path)
    if os.path.lexists(path):
        if fs_security.is_symlink_or_reparse(path) or not path.is_dir():
            raise UpdateError("dependency cache must be a local directory")
        if (path / ".neko-ready").is_file():
            if not python.is_file() or (sys.platform != "win32" and not os.access(python, os.X_OK)):
                raise UpdateError("dependency cache is incomplete")
            return python
        shutil.rmtree(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Install at the final pathname because executable scripts contain absolute shebangs.
        create_venv(path, python)
        run([str(python), "-m", "pip", "install", "-r", str(requirements)], operation="pip install")
        run([str(python), "-m", "pip", "check"], operation="pip check")
        (path / ".neko-ready").touch()
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return python
