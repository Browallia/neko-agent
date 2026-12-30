import hmac
import os
import re
import secrets

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

HASHED_ASSET = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9.]+")
HTML_CSP = (
    "img-src 'self' blob: data:; font-src 'self' blob: data:; "
    "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self';"
)
WORKBENCH_COOKIE = "neko_workbench"
_WORKBENCH_KEY = secrets.token_bytes(32)


def _workbench_cookie(host, nonce):
    signature = hmac.digest(_WORKBENCH_KEY, f"{host}/{nonce}".encode(), "sha256").hex()
    return f"{nonce}.{signature}"


def workbench_request(request):
    host = request.headers.get("host")
    if not host:
        return False
    cookie = request.cookies.get(WORKBENCH_COOKIE, "")
    nonce = cookie.partition(".")[0]
    return (request.headers.get("sec-fetch-site") == "same-origin"
            and request.headers.get("origin") == f"{request.url.scheme}://{request.url.netloc}"
            and secrets.compare_digest(cookie.encode(), _workbench_cookie(host, nonce).encode()))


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
                host = Headers(scope=scope).get("host")
                if host and scope.get("method") == "GET" and (b"sec-fetch-dest", b"document") in scope["headers"]:
                    proof = _workbench_cookie(host, secrets.token_urlsafe(24))
                    response.set_cookie(WORKBENCH_COOKIE, proof, path="/api/session-input/",
                                        httponly=True, samesite="strict", secure=scope.get("scheme") == "https")
                    response.headers["Cache-Control"] = "private, no-store"
        return response
