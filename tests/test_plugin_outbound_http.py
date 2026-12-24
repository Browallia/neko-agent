import asyncio
import socket
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from backend.plugins import outbound_http as outbound
from backend.plugins import package_store, secrets
from neko_plugin_sdk import (
    PluginHttpConnectError,
    PluginHttpError,
    PluginHttpLimitError,
    PluginHttpPermissionError,
    PluginHttpSSRFError,
    PluginHttpStatusError,
    PluginHttpTimeoutError,
)


def resolve(monkeypatch, resolver):
    async def lookup(loop, host, port, *, type):
        assert type == socket.SOCK_STREAM
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 0, "", (ip, port))
            for ip in resolver(host, port)
        ]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)


def mock(
    handler=lambda _: httpx.Response(200, json={"ok": True}),
    permissions=("network:outbound",),
):
    return outbound.PluginHttpClient(
        permissions, transport=httpx.MockTransport(handler)
    )


def test_domain_authorization_and_url_syntax(monkeypatch):
    queried = []
    resolve(monkeypatch, lambda host, port: queried.append(host) or ("8.8.8.8",))

    async def run():
        port = mock(
            permissions=(
                "network:outbound:*.example.test",
                "network:outbound:Exact.TEST.",
                "network:outbound:xn--tda.test",
                "network:outbound:faß.test",
            )
        )
        for host in (
            "x.example.test",
            "x.Y.example.test.",
            "EXACT.TEST",
            "ü.test",
            "faß.test",
        ):
            assert (await port.get(f"https://{host}")).json() == {"ok": True}
        assert queried == [
            "x.example.test",
            "x.y.example.test",
            "exact.test",
            "xn--tda.test",
            "xn--fa-hia.test",
        ]
        for url in (
            "https://example.test",
            "https://evil-example.test",
            "https://example.test.evil.test",
            "https://fass.test",
            "http://exact.test",
            "https://user:pass@exact.test",
            "https://exact.test:0",
            "https://exact.test#",
            "https://exact.test\\@x.example.test",
            "https://exact.test/a b",
            "https://exact.test/a\x7f",
            "https://exact.test\n/a",
            "https://%65xact.test",
            "https://exact.test:",
            "file:///tmp/file",
            "https://[::1]garbage/",
        ):
            with pytest.raises(PluginHttpPermissionError):
                await port.get(url)
        assert len(queried) == 5  # No unauthorized URL reached the resolver.
        for name in (
            "Host",
            "Transfer-Encoding",
            "Content-Length",
            "Proxy-Authorization",
            "Upgrade",
        ):
            with pytest.raises(PluginHttpPermissionError):
                await port.get("https://exact.test", headers={name: "bad"})
        with pytest.raises(PluginHttpPermissionError):
            await port.request("CONNECT", "https://exact.test")
        await port.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "[::1]",
        "10.23.0.1",
        "192.168.0.1",
        "100.64.0.1",
        "[fd7a::1]",
        "169.254.169.254",
        "168.63.129.16",
        "[::ffff:127.0.0.1]",
        "[fd00:ec2::254]",
        "[64:ff9b::1]",
        "[2002::1]",
        "[2001::1]",
        "[fe80::1]",
        "[ff02::1]",
        "0.0.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "metadata",
        "metadata.google.internal",
        "instance-data",
    ],
)
def test_public_port_forbids_nonpublic_targets(host):
    async def run():
        port = mock(lambda _: pytest.fail("blocked address reached the transport"))
        with pytest.raises(PluginHttpPermissionError):
            await port.get(f"https://{host}", allow_loopback=True, allow_private=True)
        await port.aclose()

    asyncio.run(run())


