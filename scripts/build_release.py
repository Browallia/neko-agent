"""Validate Release versions and package committed source and prebuilt frontend."""

import argparse
import hashlib
import io
import json
import re
import subprocess
import tarfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from backend.ops import release
from backend.version import DB_SCHEMA_VERSION, VERSION

ROOT = Path(__file__).resolve().parents[1]
RELEASE_PATHS = (
    "backend", "neko_plugin_sdk", "frontend/package.json", "requirements.txt", "start.sh",
    "start.ps1", "pyproject.toml", ".env.example", "CHANGELOG.md", "LICENSE", "README.md",
    "scripts/install.sh", "scripts/install.ps1",
    "scripts/windows/install-service.ps1", "scripts/windows/neko-agent.winsw.xml",
    "docs/plugin-sdk.md",
)


def changelog_heading(version):
    return rf"^## \[{re.escape(version)}\](?:[ \t]+[^\n]*)?$"


def extract_changelog_section(changelog: str, version: str) -> tuple[str, list[str], bool]:
    changelog = changelog.replace("\r\n", "\n")
    heading = re.search(changelog_heading(version), changelog, re.MULTILINE)
    if heading is None:
        raise ValueError(f"CHANGELOG.md is missing a release heading for {version}")
    section = re.split(r"^## ", changelog[heading.end():], maxsplit=1, flags=re.MULTILINE)[0].strip()
    items = []
    paragraph = []
    first_paragraph = []
    continuing = False
    fence = ""
    for line in section.splitlines():
        if match := re.match(r"^\s*(`{3,}|~{3,})(.*)$", line):
            marker, rest = match.groups()
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not rest.strip():
                fence = ""
            continuing = False
            first_paragraph = first_paragraph or paragraph
            paragraph = []
        elif fence:
            continue
        elif match := release.BULLET.match(line):
            items.append(line[match.end():])
            continuing = True
        elif continuing and line.startswith((" ", "\t")) and line.strip():
            items[-1] += " " + line.strip()
        else:
            continuing = False
            if not line.strip() or re.match(r"^ {0,3}#{1,6}\s", line):
                first_paragraph = first_paragraph or paragraph
                paragraph = []
            else:
                paragraph.append(line.strip())
    fallback = " ".join(first_paragraph or paragraph)
    highlights, truncated = release.sanitize_highlights(items or [fallback])
    return section, highlights, truncated


