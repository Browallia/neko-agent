"""Permissioned outbound HTTP. Separate from plugin HTTP ingress and not a sandbox."""

from __future__ import annotations

import asyncio
import codecs
import ipaddress
import math
import os
import re
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpcore
import httpx

from backend.core.public_network import is_public_address
from backend.plugins.manifest import canonical_dns_name, outbound_pattern
from backend.plugins.sdk import (
    PluginHttpConnectError,
    PluginHttpError,
    PluginHttpLimitError,
    PluginHttpPermissionError,
    PluginHttpResponse,
    PluginHttpSSRFError,
    PluginHttpStatusError,
    PluginHttpTimeoutError,
)

MIB = 1024 * 1024
BUFFER_LIMIT = 10 * MIB
STREAM_LIMIT = 16 * MIB
PRIVATE = tuple(
    map(
        ipaddress.ip_network,
        (
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "100.64.0.0/10",
            "fc00::/7",
        ),
    )
)
BLOCKED = tuple(
    map(
        ipaddress.ip_network,
        (
            "0.0.0.0/8",
            "169.254.0.0/16",
            "168.63.129.16/32",
            "fe80::/10",
            "fd00:ec2::254/128",
            "64:ff9b::/96",
            "64:ff9b:1::/48",
            "2001::/32",
            "2002::/16",
        ),
    )
)
METADATA_NAMES = {"metadata", "metadata.google.internal", "instance-data"}
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}
REDIRECTS = {301, 302, 303, 307, 308}
FORBIDDEN_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authorization",
    "transfer-encoding",
    "content-length",
    "upgrade",
    "te",
    "trailer",
    "expect",
}
HTTP_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", re.ASCII)
IP = ipaddress.IPv4Address | ipaddress.IPv6Address


def _ip(value: str) -> IP | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _unsafe_url_chars(value: str) -> bool:
    return any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)


def _url(value: str) -> httpx.URL:
    try:
        if (
            not isinstance(value, str)
            or len(value) > 4096
            or _unsafe_url_chars(value)
            or "#" in value
        ):
            raise ValueError
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.port == 0
            or "@" in parts.netloc
            or "%" in parts.netloc
            or parts.netloc.endswith(":")
        ):
            raise ValueError
        # Normalize terminal DNS dots and IP spellings before matching, pooling, and SNI.
        address = _ip(parts.hostname)
        host = (
            str(address) if address is not None else canonical_dns_name(parts.hostname)
        )
        if ("[" in parts.netloc or "]" in parts.netloc) and (
            address is None or address.version != 6
        ):
            raise ValueError
        if host in METADATA_NAMES:
            raise PluginHttpSSRFError("Metadata hosts are forbidden")
        return httpx.URL(value).copy_with(host=host)
    except (ValueError, httpx.InvalidURL):
        raise PluginHttpPermissionError("Invalid outbound HTTP URL") from None


def _classify(address: IP) -> str:
    # Reject mapped and transition addresses outright, including mapped loopback.
    if (
        getattr(address, "scope_id", None)
        or getattr(address, "ipv4_mapped", None)
        or address.is_multicast
        or address.is_unspecified
        or any(address in network for network in BLOCKED)
    ):
        raise PluginHttpSSRFError("Forbidden outbound network address")
    if address.is_loopback:
        return "loopback"
    if not address.is_reserved and any(address in network for network in PRIVATE):
        return "private"
    if is_public_address(str(address)):
        return "public"
    raise PluginHttpSSRFError("Forbidden outbound network address")


@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    tier: str
    addresses: tuple[str, ...]


_PIN: ContextVar[_Target] = ContextVar("plugin_http_dns_pin")


class _VerifiedNetworkBackend(httpcore.AnyIOBackend):
    """Dial only the numeric addresses checked for this hop; httpcore keeps origin/SNI."""

    async def connect_tcp(
        self,
        host,
        port,
        timeout=None,  # noqa: ASYNC109 - httpcore backend interface
        local_address=None,
        socket_options=None,
    ):
        pin = _PIN.get(None)
        if pin is None or (host, port) != (pin.host, pin.port):
            raise PluginHttpSSRFError("Unverified outbound socket destination")
        try:
            async with asyncio.timeout(timeout):
                for address in pin.addresses:
                    try:
                        return await super().connect_tcp(
                            address, port, None, local_address, socket_options
                        )
                    except httpcore.ConnectError:
                        continue
        except TimeoutError:
            raise httpcore.ConnectTimeout() from None
        raise httpcore.ConnectError()

    async def connect_unix_socket(self, *args, **kwargs):
        raise PluginHttpPermissionError("Unix sockets are not supported")