def test_separate_loopback_private_permissions_and_mixed_dns(monkeypatch):
    answers = {
        "localhost": ("::1", "127.0.0.1"),
        "service.test": ("10.8.0.1", "100.64.0.2"),
        "mixed.test": ("8.8.8.8", "10.8.0.1"),
        "lookalike.test": ("127.0.0.1",),
    }
    resolve(monkeypatch, lambda host, _: answers[host])
    monkeypatch.setenv("HTTPS_PROXY", "http://unreachable.test:1")

    async def run():
        def never_proxy():
            pytest.fail("proxy policy consulted for local target")

        loopback = outbound.PluginHttpClient(
            ("network:loopback",),
            proxy_allowed=never_proxy,
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        )
        for url in ("http://localhost", "http://127.0.0.1", "https://[::1]"):
            assert (
                await loopback.get(url, allow_loopback=True, allow_env_proxy=True)
            ).is_success
        with pytest.raises(PluginHttpPermissionError):
            await loopback.get("http://localhost")
        with pytest.raises(PluginHttpPermissionError):
            await loopback.get("http://127.0.0.2", allow_loopback=True)
        with pytest.raises(PluginHttpPermissionError):
            await loopback.get("https://lookalike.test", allow_loopback=True)
        answers["localhost"] += ("8.8.8.8",)
        with pytest.raises(PluginHttpSSRFError):
            await loopback.get("https://localhost", allow_loopback=True)
        await loopback.aclose()
        private = outbound.PluginHttpClient(
            ("network:private",),
            proxy_allowed=never_proxy,
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        )
        for host in (
            "service.test",
            "100.64.0.1",
            "[fd7a:115c:a1e0::1]",
            "192.168.1.1",
        ):
            assert (
                await private.get(
                    f"https://{host}", allow_private=True, allow_env_proxy=True
                )
            ).is_success
        for url in (
            "http://service.test",
            "https://169.254.169.254",
            "https://[fe80::1]",
            "https://[fd00:ec2::254]",
            "https://[::ffff:10.0.0.1]",
            "https://8.8.8.8",
        ):
            with pytest.raises(PluginHttpPermissionError):
                await private.get(url, allow_private=True)
        with pytest.raises(PluginHttpPermissionError):
            await private.get("https://service.test")
        await private.aclose()
        both = mock(permissions=("network:private", "network:outbound:*"))
        with pytest.raises(PluginHttpSSRFError):
            await both.get("https://mixed.test", allow_private=True)
        await both.aclose()

    asyncio.run(run())


class Wire(httpcore.AsyncNetworkStream):
    """In-memory TCP peer. Exercise httpcore's actual HTTP/1.1 and CONNECT paths."""

    def __init__(self, *, connect_reply=None, reply=None):
        self.connect_reply = (
            connect_reply or b"HTTP/1.1 200 Connection established\r\n\r\n"
        )
        self.reply = reply or b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        self.sent = []
        self.sni = []
        self.closed = False

    async def read(self, max_bytes, timeout=None):  # noqa: ASYNC109
        if self.sent[-1].startswith(b"CONNECT "):
            return self.connect_reply
        return self.reply

    async def write(self, buffer, timeout=None):  # noqa: ASYNC109
        if buffer:
            self.sent.append(buffer)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # noqa: ASYNC109
        assert ssl_context.check_hostname and ssl_context.verify_mode
        self.sni.append(server_hostname)
        return self

    async def aclose(self):
        self.closed = True

    def get_extra_info(self, info):
        return False if info == "is_readable" else None


def patch_dial(monkeypatch, wire_factory=Wire):
    dials = []

    async def dial(self, host, port, *args, **kwargs):
        wire = wire_factory()
        dials.append((host, port, wire))
        return wire

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", dial)
    return dials


