#!/usr/bin/env bash
set -eu

if ! command -v python3 >/dev/null 2>&1; then
  printf '%s\n' 'Neko install requires Python 3.11 or newer with venv and pip.' >&2
  exit 1
fi

exec python3 - "$@" <<'PY'
"""Install a verified Neko Release into a per-user slot directory."""

import argparse
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DEFAULT_REPO = "Browallia/neko-agent"
MAX_DOWNLOAD = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url, path, limit):
    if shutil.which("curl") is None:
        raise ValueError("curl is required to download a Release")
    subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location",
         "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
         "--retry", "3", "--connect-timeout", "15", "--max-time", "180",
         "--max-filesize", str(limit), "--output", str(path), "--", url],
        check=True,
    )


def validate_manifest(manifest, tag, releases_url):
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ValueError("unsupported release manifest schema")
    found = manifest.get("tag")
    if not isinstance(found, str) or not TAG.fullmatch(found) or (tag is not None and found != tag):
        raise ValueError("manifest tag does not match the requested Release")
    if manifest.get("version") != found[1:]:
        raise ValueError("manifest version does not match its tag")
    filename = f"neko-agent-{found}.tar.gz"
    artifact = manifest.get("artifact")
    if not isinstance(artifact, dict):
        raise ValueError("manifest has no artifact")
    url = artifact.get("url")
    expected_url = f"{releases_url}/download/{found}/{filename}"
    sha256 = artifact.get("sha256", "")
    size = artifact.get("size")
    if (
        not isinstance(url, str)
        or url != manifest.get("tarball_url")
        or sha256 != manifest.get("sha256")
        or not isinstance(sha256, str)
        or not SHA256.fullmatch(sha256)
        or type(size) is not int
        or not 0 < size <= MAX_DOWNLOAD
        or (releases_url is not None and url != expected_url)
    ):
        raise ValueError("invalid Release artifact URL, size or SHA-256")
    deps = manifest.get("deps_sha256", "")
    if not isinstance(deps, str) or not SHA256.fullmatch(deps):
        raise ValueError("manifest has an invalid dependency hash")
    if type(manifest.get("db_schema_version")) is not int or manifest["db_schema_version"] < 1:
        raise ValueError("manifest has an invalid database schema version")
    minimum = manifest.get("min_python")
    if not isinstance(minimum, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum):
        raise ValueError("manifest has an invalid minimum Python version")
    if sys.version_info[:2] < tuple(map(int, minimum.split("."))):
        raise ValueError(f"this Release requires Python {minimum} or newer")
    return found, filename


