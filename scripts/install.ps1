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
    [string]$Service = '',
    [string]$ServiceUser = ''
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'

function Find-InstallPython {
    foreach ($name in 'py.exe', 'python.exe') {
        $launcherArgs = @()
        if ($name -eq 'py.exe') { $launcherArgs += '-3' }
        foreach ($candidate in (Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
            # Do not activate a Microsoft Store app execution alias.
            if ($candidate.Source -match '\\WindowsApps\\(?:py|python)\.exe$') { continue }
            try {
                $probe = & $candidate.Source @launcherArgs -I -c 'import json, sys; sys.exit(1) if sys.version_info < (3, 11) else print(json.dumps(sys.executable))' 2>$null
                if ($LASTEXITCODE -ne 0) { continue }
                $exe = $probe | ConvertFrom-Json
                if ($exe -is [string] -and [IO.Path]::IsPathRooted($exe) -and [IO.Path]::GetExtension($exe) -eq '.exe' -and
                    $exe -notmatch '\\WindowsApps\\python\.exe$' -and
                    (Test-Path -LiteralPath $exe -PathType Leaf)) { return $exe }
            } catch { continue }
        }
    }
}
$pythonExe = Find-InstallPython
if (-not $pythonExe) {
    [Console]::Error.WriteLine('Neko install requires Python 3.11 or newer with venv and pip.')
    exit 1
}

$pyArgs = @()
if ($Version) { $pyArgs += @('--version', $Version) }
if ($InstallDir) { $pyArgs += @('--install-dir', $InstallDir) }
if ($Repo) { $pyArgs += @('--repo', $Repo) }
if ($Archive) { $pyArgs += @('--archive', $Archive) }
if ($DryRun) { $pyArgs += '--dry-run' }
if ($Service) {
    if ([string]::IsNullOrWhiteSpace($ServiceUser) -or $ServiceUser -match '(^|\\)(LocalSystem|SYSTEM)$' -or
        $ServiceUser -eq 'S-1-5-18') {
        throw 'WinSW and NSSM require -ServiceUser DOMAIN\User (the owner of the data directory), never LocalSystem.'
    }
    $sid = ([Security.Principal.NTAccount]$ServiceUser).Translate([Security.Principal.SecurityIdentifier]).Value
    if ($sid -eq 'S-1-5-18') { throw 'LocalSystem is not a supported service account.' }
    $pyArgs += @('--service', $Service.ToLowerInvariant(), '--service-user', $ServiceUser, '--service-sid', $sid)
}

$script = @'
import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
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
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


@contextlib.contextmanager
def install_lock(root: Path):
    import msvcrt

    with (root / ".install.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Another installer holds the installation lock") from exc
        try:
            yield
        finally:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _junction(path: Path) -> bool:
    try:
        return path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except FileNotFoundError:
        return False


def _usable(path: Path, link: Path) -> bool:
    if link.name == "current":
        if not (path / "start.ps1").is_file():
            return False
        path = path / ".venv"
    return (path / "Scripts" / "python.exe").is_file()


def _recover_junction(link: Path) -> None:
    backups = list(link.parent.glob(f".{link.name}.prev.*"))
    backups.append(link.with_name(f".{link.name}.prev"))  # Pre-lock installer.
    valid = [p for p in backups if _junction(p) and _usable(p, link)]
    if not valid:
        return
    if not _junction(link) or not _usable(link, link):
        if _junction(link):
            os.rmdir(link)
        latest = max(valid, key=lambda p: p.lstat().st_mtime_ns)
        latest.rename(link)
        valid.remove(latest)
    if not _junction(link) or not _usable(link, link):
        raise ValueError(f"Could not restore a valid installation at {link}")
    for old in valid:
        os.rmdir(old)


def recover_install(root: Path) -> None:
    for slot in (root / "releases").glob("v*"):
        if TAG.fullmatch(slot.name) and slot.is_dir() and not _junction(slot) and not slot.is_symlink():
            _recover_junction(slot / ".venv")
    _recover_junction(root / "current")


def _switch_junction_safely(link: Path, target: Path) -> None:
    """Prepare and verify the new link before touching the live entry."""
    if not _usable(target, link):
        raise ValueError(f"Incomplete installation target: {target}")
    had_existing = _junction(link)
    if os.path.lexists(link) and not had_existing:
        raise ValueError(f"Refusing to replace a non-junction: {link}")
    resolved = target.resolve(strict=True)
    if had_existing and link.resolve() == resolved and _usable(link, link):
        return
    suffix = f"{os.getpid()}.{secrets.token_hex(8)}"
    candidate = link.with_name(f".{link.name}.next.{suffix}")
    backup = link.with_name(f".{link.name}.prev.{suffix}")
    _create_junction(candidate, resolved)
    try:
        if not _junction(candidate) or candidate.resolve() != resolved or not _usable(candidate, link):
            raise ValueError(f"Invalid candidate junction: {candidate}")
        if had_existing:
            link.rename(backup)
        try:
            candidate.rename(link)
            if not _junction(link) or link.resolve() != resolved or not _usable(link, link):
                raise ValueError(f"Installed Release verification failed: {link}")
        except BaseException:
            if _junction(link):
                os.rmdir(link)
            if had_existing:
                backup.rename(link)
            raise
        if had_existing:
            os.rmdir(backup)
    finally:
        if _junction(candidate):
            os.rmdir(candidate)


def _ordinary_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _venv_is_referenced(root: Path, target: Path) -> bool:
    releases = root / "releases"
    if os.path.lexists(releases) and not _ordinary_directory(releases):
        raise ValueError(f"Refusing to inspect a non-directory or reparse point: {releases}")
    slots = [slot for slot in releases.glob("v*") if TAG.fullmatch(slot.name)]
    slots += [root / "current", root / ".current.prev", *root.glob(".current.prev.*"),
              *root.glob(".current.next.*")]
    for slot in slots:
        if not (slot / "start.ps1").is_file():
            continue
        for link in (slot / ".venv", *slot.glob("..venv.prev*"), *slot.glob("..venv.next.*")):
            if os.path.lexists(link) and link.resolve() == target:
                return True
    return False


def venv_cache_key(deps_hash: str) -> str:
    interpreter = os.path.normcase(str(Path(sys.executable).resolve()))
    identity = json.dumps([deps_hash, interpreter, tuple(sys.version_info)])
    return hashlib.sha256(identity.encode()).hexdigest()


def _venv_runs(path: Path) -> bool:
    python = path / "Scripts" / "python.exe"
    if not _ordinary_directory(python.parent) or python.is_symlink() or not python.is_file():
        return False
    check = f"import sys; assert sys.prefix != sys.base_prefix and tuple(sys.version_info) == {tuple(sys.version_info)!r}"
    try:
        subprocess.run(
            [str(python), "-I", "-c", check], check=True, timeout=10,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def prepare_venv(path: Path, requirements: Path, *, quarantine: Path) -> Path:
    """Under the install lock, retire an unreferenced partial venv and rebuild in place."""
    if not _ordinary_directory(path.parent):
        raise ValueError(f"Invalid dependency cache directory: {path.parent}")
    while os.path.lexists(path):
        if not _ordinary_directory(path):
            raise ValueError(f"Refusing to replace a non-directory or reparse point: {path}")
        ready = path / ".neko-ready"
        if os.path.lexists(ready):
            if ready.is_symlink() or not ready.is_file():
                raise ValueError(f"unusable dependency environment: {path}")
            if _venv_runs(path):
                return path
        if _venv_is_referenced(path.parent.parent, path.resolve(strict=True)):
            if ready.is_file():
                # A published launcher lost its base Python. Stage a fresh
                # environment without touching the live junction until ready.
                path = path.with_name(hashlib.sha256((path.name + ":repair").encode()).hexdigest())
                continue
            raise ValueError(f"An installed Release still references this dependency environment: {path}")
        # Rename only the discarded tree. Windows venv scripts embed their
        # install path, so the replacement must be built at its final path.
        path.rename(quarantine / "interrupted-venv")
    python = path / "Scripts" / "python.exe"
    try:
        subprocess.run([sys.executable, "-m", "venv", str(path)], check=True)
        subprocess.run([str(python), "-I", "-m", "pip", "--version"], check=True)
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
        subprocess.run([str(python), "-m", "pip", "check"], check=True)
        (path / ".neko-ready").touch()
        return path
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def service_example(service: str, root: Path, user: str | None, sid: str | None) -> None:
    python = root / "current" / ".venv" / "Scripts" / "python.exe"
    workdir = root / "current"
    data = root / "data"
    if not user or not user.strip() or not sid or sid == "S-1-5-18" or re.search(
        r"(^|\\)(LocalSystem|SYSTEM|S-1-5-18)$", user.strip(), re.IGNORECASE,
    ):
        raise ValueError("WinSW and NSSM require an explicit non-System service account")
    if service == "winsw":
        xml = ET.Element("service")
        for key, text in {
            "id": "neko-agent", "name": "Neko Agent",
            "executable": str(python),
            "startarguments": "-m backend.ops.server_runner --host 0.0.0.0 --port 8000",
            "stopexecutable": str(python), "stoparguments": "-m backend.ops.server_ctl service-stop",
            "workingdirectory": str(workdir),
            "autoRefresh": "false",
            "securityDescriptor": f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;CCLCSWRPWPLORC;;;{sid})",
            "stoptimeout": "30 sec", "logpath": str(data / "logs"),
        }.items():
            ET.SubElement(xml, key).text = text
        for name, value in {
            "PERSONAL_AGENT_HOME": str(data), "PYTHONUTF8": "1", "NEKO_NO_BANNER": "1",
            "NEKO_SERVICE_MANAGER": "winsw",
            "NEKO_RESTART_CMD": r'"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" '
                                '-NoProfile -NonInteractive -Command "Restart-Service -Name neko-agent -ErrorAction Stop"',
        }.items():
            ET.SubElement(xml, "env", name=name, value=value)
        account = ET.SubElement(xml, "serviceaccount")
        ET.SubElement(account, "username").text = user
        account.append(ET.Comment("Remove the empty password element for WinSW 3 console prompting."))
        ET.SubElement(account, "password")
        ET.SubElement(account, "prompt").text = "console"
        ET.SubElement(account, "allowservicelogon").text = "true"
        ET.SubElement(xml, "onfailure", action="restart", delay="3 sec")
        ET.SubElement(xml, "log", mode="roll")
        ET.indent(xml)
        print(ET.tostring(xml, encoding="unicode"))
    elif service == "nssm":
        print(
            '# Preview only. Never use LocalSystem. Restrict installation write access to the service account and Administrators.\n'
            f'nssm install neko-agent "{python}" -m backend.ops.server_runner --host 0.0.0.0 --port 8000\n'
            'if ($LASTEXITCODE) { throw "NSSM installation failed." }\n'
            f'nssm set neko-agent ObjectName "{user}" "<REPLACE_WITH_SERVICE_PASSWORD>"\n'
            'if ($LASTEXITCODE) { throw "Account setup failed. Remove the incomplete service before reboot." }\n'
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
    parser.add_argument("--service-user")
    parser.add_argument("--service-sid")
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
            service_example(args.service, root, args.service_user, args.service_sid)
        return
    root.mkdir(parents=True, exist_ok=True)
    with install_lock(root), tempfile.TemporaryDirectory(prefix=".install-", dir=root) as temp:
        recover_install(root)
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
        if digest(requirements) != manifest["deps_sha256"]:
            raise ValueError("Release dependency hash mismatch")
        venv = root / "venvs" / venv_cache_key(manifest["deps_sha256"])
        venv.parent.mkdir(parents=True, exist_ok=True)
        venv = prepare_venv(venv, requirements, quarantine=stage)
        if not slot.exists():
            staged.rename(slot)
        slot_venv = slot / ".venv"
        _switch_junction_safely(slot_venv, venv)
        current = root / "current"
        _switch_junction_safely(current, slot)
    print(f"Installed Neko {tag}.\nStart: {launch}")
    if args.service:
        service_example(args.service, root, args.service_user, args.service_sid)


if __name__ == "__main__":
    main()
'@

$script | & $pythonExe -I -X utf8 - @pyArgs
exit $LASTEXITCODE