def test_dns_pins_numeric_connection_retains_host_sni_and_reuses_pool(monkeypatch):
    attempts = []
    dials = patch_dial(monkeypatch)
    resolve(
        monkeypatch,
        lambda host, port: (
            attempts.append((host, port)) or ("2001:4860::8888", "8.8.8.8")
        ),
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://ignored.test:4444")

    async def run():
        port = outbound.PluginHttpClient(
            ("network:outbound",), proxy_allowed=lambda: True
        )
        assert not port._pools
        for _ in range(2):
            assert (
                await port.get("https://Example.TEST./", params={"limit": 1})
            ).text == "ok"
        assert attempts == [("example.test", 443), ("example.test", 443)]
        assert len(dials) == 1
        host, port_number, wire = dials[0]
        assert (host, port_number, wire.sni) == ("8.8.8.8", 443, ["example.test"])
        assert all(b"Host: example.test\r\n" in frame for frame in wire.sent)
        assert b"GET /?limit=1 " in wire.sent[0]
        await port.aclose()
        assert wire.closed and not port._pools
        with pytest.raises(PluginHttpError, match="closed"):
            await port.get("https://example.test")

    asyncio.run(run())


@pytest.mark.parametrize(
    "answer,authority",
    [("8.8.8.8", b"8.8.8.8:443"), ("2001:4860::8888", b"[2001:4860::8888]:443")],
)
def test_proxy_dual_opt_in_pins_connect_and_keeps_tls_hostname(
    monkeypatch, tmp_path, answer, authority
):
    dials = patch_dial(monkeypatch)
    resolve(monkeypatch, lambda *_: (answer,))
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv(
        "HTTPS_PROXY", "https://proxy-user:proxy%2Bpassword@proxy.test:4444"
    )
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine origin.test login user password ambient-secret\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    async def run():
        allowed = False
        port = outbound.PluginHttpClient(
            ("network:outbound:*",), proxy_allowed=lambda: allowed
        )
        try:
            assert (
                await port.get("https://origin.test", allow_env_proxy=True)
            ).is_success
            assert dials[-1][:2] == (answer, 443)
            allowed = True
            assert (
                await port.get("https://origin.test", allow_env_proxy=True)
            ).is_success
            assert dials[-1][:2] == ("proxy.test", 4444)
            wire = dials[-1][2]
            assert wire.sent[0].startswith(b"CONNECT " + authority + b" HTTP/1.1\r\n")
            assert b"Proxy-Authorization: Basic " in wire.sent[0]
            assert b"Authorization:" not in wire.sent[1]
            assert b"Host: origin.test\r\n" in wire.sent[1]
            assert wire.sni == ["proxy.test", "origin.test"]
            monkeypatch.setenv("no_proxy", "origin.test:443")
            assert (
                await port.get("https://origin.test", allow_env_proxy=True)
            ).is_success
            assert len(dials) == 2 and b"Authorization:" not in dials[0][2].sent[-1]
        finally:
            await port.aclose()

    asyncio.run(run())


def test_pinned_connection_falls_back_to_next_verified_ip(monkeypatch):
    resolve(monkeypatch, lambda *_: ("2001:4860::8888", "8.8.8.8"))
    attempted = []
    wire = Wire()

    async def dial(self, host, port, *args, **kwargs):
        attempted.append((host, port))
        if host == "8.8.8.8":
            raise httpcore.ConnectError("unreachable")
        return wire

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", dial)

    async def run():
        port = outbound.PluginHttpClient(("network:outbound",))
        try:
            assert (await port.get("https://origin.test")).text == "ok"
            assert attempted == [("8.8.8.8", 443), ("2001:4860::8888", 443)]
            assert wire.sni == ["origin.test"]
        finally:
            await port.aclose()

    asyncio.run(run())


@pytest.fixture
def proxy_environment(monkeypatch):
    for name in ("https_proxy", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret%2Bpass@proxy.test:8080")


@pytest.mark.parametrize(
    ("userinfo", "auth"),
    [
        ("user:secret%2Bpass", (b"user", b"secret+pass")),
        ("user:x", (b"user", b"x")),
        ("user:", (b"user", b"")),
        ("user", (b"user", b"")),
    ],
)
def test_proxy_credentials_do_not_pollute_global_redaction(
    monkeypatch, proxy_environment, userinfo, auth
):
    monkeypatch.setenv("HTTPS_PROXY", f"http://{userinfo}@proxy.test:8080")
    # Isolate and keep a pre-existing registration to detect either pollution or clearing.
    registry = {"another-plugin": ("another-plugin-credential",)}
    monkeypatch.setattr(secrets, "_values", registry.copy())
    target = outbound._Target("origin.test", 443, "public", ("8.8.8.8",))
    proxy_url, actual = outbound._proxy_config(target)
    assert str(proxy_url) == "http://proxy.test:8080" and actual == auth
    assert secrets._values == registry
    assert secrets.redact("another-plugin-credential") == "[已脱敏]"
    plain_config = {"user": "alice", "username": "example-user", "role": "user"}
    assert secrets.redact_data(plain_config) == plain_config
    package = SimpleNamespace(
        schema={"properties": {key: {"type": "string"} for key in plain_config}},
        config={},
        secrets={},
        instance=None,
    )
    assert (
        package_store.prepare_config(
            package, plain_config, (), package_store.validate_values
        )[0]
        == plain_config
    )


def test_proxy_errors_do_not_expose_userinfo(monkeypatch, proxy_environment):
    resolve(monkeypatch, lambda *_: ("8.8.8.8",))
    dials = patch_dial(
        monkeypatch,
        lambda: Wire(
            connect_reply=b"HTTP/1.1 407 user:secret+pass\r\nContent-Length: 0\r\n\r\n"
        ),
    )

    async def run():
        port = outbound.PluginHttpClient(
            ("network:outbound",), proxy_allowed=lambda: True
        )
        try:
            for invalid in (False, True):
                if invalid:
                    monkeypatch.setenv(
                        "HTTPS_PROXY", "http://user:secret+pass@proxy.test:bad"
                    )
                with pytest.raises(PluginHttpConnectError) as error:
                    await port.get("https://origin.test", allow_env_proxy=True)
                assert "user" not in str(error.value) and "secret" not in str(
                    error.value
                )
                assert error.value.__context__ is None
            assert len(dials) == 1 and dials[0][2].closed
        finally:
            await port.aclose()

    asyncio.run(run())


def test_proxy_redirect_is_not_followed(monkeypatch, proxy_environment):
    resolve(monkeypatch, lambda *_: ("8.8.8.8",))
    dials = patch_dial(
        monkeypatch,
        lambda: Wire(
            reply=b"HTTP/1.1 302 Found\r\nLocation: /next\r\nContent-Length: 0\r\n\r\n"
        ),
    )

    async def run():
        port = outbound.PluginHttpClient(
            ("network:outbound",), proxy_allowed=lambda: True
        )
        url = "https://origin.test/start"
        try:
            assert (await port.get(url, allow_env_proxy=True)).status_code == 302
            with pytest.raises(PluginHttpPermissionError, match="host proxy"):
                await port.get(url, allow_env_proxy=True, follow_redirects=True)
            assert len(dials) == 2
            assert all(wire.closed and len(wire.sent) == 2 for _, _, wire in dials)
        finally:
            await port.aclose()

    asyncio.run(run())


def test_redirects_are_revalidated_and_strip_all_cross_origin_credentials(monkeypatch):
    resolve(
        monkeypatch,
        lambda host, _: (
            ("169.254.169.254",) if host == "private.example.test" else ("8.8.8.8",)
        ),
    )
    requests = []

    def handler(request):
        requests.append(request)
        locations = {
            "/first": "//b.example.test/end",
            "/forbidden": "https://external.test/",
            "/ssrf": "https://private.example.test/",
            "/again": "/again",
            "/replay": "https://b.example.test/end",
        }
        if request.url.path in locations:
            return httpx.Response(
                307, headers={"Location": locations[request.url.path]}
            )
        return httpx.Response(
            200, headers={"Set-Cookie": "never-replay=secret"}, content=b"ok"
        )

    async def run():
        port = mock(handler, ("network:outbound:*.example.test",))
        url = "https://a.example.test"
        headers = {
            "Authorization": "private",
            "Cookie": "user=secret",
            "X-Api-Key": "key",
            "X-Custom": "sensitive",
        }
        assert (await port.get(url + "/first")).status_code == 307
        assert len(requests) == 1
        result = await port.get(url + "/first", headers=headers, follow_redirects=True)
        assert result.raise_for_status().url == "https://b.example.test/end"
        assert all(name not in requests[-1].headers for name in headers)
        for path, error in (
            ("/forbidden", PluginHttpPermissionError),
            ("/ssrf", PluginHttpSSRFError),
            ("/again", PluginHttpLimitError),
        ):
            with pytest.raises(error):
                await port.get(url + path, follow_redirects=True, max_redirects=1)
        with pytest.raises(PluginHttpPermissionError, match="replay"):
            await port.post(
                url + "/replay", json={"secret": "private"}, follow_redirects=True
            )
        assert "cookie" not in requests[-1].headers
        await port.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("start", "location", "message"),
    [
        ("https://public.test", "https://private.test/check", "network tier"),
        ("https://public.test", "https://127.0.0.1/check", "network tier"),
        ("https://private.test", "https://127.0.0.1/check", "network tier"),
        ("https://private.test", "https://public.test/check", "network tier"),
        ("https://public.test", "http://127.0.0.1/check", "downgrades HTTPS"),
        ("https://127.0.0.1", "http://127.0.0.1/check", "downgrades HTTPS"),
    ],
)
def test_redirects_stay_within_initial_tier_and_do_not_downgrade_tls(
    monkeypatch, start, location, message
):
    answers = {"public.test": ("8.8.8.8",), "private.test": ("100.64.0.9",)}
    resolve(monkeypatch, lambda host, _: answers[host])
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": location})

    async def run():
        port = mock(
            handler,
            ("network:outbound:public.test", "network:private", "network:loopback"),
        )
        try:
            with pytest.raises(PluginHttpSSRFError, match=message):
                await port.get(
                    start + "/start",
                    follow_redirects=True,
                    allow_private=True,
                    allow_loopback=True,
                )
            assert requests == [start + "/start"]
        finally:
            await port.aclose()

    asyncio.run(run())


def test_same_origin_redirect_rechecks_all_dns_answers(monkeypatch):
    answers = iter([("8.8.8.8",), ("8.8.8.8", "192.168.0.1")])
    resolve(monkeypatch, lambda *_: next(answers))

    def handler(request):
        assert request.url.path == "/start"
        return httpx.Response(302, headers={"Location": "/next"})

    async def run():
        port = mock(handler, ("network:outbound:origin.test", "network:private"))
        try:
            with pytest.raises(PluginHttpSSRFError, match="Mixed network tiers"):
                await port.get(
                    "https://origin.test/start",
                    follow_redirects=True,
                    allow_private=True,
                )
        finally:
            await port.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "method", "next_method"),
    [
        (301, "POST", "GET"),
        (302, "POST", "GET"),
        (303, "PUT", "GET"),
        (303, "HEAD", "HEAD"),
        (307, "POST", "POST"),
        (308, "POST", "POST"),
    ],
)
def test_same_origin_redirect_method_body_and_headers(
    monkeypatch, status, method, next_method
):
    resolve(monkeypatch, lambda *_: ("8.8.8.8",))
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/start":
            return httpx.Response(status, headers={"Location": "/end"})
        return httpx.Response(204)

    async def run():
        port = mock(handler)
        try:
            options = {"json": {"input": "value"}} if method != "HEAD" else {}
            result = await port.request(
                method,
                "https://origin.test/start",
                headers={
                    "Authorization": "Bearer sample",
                    "X-Custom": "preserved",
                },
                follow_redirects=True,
                **options,
            )
            assert result.status_code == 204
            first, next_request = requests
            assert (
                next_request.method == next_method and next_request.url.path == "/end"
            )
            assert next_request.headers["authorization"] == "Bearer sample"
            assert next_request.headers["x-custom"] == "preserved"
            if next_method == "GET":
                assert (
                    not next_request.content
                    and "content-type" not in next_request.headers
                )
            else:
                assert next_request.content == first.content
                assert next_request.headers.get("content-type") == first.headers.get(
                    "content-type"
                )
        finally:
            await port.aclose()

    asyncio.run(run())


