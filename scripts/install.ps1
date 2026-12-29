#Requires -Version 5.1
<#
.SYNOPSIS
    Install a verified Neko Release on Windows (equivalent to scripts/install.sh).
#>
[CmdletBinding()]
param(
    [string]$Version,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'neko-agent'),
    [string]$Repo = 'Browallia/neko-agent',
    [string]$Archive,
    [switch]$DryRun,
    [ValidateSet('', 'winsw', 'nssm')]
    [string]$Service = ''
)

$ErrorActionPreference = 'Stop'

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    $pythonCmd = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $pythonCmd) {
    [Console]::Error.WriteLine('Neko install requires Python 3.11 or newer with venv and pip.')
    exit 1
}

$pyArgs = @()
if ($Version) { $pyArgs += @('--version', $Version) }
if ($InstallDir) { $pyArgs += @('--install-dir', $InstallDir) }
if ($Repo) { $pyArgs += @('--repo', $Repo) }
if ($Archive) { $pyArgs += @('--archive', $Archive) }
if ($DryRun) { $pyArgs += '--dry-run' }
if ($Service) { $pyArgs += @('--service', $Service) }

$script = @'
import argparse
import contextlib
import hashlib
import json
import os
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path, PurePosixPath

TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DEFAULT_REPO = "Browallia/neko-agent"
MAX_DOWNLOAD = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url: str, path: Path, limit: int) -> None:
    if not url.startswith("https://"):
        raise ValueError("Release downloads require HTTPS")
    req = urllib.request.Request(url, headers={"User-Agent": "Neko-Windows-Installer"})
    with urllib.request.urlopen(req, timeout=180) as resp, path.open("wb") as out:
        total = 0
        while chunk := resp.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise ValueError("downloaded Release exceeds size limit")
            out.write(chunk)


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
    expected_url = f"{releases_url}/download/{found}/{filename}" if releases_url else None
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
        or (expected_url is not None and url != expected_url)
    ):
        raise ValueError("invalid Release artifact URL, size or SHA-256")
    deps = manifest.get("deps_sha256", "")
    if not isinstance(deps, str) or not SHA256.fullmatch(deps):
        raise ValueError("manifest has an invalid dependency hash")
    minimum = manifest.get("min_python")
    if not isinstance(minimum, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", minimum):
        raise ValueError("manifest has an invalid minimum Python version")
    if sys.version_info[:2] < tuple(map(int, minimum.split("."))):
        raise ValueError(f"this Release requires Python {minimum} or newer")
    return found, filename


_WIN_RESERVED = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def _validate_archive_parts(raw_name: str) -> tuple[str, ...]:
    if not raw_name or "\\" in raw_name or ":" in raw_name or raw_name.startswith("/"):
        raise ValueError(f"unsafe archive member: {raw_name}")
    if any(ord(ch) < 32 for ch in raw_name):
        raise ValueError(f"unsafe archive member: {raw_name}")
    path = PurePosixPath(raw_name)
    parts = [part for part in path.parts if part not in ("", ".")]
    if path.is_absolute() or not parts:
        raise ValueError(f"unsafe archive member: {raw_name}")
    for part in parts:
        if part in (".", "..") or part.endswith((".", " ")):
            raise ValueError(f"unsafe archive member: {raw_name}")
        stem = part.split(".", 1)[0].lower()
        if stem in _WIN_RESERVED:
            raise ValueError(f"unsafe Windows reserved name in archive: {raw_name}")
    return tuple(parts)


def unpack(archive: Path, destination: Path) -> None:
    total = 0
    dest_root = destination.resolve()
    with tarfile.open(archive, mode="r:gz") as package:
        for count, member in enumerate(package, 1):
            if count > 10_000 or not (member.isdir() or member.isfile()) or member.size < 0:
                raise ValueError(f"unsafe archive member: {member.name}")
            parts = _validate_archive_parts(member.name)
            target = dest_root.joinpath(*parts)
            # Verify confinement before creating any directory or file.
            resolved_parent = target.parent.resolve()
            if not resolved_parent.is_relative_to(dest_root):
                raise ValueError(f"archive member escapes destination: {member.name}")
            if not (resolved_parent / target.name).is_relative_to(dest_root):
                raise ValueError(f"archive member escapes destination: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > MAX_EXPANDED:
                raise ValueError("unpacked Release exceeds size limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.parent.is_symlink():
                raise ValueError(f"symlink rejected during extraction: {member.name}")
            with package.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)


def _create_junction(link: Path, target: Path) -> None:
    """Create an NTFS directory junction safely via PowerShell env vars (no cmd.exe metacharacter parsing)."""
    env = {**os.environ, "NEKO_J_LINK": str(link), "NEKO_J_TARGET": str(target)}
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "New-Item -ItemType Junction -Path $env:NEKO_J_LINK -Target $env:NEKO_J_TARGET | Out-Null",
        ],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _remove_dir_or_junction(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        os.rmdir(path)  # Safely removes NTFS junctions without recursing into target
    except OSError:
        shutil.rmtree(path)


def _switch_junction_safely(link: Path, target: Path) -> None:
    """Backup-and-swap directory junction with automatic rollback on failure."""
    backup = link.with_name(f".{link.name}.prev")
    if backup.exists() or backup.is_symlink():
        _remove_dir_or_junction(backup)
    had_existing = link.exists() or link.is_symlink()
    if had_existing:
        link.rename(backup)
    try:
        _create_junction(link, target)
    except BaseException:
        if had_existing and (backup.exists() or backup.is_symlink()):
            with contextlib.suppress(OSError):
                backup.rename(link)
        raise
    if had_existing:
        _remove_dir_or_junction(backup)


def prepare_venv(path: Path, requirements: Path) -> None:
    ready = path / ".neko-ready"
    python = path / "Scripts" / "python.exe"
    if path.exists():
        if not ready.is_file() or not python.is_file():
            raise ValueError(f"unusable dependency environment: {path}")
        return
    try:
        subprocess.run([sys.executable, "-m", "venv", str(path)], check=True)
        subprocess.run([str(python), "-I", "-m", "pip", "--version"], check=True)
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
        subprocess.run([str(python), "-m", "pip", "check"], check=True)
        ready.touch()
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def service_example(service: str, root: Path) -> None:
    python = root / "current" / ".venv" / "Scripts" / "python.exe"
    workdir = root / "current"
    data = root / "data"
    if service == "winsw":
        print(f"""<service>
  <id>neko-agent</id>
  <name>Neko Agent</name>
  <description>Neko Personal Agent local service</description>
  <executable>{python}</executable>
  <arguments>-m backend.ops.server_runner --host 0.0.0.0 --port 8000</arguments>
  <workingdirectory>{workdir}</workingdirectory>
  <env name="PERSONAL_AGENT_HOME" value="{data}" />
  <env name="NEKO_RESTART_MODE" value="standalone" />
  <env name="NEKO_NO_BANNER" value="1" />
  <onfailure action="restart" delay="3 sec" />
  <log mode="roll-by-size"><sizeThreshold>10240</sizeThreshold><keepFiles>5</keepFiles></log>
</service>""")
    elif service == "nssm":
        print(
            f'nssm install neko-agent "{python}" -m backend.ops.server_runner --host 0.0.0.0 --port 8000\n'
            f'nssm set neko-agent AppDirectory "{workdir}"\n'
            f'nssm set neko-agent AppEnvironmentExtra "PERSONAL_AGENT_HOME={data}" "NEKO_RESTART_MODE=supervised" "NEKO_NO_BANNER=1"\n'
            f'nssm start neko-agent'
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version")
    parser.add_argument("--install-dir", type=Path, required=True)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--service", choices=("winsw", "nssm"))
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.exit(1, "Neko install requires Python 3.11 or newer.\n")
    tag = None
    if args.version is not None:
        tag = "v" + args.version.removeprefix("v")
        if not TAG.fullmatch(tag):
            parser.error("--version must use X.Y.Z or vX.Y.Z")
    root = args.install_dir.expanduser().resolve()
    releases_url = f"https://github.com/{args.repo}/releases"
    asset_dir = f"{releases_url}/download/{tag}" if tag else f"{releases_url}/latest/download"
    manifest_url = f"{asset_dir}/release-manifest.json"
    launch = f'$env:PERSONAL_AGENT_HOME="{root / "data"}"; & "{root / "current" / "start.ps1"}"'
    if args.dry_run:
        print(f"Source: {args.archive or manifest_url}\nInstall directory: {root}\nStart: {launch}")
        if args.service:
            service_example(args.service, root)
        return
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=root) as temp:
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
            shutil.copyfile(args.archive, archive)
        else:
            checksums = stage / "SHA256SUMS.txt"
            download(f"{releases_url}/download/{tag}/SHA256SUMS.txt", checksums, 64 * 1024)
            download(manifest["artifact"]["url"], archive, MAX_DOWNLOAD)
        expected_line = f"{manifest['sha256']}  {filename}"
        if checksums.read_text(encoding="ascii").splitlines().count(expected_line) != 1:
            raise ValueError("SHA256SUMS.txt disagrees with the Release manifest")
        if archive.stat().st_size != manifest["artifact"]["size"] or digest(archive) != manifest["sha256"]:
            raise ValueError("Release archive size or SHA-256 verification failed")
        slot = root / "releases" / tag
        slot.parent.mkdir(parents=True, exist_ok=True)
        staged = stage / tag
        staged.mkdir()
        unpack(archive, staged)
        if not (staged / "start.ps1").is_file():
            raise ValueError("Release archive is missing Windows launch script start.ps1")
        requirements = staged / "requirements.txt"
        venv = root / "venvs" / manifest["deps_sha256"]
        venv.parent.mkdir(parents=True, exist_ok=True)
        prepare_venv(venv, requirements)
        if not slot.exists():
            staged.rename(slot)
        slot_venv = slot / ".venv"
        _switch_junction_safely(slot_venv, venv)
        current = root / "current"
        _switch_junction_safely(current, slot)
        if not (current / "start.ps1").is_file() or not (current / ".venv" / "Scripts" / "python.exe").is_file():
            raise ValueError("Installed Release verification failed: missing start.ps1 or .venv python")
    print(f"Installed Neko {tag}.\nStart: {launch}")
    if args.service:
        service_example(args.service, root)


if __name__ == "__main__":
    main()
'@

$script | & $pythonCmd.Source - @pyArgs
exit $LASTEXITCODE