def unpack(archive, destination):
    total = 0
    with tarfile.open(archive, mode="r:gz") as package:
        for count, member in enumerate(package, 1):
            path = PurePosixPath(member.name)
            if (
                count > 10_000 or path.is_absolute() or not path.parts
                or ".." in path.parts or not (member.isdir() or member.isfile())
                or member.size < 0
            ):
                raise ValueError(f"unsafe archive member: {member.name}")
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > MAX_EXPANDED:
                raise ValueError("unpacked Release exceeds size limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o700 if member.mode & 0o111 else 0o600)


def venv_commands(path):
    # Keep this standalone installer in sync with backend/ops/release.py.
    yield [sys.executable, "-m", "venv", str(path)]
    if uv := shutil.which("uv"):
        yield [uv, "venv", "--python", sys.executable, "--seed", str(path)]
    pip_seed = ["--no-periodic-update", "--no-setuptools", "--no-wheel", str(path)]
    if virtualenv := shutil.which("virtualenv"):
        yield [virtualenv, "-p", sys.executable, *pip_seed]
    yield [sys.executable, "-m", "virtualenv", *pip_seed]


def prepare_venv(path, requirements):
    ready = path / ".neko-ready"
    python = path / "bin/python"
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not ready.is_file() or not os.access(python, os.X_OK):
            raise ValueError(f"unusable dependency environment: {path}")
        return
    try:
        for create in venv_commands(path):
            try:
                subprocess.run(create, check=True)
                subprocess.run([str(python), "-I", "-m", "pip", "--version"], check=True)
            except (OSError, subprocess.CalledProcessError):
                try:
                    shutil.rmtree(path)
                except FileNotFoundError:
                    pass
            else:
                break
        else:
            raise ValueError("Python cannot bootstrap pip; install python3-venv, uv, or virtualenv")

        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
        subprocess.run([str(python), "-m", "pip", "check"], check=True)
        ready.touch()
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def install(root, archive, manifest, tag, stage):
    slot = root / "releases" / tag
    current = root / "current"
    if current.is_symlink():
        if current.resolve() != slot:
            raise ValueError(f"this installer initializes new installations; current points to {current.readlink()}")
    elif current.exists():
        raise ValueError(f"expected a Release symlink at {current}")
    venv_hash = manifest["deps_sha256"]
    venv = root / "venvs" / venv_hash
    for folder in (slot.parent, venv.parent):
        if folder.is_symlink():
            raise ValueError(f"expected an installation directory at {folder}")
        folder.mkdir(exist_ok=True)

    staged_slot = stage / tag
    staged_slot.mkdir()
    unpack(archive, staged_slot)
    metadata = json.loads((staged_slot / "RELEASE_META.json").read_text())
    if not isinstance(metadata, dict) or any(
        metadata.get(key) != manifest[key] for key in ("version", "deps_sha256", "db_schema_version")
    ):
        raise ValueError("RELEASE_META.json disagrees with the manifest")
    if not (staged_slot / "frontend/dist/index.html").is_file() or not os.access(staged_slot / "start.sh", os.X_OK):
        raise ValueError("Release is missing its frontend or executable start.sh")
    requirements = staged_slot / "requirements.txt"
    if digest(requirements) != venv_hash:
        raise ValueError("requirements.txt SHA-256 disagrees with the manifest")

    marker = ".neko-archive-sha256"
    venv_link = Path("../..") / "venvs" / venv_hash
    if slot.exists() or slot.is_symlink():
        if (
            slot.is_symlink() or not (slot / marker).is_file()
            or (slot / marker).read_text() != manifest["sha256"]
            or not (slot / ".venv").is_symlink() or (slot / ".venv").readlink() != venv_link
        ):
            raise ValueError(f"existing slot does not match this Release: {slot}")
        if not (venv / ".neko-ready").is_file():
            raise ValueError(f"existing slot has an incomplete dependency environment: {venv}")

    prepare_venv(venv, requirements)
    if not slot.exists():
        (staged_slot / marker).write_text(manifest["sha256"])
        (staged_slot / ".venv").symlink_to(venv_link, target_is_directory=True)
        staged_slot.rename(slot)
    if not current.is_symlink():
        link = stage / "current"
        link.symlink_to(Path("releases") / tag, target_is_directory=True)
        link.replace(current)


def service_example(service, root):
    entry = str(root / "current/start.sh")
    data = str(root / "data")
    env = f"PERSONAL_AGENT_HOME={data}"
    if service == "systemd":
        env_arg = json.dumps(env.replace("%", "%%"), ensure_ascii=False)
        exec_arg = json.dumps(entry.replace("%", "%%").replace("$", "$$"), ensure_ascii=False)
        print(f"""# Web updates are read-only by default under systemd: the default KillMode
# stops update subprocesses during a service restart. From a terminal outside
# the unit, enter the current release, set PERSONAL_AGENT_HOME as below and run
# .venv/bin/python -m backend.ops.updater apply
[Unit]
Description=Neko Agent

[Service]
Environment={env_arg}
Environment=NEKO_RESTART_MODE=supervised
ExecStart={exec_arg}
Restart=always
RestartSec=2

[Install]
WantedBy=default.target""")
    elif service == "launchd":
        print(plistlib.dumps({
            "Label": "neko-agent",
            "ProgramArguments": [entry],
            "EnvironmentVariables": {"PERSONAL_AGENT_HOME": data, "NEKO_RESTART_MODE": "supervised"},
            "KeepAlive": True,
            "AbandonProcessGroup": True,
        }).decode().rstrip())
    elif service == "runit":
        print(f"#!/bin/sh\nexport {shlex.quote(env)} NEKO_RESTART_MODE=supervised\nexec {shlex.quote(entry)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="stable Release version (e.g. v1.2.3); default: latest")
    parser.add_argument("--install-dir", type=Path, default=Path(
        os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    ) / "neko-agent")
    parser.add_argument("--repo", default=DEFAULT_REPO, metavar="OWNER/REPO", help="trusted GitHub Release repository")
    parser.add_argument("--archive", type=Path, help="local tarball beside SHA256SUMS.txt and release-manifest.json")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without downloading or writing files")
    parser.add_argument("--service", choices=("systemd", "launchd", "runit"), help="print a service example")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.exit(1, "Neko install requires Python 3.11 or newer with venv and pip.\n")
    tag = None
    if args.version is not None:
        tag = "v" + args.version.removeprefix("v")
        if not TAG.fullmatch(tag):
            parser.error("--version must use X.Y.Z or vX.Y.Z")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo must use OWNER/REPO")
    root = args.install_dir.expanduser().resolve()
    releases_url = f"https://github.com/{args.repo}/releases"
    asset_dir = f"{releases_url}/download/{tag}" if tag else f"{releases_url}/latest/download"
    manifest_url = f"{asset_dir}/release-manifest.json"
    launch = shlex.join(["env", f"PERSONAL_AGENT_HOME={root / 'data'}", str(root / "current/start.sh")])
    if args.dry_run:
        print(f"Source: {args.archive or manifest_url}\nInstall directory: {root}\nStart: {launch}")
        service_example(args.service, root)
        return

    import fcntl

    os.umask(0o077)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / ".install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock, tempfile.TemporaryDirectory(prefix=".install-", dir=root) as temp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage = Path(temp)
        if args.archive:
            manifest_path = args.archive.with_name("release-manifest.json")
        else:
            manifest_path = stage / "release-manifest.json"
            download(manifest_url, manifest_path, 64 * 1024)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        tag, filename = validate_manifest(manifest, tag, None if args.archive else releases_url)
        archive = stage / filename
        if args.archive:
            checksums = args.archive.with_name("SHA256SUMS.txt")
            with args.archive.open("rb") as source, archive.open("wb") as output:
                remaining = manifest["artifact"]["size"] + 1
                while remaining and (chunk := source.read(min(remaining, 1024 * 1024))):
                    output.write(chunk)
                    remaining -= len(chunk)
        else:
            checksums = stage / "SHA256SUMS.txt"
            download(f"{releases_url}/download/{tag}/SHA256SUMS.txt", checksums, 64 * 1024)
            download(manifest["artifact"]["url"], archive, MAX_DOWNLOAD)
        expected_line = f"{manifest['sha256']}  {filename}"
        if checksums.read_text(encoding="ascii").splitlines().count(expected_line) != 1:
            raise ValueError("SHA256SUMS.txt disagrees with the Release manifest")
        if archive.stat().st_size != manifest["artifact"]["size"] or digest(archive) != manifest["sha256"]:
            raise ValueError("Release archive size or SHA-256 verification failed")
        install(root, archive, manifest, tag, stage)

    print(f"Installed Neko {tag}.\nStart: {launch}")
    service_example(args.service, root)


try:
    main()
except BlockingIOError:
    sys.exit("Neko install failed: another installer holds the installation lock")
except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
    sys.exit(f"Neko install failed: {exc}")
PY
