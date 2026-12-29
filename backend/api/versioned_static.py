import os
import re

from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

HASHED_ASSET = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9.]+")
HTML_CSP = (
    "img-src 'self' blob: data:; font-src 'self' blob: data:; "
    "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self';"
)
INTERNAL_NAMES = {".neko-venv", ".neko-release-meta.json"}


class VersionedStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        # Starlette normalizes request paths to the host's directory separator.
        path = path.replace(os.sep, "/")
        if any(os.path.normcase(part) in INTERNAL_NAMES for part in path.split("/")):
            raise HTTPException(404)
        response = await super().get_response(path, scope)
        if response.status_code in {200, 206, 304}:
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable" if HASHED_ASSET.fullmatch(path)
                else "no-cache, must-revalidate"
            )
            if path in {".", "index.html"}:
                response.headers["Content-Security-Policy"] = HTML_CSP
        return response