class _ProxyStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream, target, proxy_tls):
        self._stream = stream
        self._target = target
        self._proxy_tls = proxy_tls

    async def read(self, max_bytes, timeout=None):  # noqa: ASYNC109
        return await self._stream.read(max_bytes, timeout)

    async def write(self, buffer, timeout=None):  # noqa: ASYNC109
        await self._stream.write(buffer, timeout)

    async def aclose(self):
        await self._stream.aclose()

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # noqa: ASYNC109
        # httpcore uses the CONNECT authority as SNI. Replace it only for the
        # TLS layer *inside* the tunnel, not for TLS to an HTTPS proxy.
        server_hostname = server_hostname if self._proxy_tls else self._target
        stream = await self._stream.start_tls(ssl_context, server_hostname, timeout)
        return _ProxyStream(stream, self._target, False)


class _ProxyBackend(httpcore.AnyIOBackend):
    def __init__(self, target, proxy_tls):
        self._target = target
        self._proxy_tls = proxy_tls

    async def connect_tcp(self, *args, **kwargs):
        stream = await super().connect_tcp(*args, **kwargs)
        return _ProxyStream(stream, self._target, self._proxy_tls)


async def _network_call(operation):
    # No raw upstream URL, proxy URI, headers, or response bytes in errors.
    try:
        return await operation
    except (httpcore.TimeoutException, httpx.TimeoutException, TimeoutError):
        error = PluginHttpTimeoutError("Outbound HTTP deadline exceeded")
    except (
        httpcore.ConnectError,
        httpcore.ProxyError,
        httpx.ConnectError,
        httpx.ProxyError,
        OSError,
    ):
        error = PluginHttpConnectError("Could not connect to outbound HTTP target")
    except (
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.UnsupportedProtocol,
        httpx.HTTPError,
    ):
        error = PluginHttpError("Outbound HTTP exchange failed")
    raise error


def _no_proxy(host: str, port: int, addresses: tuple[str, ...]) -> bool:
    for rule in (os.getenv("no_proxy") or os.getenv("NO_PROXY") or "").split(","):
        rule = rule.strip().lower()
        if rule == "*":
            return True
        if not rule:
            continue
        try:
            network = ipaddress.ip_network(rule, strict=False)
        except ValueError:
            pass
        else:
            if any(ipaddress.ip_address(address) in network for address in addresses):
                return True
            continue
        try:
            parts = urlsplit(rule if "://" in rule else "//" + rule)
            suffix = (parts.hostname or "").lstrip(".*").rstrip(".")
            if (
                suffix
                and parts.port in (None, port)
                and (host == suffix or host.endswith("." + suffix))
            ):
                return True
        except ValueError:
            continue
    return False


def _proxy_config(target: _Target):
    if _no_proxy(target.host, target.port, target.addresses):
        return None
    value = os.getenv("https_proxy") or os.getenv("HTTPS_PROXY")
    if not value:
        return None
    try:
        if _unsafe_url_chars(value):
            raise ValueError
        parts = urlsplit(value)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.port == 0
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError
        # Keep userinfo out of the URL passed to httpcore (and diagnostic
        # URLs). Credentials are for CONNECT only, not process-wide redaction.
        authority = parts.netloc.rsplit("@", 1)[-1]
        auth = (
            None
            if parts.username is None
            else (
                unquote(parts.username).encode("utf-8"),
                unquote(parts.password or "").encode("utf-8"),
            )
        )
        return _url(f"{parts.scheme}://{authority}"), auth
    except (ValueError, PluginHttpPermissionError):
        pass
    raise PluginHttpConnectError("Invalid host HTTPS proxy configuration")


def _headers(values):
    output = httpx.Headers()
    for name, value in (values or {}).items():
        if (
            not isinstance(name, str)
            or not HTTP_TOKEN.fullmatch(name)
            or name.lower() in FORBIDDEN_HEADERS
            or not isinstance(value, str)
            or any(ord(c) < 32 or ord(c) > 126 for c in value)
        ):
            raise PluginHttpPermissionError("Invalid outbound HTTP request header")
        output[name] = value
    # Compressed bodies can allocate arbitrarily large decoded chunks before a
    # limit check. Only accept identity; don't hand untrusted content to decoders.
    output["Accept-Encoding"] = "identity"
    return output


