"""Application version and build metadata shared by source and Release installs."""

import hashlib
import json
import re
from pathlib import Path

VERSION = "1.7.0"
DB_SCHEMA_VERSION = 4
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read_release_metadata(root: Path = PROJECT_ROOT) -> dict:
    try:
        metadata = json.loads((root / "RELEASE_META.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(metadata, dict) and metadata.get("version") == VERSION:
        return metadata
    return {}


def build_id(root: Path = PROJECT_ROOT, *, disk: bool = False) -> str:
    if disk:
        try:
            index = (root / "frontend/dist/index.html").read_bytes()
        except OSError:
            pass
        else:
            if declared := _BUILD_META.search(index):
                return declared[1].decode()
    release_id = read_release_metadata(root).get("build_id")
    if not release_id:
        try:
            metadata = json.loads((root / "frontend/dist/.neko-release-meta.json").read_bytes())
            if metadata.get("version") == VERSION:
                release_id = metadata.get("build_id")
        except (OSError, ValueError, AttributeError):
            pass
    if isinstance(release_id, str) and release_id.strip():
        return release_id
    try:
        index = (root / "frontend/dist/index.html").read_bytes()
    except OSError:
        return f"{VERSION}+source"
    declared = _BUILD_META.search(index)
    if declared and declared[1].startswith(f"{VERSION}+".encode()):
        return declared[1].decode()
    return f"{VERSION}+{hashlib.sha256(index).hexdigest()[:12]}"


_BUILD_META = re.compile(rb'<meta name="neko-build-id" content="([0-9a-z.+-]+)"')