def test_http_concurrency_limits_in_flight_exchanges():
    async def run():
        full, release, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        count = 0

        async def handler(request):
            nonlocal count
            count += 1
            if count == 16:
                full.set()
            await release.wait()
            return httpx.Response(204)

        port = mock(handler)
        url = "https://8.8.8.8"
        pending = [asyncio.create_task(port.get(url)) for _ in range(16)]

        async def queued():
            started.set()
            return await port.get(url)

        try:
            await asyncio.wait_for(full.wait(), 2)
            pending.append(asyncio.create_task(queued()))
            await asyncio.wait_for(started.wait(), 2)
            assert count == 16 and not pending[-1].done()
            release.set()
            responses = await asyncio.wait_for(asyncio.gather(*pending), 2)
            assert count == 17 and all(r.status_code == 204 for r in responses)
        finally:
            release.set()
            await port.aclose()
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(run())


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks, delay=0):
        self.chunks = chunks
        self.delay = delay
        self.closed = False
        self.reads = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            await asyncio.sleep(self.delay)
            yield chunk

    async def aclose(self):
        self.closed = True


def test_body_limits_wall_clock_and_webdav():
    bodies = {}

    def handler(request):
        if request.method in {"PROPFIND", "MOVE", "MKCOL"}:
            assert request.headers["accept-encoding"] == "identity"
            return httpx.Response(204)
        path = request.url.path
        body = bodies[path] = Body(
            [b"data: \xe4\xb8", b"\xad\r", b"\n\r\nlast"]
            if path == "/lines"
            else [b"ab"] * 30,
            delay=0.025 if path == "/drip" else 0,
        )
        headers = {
            "/declared": {"content-length": "1234"},
            "/invalid": {"content-length": "-2"},
            "/encoded": {"content-encoding": "gzip"},
        }
        return httpx.Response(200, stream=body, headers=headers.get(path))

    async def run():
        port = mock(handler)
        url = "https://8.8.8.8"
        for method in ("PROPFIND", "MOVE", "MKCOL"):
            assert (
                await port.request(method, url, max_response_bytes=0)
            ).content == b""
        for path in ("/declared", "/invalid", "/chunked"):
            with pytest.raises(PluginHttpLimitError):
                await port.get(url + path, max_response_bytes=4)
            assert bodies[path].closed
        assert bodies["/declared"].reads == bodies["/invalid"].reads == 0
        with pytest.raises(PluginHttpError, match="encoding"):
            await port.get(url + "/encoded")
        assert bodies["/encoded"].reads == 0
        with pytest.raises(PluginHttpTimeoutError):
            await port.get(url + "/drip", timeout=0.11)
        assert 1 <= bodies["/drip"].reads < 30 and bodies["/drip"].closed
        async with port.stream("GET", url + "/lines") as response:
            assert [line async for line in response.aiter_lines()] == [
                "data: 中",
                "",
                "last",
            ]
        assert bodies["/lines"].closed
        with pytest.raises(PluginHttpLimitError):
            async with port.stream(
                "GET", url + "/chunked", max_response_bytes=3
            ) as response:
                await response.aread(max_bytes=2)
        await port.aclose()

    asyncio.run(run())


def test_dns_deadline_and_errors_do_not_expose_upstream_secrets(monkeypatch):
    async def slow(*args, **kwargs):
        await asyncio.sleep(10)

    def handler(request):
        if request.url.path == "/status":
            return httpx.Response(401, content=b"secret-body")
        raise httpx.ConnectError("secret-body", request=request)

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", slow)

    async def run():
        port = mock(handler)
        with pytest.raises(PluginHttpTimeoutError):
            await port.get("https://slow.test", timeout=2, connect_timeout=0.01)
        with pytest.raises(PluginHttpConnectError) as error:
            await port.get("https://8.8.8.8/secret-url")
        assert "secret" not in str(error.value) and error.value.__context__ is None
        response = await port.get("https://8.8.8.8/status")
        with pytest.raises(PluginHttpStatusError) as error:
            response.raise_for_status()
        assert error.value.status_code == 401 and "secret" not in str(error.value)
        await port.aclose()

    asyncio.run(run())