def _limits(timeout, connect_timeout, max_bytes, hard_limit, max_redirects):
    if (
        type(timeout) not in (float, int)
        or not math.isfinite(timeout)
        or not 0 < timeout <= 600
        or (
            connect_timeout is not None
            and (
                type(connect_timeout) not in (float, int)
                or not math.isfinite(connect_timeout)
                or not 0 < connect_timeout <= 600
            )
        )
    ):
        raise PluginHttpLimitError("Invalid outbound HTTP timeout")
    if type(max_bytes) is not int or not 0 <= max_bytes <= hard_limit:
        raise PluginHttpLimitError("Invalid outbound HTTP response byte limit")
    if type(max_redirects) is not int or not 0 <= max_redirects <= 5:
        raise PluginHttpLimitError("Invalid outbound HTTP redirect limit")


class _Stream:
    def __init__(self, status, headers, body, url, limit, method):
        self.status_code = status
        self.headers = headers
        self.url = str(url)
        self._body = body
        self._limit = limit
        self._consumed = False
        self._closed = False
        if method != "HEAD" and status not in {204, 304}:
            length = headers.get("content-length")
            if length is not None:
                if not re.fullmatch(r"[0-9]{1,19}", length) or int(length) > limit:
                    raise PluginHttpLimitError(
                        "Invalid or oversized outbound HTTP content length"
                    )
            if (
                headers.get("content-encoding", "identity").strip().lower()
                != "identity"
            ):
                raise PluginHttpError("Unsupported outbound HTTP content encoding")

    @property
    def is_success(self):
        return 200 <= self.status_code < 300

    def raise_for_status(self):
        if not self.is_success:
            raise PluginHttpStatusError(self.status_code)

    async def _read(self, limit, chunk_size):
        if self._consumed or self._closed:
            raise PluginHttpError("Outbound HTTP stream is no longer readable")
        self._consumed = True
        total = 0
        source = aiter(self._body)
        while not self._closed:
            chunk = await _network_call(anext(source, None))
            if chunk is None:
                break
            total += len(chunk)
            if total > limit:
                raise PluginHttpLimitError(
                    "Outbound HTTP response exceeds the byte limit"
                )
            for start in range(0, len(chunk), chunk_size):
                yield chunk[start : start + chunk_size]

    async def aiter_bytes(self, chunk_size=16384):
        if type(chunk_size) is not int or chunk_size < 1:
            raise PluginHttpLimitError("Invalid outbound HTTP chunk size")
        async for chunk in self._read(self._limit, chunk_size):
            yield chunk

    async def aiter_lines(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = []
        skip_lf = False
        async for chunk in self.aiter_bytes():
            text = decoder.decode(chunk)
            if skip_lf and text:
                text = text.removeprefix("\n")
                skip_lf = False
            lines = re.split(r"\r\n|\r|\n", text)
            for line in lines[:-1]:
                pending.append(line)
                yield "".join(pending)
                pending.clear()
            pending.append(lines[-1])
            if text.endswith("\r"):
                skip_lf = True
        pending.append(decoder.decode(b"", final=True))
        if any(pending):
            yield "".join(pending)

    async def aread(self, *, max_bytes=None):
        limit = self._limit if max_bytes is None else max_bytes
        if type(limit) is not int or limit < 0 or limit > self._limit:
            raise PluginHttpLimitError("Invalid outbound HTTP response byte limit")
        body = bytearray()
        async for chunk in self._read(limit, 16384):
            body.extend(chunk)
        return bytes(body)

    async def json(self, *, max_bytes=None):
        import json

        return json.loads(await self.aread(max_bytes=max_bytes))


class PluginHttpClient:
    """A lazy per-plugin HTTP port, with cookies and environment trust disabled."""

    def __init__(self, permissions, *, proxy_allowed=lambda: False, transport=None):
        self._permissions = frozenset(permissions)
        self._patterns = tuple(filter(None, map(outbound_pattern, self._permissions)))
        self._proxy_allowed = proxy_allowed
        self._transport = (
            transport  # Internal test seam; it cannot bypass destination checks.
        )
        self._pools = {}
        self._slots = asyncio.Semaphore(16)
        self._active = {}
        self._closed = False

    async def _target(self, url, allow_loopback, allow_private, connect_timeout):
        host = url.raw_host.decode("ascii")
        port = url.port or (443 if url.scheme == "https" else 80)
        loopback = (
            allow_loopback is True
            and "network:loopback" in self._permissions
            and host in LOOPBACK_NAMES
        )
        private = (
            host not in LOOPBACK_NAMES
            and allow_private is True
            and "network:private" in self._permissions
            and url.scheme == "https"
        )
        public = (
            host not in LOOPBACK_NAMES
            and url.scheme == "https"
            and any(
                pattern == "*"
                or pattern == host
                or (pattern.startswith("*.") and host.endswith(pattern[1:]))
                for pattern in self._patterns
            )
        )
        if not (loopback or private or public):
            raise PluginHttpPermissionError("Outbound HTTP target is not authorized")
        literal = _ip(host)
        if literal is not None:
            addresses = (literal,)
        else:

            async def lookup():
                async with asyncio.timeout(connect_timeout):
                    return await asyncio.get_running_loop().getaddrinfo(
                        host, port, type=socket.SOCK_STREAM
                    )

            rows = await _network_call(lookup())
            try:
                addresses = tuple(
                    dict.fromkeys(ipaddress.ip_address(row[4][0]) for row in rows)
                )
            except ValueError:
                raise PluginHttpSSRFError("Invalid outbound DNS answer") from None
        if not addresses:
            raise PluginHttpConnectError("No addresses for outbound HTTP target")
        tiers = {_classify(address) for address in addresses}
        if len(tiers) != 1:
            raise PluginHttpSSRFError("Mixed network tiers in outbound DNS answer")
        tier = tiers.pop()
        if not {"public": public, "private": private, "loopback": loopback}[tier]:
            raise PluginHttpSSRFError("Outbound HTTP network tier is not authorized")
        return _Target(
            host,
            port,
            tier,
            tuple(str(a) for a in sorted(addresses, key=lambda a: a.version)),
        )

    @asynccontextmanager
    async def _exchange(self, request, target, proxy):
        if self._transport is not None:
            response = await _network_call(
                self._transport.handle_async_request(request)
            )
            try:

                async def body():
                    if response.is_stream_consumed:
                        yield response.content
                    else:
                        async for chunk in response.aiter_raw():
                            yield chunk

                yield response.status_code, response.headers, body()
            finally:
                await response.aclose()
            return

        host = request.url.raw_host
        if proxy:
            proxy_url, auth = proxy
            # CONNECT by *numeric IP* so the proxy cannot re-resolve the origin.
            # A fresh tunnel per hop keeps same-IP HTTPS origins isolated.
            address = target.addresses[0]
            host = (f"[{address}]" if ":" in address else address).encode("ascii")
            pool = httpcore.AsyncHTTPProxy(
                str(proxy_url),
                proxy_auth=auth,
                ssl_context=ssl.create_default_context(),
                network_backend=_ProxyBackend(target.host, proxy_url.scheme == "https"),
                max_connections=1,
                max_keepalive_connections=0,
            )
        else:
            if target.tier not in self._pools:
                self._pools[target.tier] = httpcore.AsyncConnectionPool(
                    ssl_context=ssl.create_default_context(),
                    network_backend=_VerifiedNetworkBackend(),
                    max_connections=16,
                    max_keepalive_connections=2 if target.tier == "public" else 1,
                    keepalive_expiry=15.0,
                )
            pool = self._pools[target.tier]
        response = None
        try:
            pin = _PIN.set(target)
            try:
                core_request = httpcore.Request(
                    request.method,
                    httpcore.URL(
                        scheme=request.url.raw_scheme,
                        host=host,
                        port=request.url.port,
                        target=request.url.raw_path,
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions=request.extensions,
                )
                response = await _network_call(pool.handle_async_request(core_request))
            finally:
                _PIN.reset(pin)
            yield (
                response.status,
                httpx.Headers(response.headers),
                response.aiter_stream(),
            )
        finally:
            try:
                if response is not None:
                    await response.aclose()
            finally:
                if proxy:
                    await pool.aclose()

    @asynccontextmanager
    async def stream(
        self,
        method,
        url,
        *,
        params=None,
        headers=None,
        content=None,
        json=None,
        timeout=30.0,  # noqa: ASYNC109 - wall-clock deadline covers the body
        connect_timeout=None,
        max_response_bytes=STREAM_LIMIT,
        follow_redirects=False,
        max_redirects=5,
        allow_loopback=False,
        allow_private=False,
        allow_env_proxy=False,
    ) -> AsyncIterator[_Stream]:
        _limits(
            timeout, connect_timeout, max_response_bytes, STREAM_LIMIT, max_redirects
        )
        if (
            not isinstance(method, str)
            or not HTTP_TOKEN.fullmatch(method)
            or method.upper() in {"CONNECT", "TRACE", "TRACK"}
        ):
            raise PluginHttpPermissionError("Invalid outbound HTTP method")
        method = method.upper()
        if content is not None and (
            not isinstance(content, (bytes, str)) or json is not None
        ):
            raise PluginHttpError("Invalid outbound HTTP request body")
        url = _url(url)
        if params is not None:
            try:
                url = url.copy_merge_params(params)
            except (ValueError, TypeError, httpx.InvalidURL):
                raise PluginHttpError("Invalid outbound HTTP parameters") from None
        headers = _headers(headers)
        task = asyncio.current_task()
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline, self._slots:
                if self._closed:
                    raise PluginHttpError("Outbound HTTP port is closed")
                self._active[task] = self._active.get(task, 0) + 1
                try:
                    initial_tier = None
                    for hop in range(max_redirects + 1):
                        target = await self._target(
                            url, allow_loopback, allow_private, connect_timeout
                        )
                        if hop == 0:
                            initial_tier = target.tier
                        elif target.tier != initial_tier:
                            raise PluginHttpSSRFError(
                                "Outbound HTTP redirect crosses the initial network tier"
                            )
                        proxy = (
                            _proxy_config(target)
                            if target.tier == "public"
                            and allow_env_proxy is True
                            and self._proxy_allowed()
                            else None
                        )
                        try:
                            request = httpx.Request(
                                method,
                                url,
                                headers=headers,
                                content=content,
                                json=json,
                                extensions={
                                    "timeout": {"connect": connect_timeout or timeout}
                                },
                            )
                        except (ValueError, TypeError, httpx.HTTPError):
                            raise PluginHttpError(
                                "Invalid outbound HTTP request"
                            ) from None
                        async with self._exchange(request, target, proxy) as (
                            status,
                            reply_headers,
                            body,
                        ):
                            location = reply_headers.get("location")
                            if not (
                                follow_redirects and status in REDIRECTS and location
                            ):
                                if status == 101:
                                    raise PluginHttpError(
                                        "Outbound HTTP upgrades are not supported"
                                    )
                                response = _Stream(
                                    status,
                                    reply_headers,
                                    body,
                                    url,
                                    max_response_bytes,
                                    method,
                                )
                                try:
                                    yield response
                                finally:
                                    response._closed = True
                                return
                            if proxy is not None:
                                raise PluginHttpPermissionError(
                                    "Outbound HTTP redirects through the host proxy are not supported"
                                )
                            if hop == max_redirects:
                                raise PluginHttpLimitError(
                                    "Too many outbound HTTP redirects"
                                )
                            # urljoin can silently strip invalid characters; check the raw field first.
                            if _unsafe_url_chars(location) or "#" in location:
                                raise PluginHttpPermissionError(
                                    "Invalid outbound HTTP redirect"
                                )
                            next_url = _url(urljoin(str(url), location))
                            if url.scheme == "https" and next_url.scheme != "https":
                                raise PluginHttpSSRFError(
                                    "Outbound HTTP redirect downgrades HTTPS"
                                )
                            if (status in {301, 302} and method == "POST") or (
                                status == 303 and method != "HEAD"
                            ):
                                method, content, json = "GET", None, None
                                headers.pop("content-type", None)
                            if (url.scheme, url.raw_host, url.port) != (
                                next_url.scheme,
                                next_url.raw_host,
                                next_url.port,
                            ):
                                # Do not forward custom credentials or replay a body to another origin.
                                if content or json is not None:
                                    raise PluginHttpPermissionError(
                                        "Cross-origin HTTP redirect cannot replay a body"
                                    )
                                headers = _headers(None)
                            url = next_url
                finally:
                    self._active[task] -= 1
                    if not self._active[task]:
                        del self._active[task]
        except TimeoutError:
            if not deadline.expired():
                raise
            raise PluginHttpTimeoutError("Outbound HTTP deadline exceeded") from None

    async def request(
        self,
        method,
        url,
        *,
        timeout=15.0,  # noqa: ASYNC109 - stream enforces the deadline
        max_response_bytes=2 * MIB,
        **kwargs,
    ) -> PluginHttpResponse:
        if (
            type(max_response_bytes) is not int
            or not 0 <= max_response_bytes <= BUFFER_LIMIT
        ):
            raise PluginHttpLimitError("Invalid outbound HTTP buffer limit")
        async with self.stream(
            method,
            url,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            **kwargs,
        ) as response:
            return PluginHttpResponse(
                response.status_code,
                response.headers,
                await response.aread(),
                response.url,
            )

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def head(self, url, **kwargs):
        return await self.request("HEAD", url, **kwargs)

    async def aclose(self):
        self._closed = True
        for task in tuple(self._active):
            if task is not asyncio.current_task():
                task.cancel()
        pools, self._pools = self._pools, {}
        await asyncio.gather(*(pool.aclose() for pool in pools.values()))
        if self._transport is not None:
            await self._transport.aclose()
