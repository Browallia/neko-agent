"""Safe tutorial paths and image formats for plugin package snapshots."""

from pathlib import PurePosixPath

from backend.plugins.manifest import safe_doc_path

MAX_DOC_BYTES = 256 * 1024
MAX_ASSET_BYTES = 1024 * 1024
MAX_ASSETS_BYTES = 6 * 1024 * 1024
ASSET_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def asset_type(path):
    if safe_doc_path(path) and path.startswith("docs/"):
        return ASSET_TYPES.get(PurePosixPath(path).suffix.lower())
    return None


def matches_magic(data, media_type):
    if media_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    return (
        media_type == "image/webp"
        and len(data) >= 16
        and data.startswith(b"RIFF")
        and data[8:12] == b"WEBP"
        and data[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
    )


def metadata(manifest, files):
    if "docs" in manifest:
        return {"title": "图文配置教程", **manifest["docs"]}
    if "README.md" in files:
        return {"entry": "README.md", "title": "图文配置教程"}
    return None
