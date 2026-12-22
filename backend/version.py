"""Application version and build metadata shared by source and Release installs."""

import hashlib
import json
import re
from pathlib import Path

VERSION = "0.9.4"
DB_SCHEMA_VERSION = 1
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read_release_metadata(root: Path = PROJECT_ROOT) -> dict:
    try:
        metadata = json.loads((root / "RELEASE_META.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(metadata, dict) and metadata.get("version") == VERSION:
        return metadata
    return {}


def build_id(root: Path = PROJECT_ROOT) -> str:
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
    declared = re.search(rb'<meta name="neko-build-id" content="([0-9a-z.+-]+)"', index)
    if declared and declared[1].startswith(f"{VERSION}+".encode()):
        return declared[1].decode()
    return f"{VERSION}+{hashlib.sha256(index).hexdigest()[:12]}"
