"""Application version and build metadata shared by source and Release installs."""

import hashlib
import json
from pathlib import Path

VERSION = "0.9.0"
# Release metadata baseline. SQLite user_version tracking starts in a later phase.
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
    if isinstance(release_id, str) and release_id.strip():
        return release_id
    try:
        with (root / "frontend/dist/index.html").open("rb") as index:
            digest = hashlib.file_digest(index, "sha256").hexdigest()
    except OSError:
        return f"{VERSION}+source"
    return f"{VERSION}+{digest[:12]}"