def check_versions(root, tag):
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", VERSION):
        raise ValueError(f"backend/version.py must declare a stable SemVer, got {VERSION!r}")
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    frontend = json.loads((root / "frontend/package.json").read_text())
    lockfile = json.loads((root / "frontend/package-lock.json").read_text())
    for name, actual in (
        ("pyproject.toml", project.get("version")),
        ("frontend/package.json", frontend.get("version")),
        ("frontend/package-lock.json", lockfile.get("version")),
        ("frontend/package-lock.json root package", lockfile["packages"][""].get("version")),
        ("tag", tag.removeprefix("v") if tag.startswith("v") else None),
    ):
        if actual != VERSION:
            raise ValueError(f"{name} {actual!r} does not match backend/version.py {VERSION}")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    if not re.search(changelog_heading(VERSION), changelog, re.MULTILINE):
        raise ValueError(f"CHANGELOG.md is missing a release heading for {VERSION}")
    minimum = re.fullmatch(r">=([0-9]+\.[0-9]+)", project.get("requires-python", ""))
    if minimum is None:
        raise ValueError("pyproject.toml requires-python must declare the minimum Python version")
    return minimum[1]


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, stdout=subprocess.PIPE,
    ).stdout


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def json_bytes(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def package_release(root, dist, output, tag, repo, *, auto_update_eligible=False):
    min_python = check_versions(root, tag)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo):
        raise ValueError("repository must be in OWNER/REPO format")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("commit tracked changes before building a Release")
    git_sha = git(root, "rev-parse", "HEAD").decode().strip()
    notes, highlights, truncated = extract_changelog_section(
        git(root, "show", f"{git_sha}:CHANGELOG.md").decode(), VERSION,
    )
    if dist.is_symlink() or not (dist / "index.html").is_file():
        raise ValueError("prebuilt frontend index.html is missing")
    public_prefix = "frontend/public/"
    public_paths = git(root, "ls-tree", "-r", "--name-only", "-z", git_sha, "--", public_prefix)
    public_files = {
        name.removeprefix(public_prefix)
        for name in public_paths.decode().split("\0")
        if name
    }
    # Include committed public assets and Vite's hashed output, never local extras.
    files = []
    for path in sorted(dist.rglob("*")):
        relative = path.relative_to(dist).as_posix()
        if (
            relative == "index.html"
            or relative in public_files
            or re.fullmatch(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9.]+", relative)
        ):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"frontend build contains a link or special file: {relative}")
            files.append((path, relative))
    if (dist / "assets").is_symlink():
        raise ValueError("frontend assets directory must not be a link")

    built_at = datetime.now(UTC).replace(microsecond=0)
    metadata = {
        "version": VERSION,
        "git_sha": git_sha,
        "build_id": f"{VERSION}+{git_sha[:12]}",
        "built_at": built_at.isoformat().replace("+00:00", "Z"),
        "deps_sha256": digest(root / "requirements.txt"),
        "db_schema_version": DB_SCHEMA_VERSION,
    }
    filename = f"neko-agent-{tag}.tar.gz"
    output.mkdir(parents=True, exist_ok=True)
    tarball = output / filename
    source_data = git(root, "archive", git_sha, "--", *RELEASE_PATHS)
    with (
        tarfile.open(fileobj=io.BytesIO(source_data)) as source,
        tarfile.open(tarball, "w:gz") as archive,
    ):
        for member in source:
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Release source contains a link or special file: {member.name}")
            archive.addfile(member, source.extractfile(member) if member.isfile() else None)
        for path, relative in files:
            archive.add(path, arcname=f"frontend/dist/{relative}", recursive=False)
        body = json_bytes(metadata)
        member = tarfile.TarInfo("RELEASE_META.json")
        member.size = len(body)
        member.mtime = int(built_at.timestamp())
        archive.addfile(member, io.BytesIO(body))

    base_url = f"https://github.com/{repo}/releases"
    sha256 = digest(tarball)
    url = f"{base_url}/download/{tag}/{filename}"
    manifest = {
        "schema_version": 1,
        "version": VERSION,
        "tag": tag,
        "channel": "stable",
        "published_at": metadata["built_at"],
        "min_python": min_python,
        "db_schema_version": DB_SCHEMA_VERSION,
        "auto_update_eligible": auto_update_eligible,
        "breaking": False,
        "deps_sha256": metadata["deps_sha256"],
        "tarball_url": url,
        "sha256": sha256,
        "artifact": {"url": url, "sha256": sha256, "size": tarball.stat().st_size},
        "highlights": highlights,
        "highlights_truncated": truncated,
        "release_notes_url": f"{base_url}/tag/{tag}",
    }
    (output / "SHA256SUMS.txt").write_text(f"{sha256}  {filename}\n", encoding="ascii", newline="\n")
    (output / "release-manifest.json").write_bytes(json_bytes(manifest))
    (output / "RELEASE_NOTES.md").write_text(notes + "\n" if notes else "", encoding="utf-8", newline="\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default=f"v{VERSION}")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="validate version declarations")
    action.add_argument("--build-info", action="store_true", help="validate versions and print the build ID")
    parser.add_argument("--dist", type=Path, default=ROOT / "frontend/dist")
    parser.add_argument("--output", type=Path, default=ROOT / "release")
    parser.add_argument("--repo", default="Browallia/neko-agent")
    parser.add_argument("--auto-update-eligible", action="store_true")
    args = parser.parse_args()
    try:
        if args.check or args.build_info:
            check_versions(ROOT, args.tag)
            if args.build_info:
                sha = git(ROOT, "rev-parse", "HEAD").decode().strip()[:12]
                print(f"{VERSION}+{sha}")
        else:
            package_release(
                ROOT, args.dist, args.output, args.tag, args.repo,
                auto_update_eligible=args.auto_update_eligible,
            )
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Release build failed: {exc}\n")


if __name__ == "__main__":
    main()
