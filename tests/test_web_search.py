import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from backend.api.settings import SettingsPatch, public_settings
from backend.core import storage, web_search_config
from backend.core.web_search_config import WebSearchConfig
from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure, RuntimeTurn
from backend.runtime.adapters.openai_compat import OpenAICompatAdapter
from backend.runtime.web_routing import backend_for, prepare_turn, stream_with_web
from backend.runtime.web_tools import WebToolError, WebTools


@pytest.fixture(autouse=True)
def isolated_web_limits(monkeypatch):
    from backend.runtime import web_tools

    monkeypatch.setattr(web_tools, "_limits", web_tools.WebLimits())


def test_search_settings_precedence_and_secrets(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(
        web_search_config,
        "read_toml_config",
        lambda: {
            "web_search": {
                "mode": "native",
                "provider": "unknown",
                "tavily_api_key": "file-key",
            },
        },
    )
    monkeypatch.setenv("WEB_SEARCH_MODE", "off")
    storage.init()
    assert storage.web_search_settings() == WebSearchConfig(
        mode="off", tavily_api_key="file-key"
    )
    settings = storage.set_settings(
        {
            "web_search_mode": "builtin",
            "web_search_provider": "brave",
            "web_search_brave_api_key": "secret",
        }
    )
    assert storage.web_search_settings().brave_api_key == "secret"
    assert storage.web_search_settings().provider == "brave"
    public = public_settings(settings, "auto", "")
    assert public["web_search_brave_api_key_configured"] is True
    assert "secret" not in json.dumps(public)
    assert WebSearchConfig.parse({}) == WebSearchConfig()
    with pytest.raises(ValueError):
        SettingsPatch(web_search_mode="invalid")
    assert (
        web_search_config.searxng_url("http://localhost:8080/searx/")
        == "http://localhost:8080/searx"
    )
    with pytest.raises(ValueError):
        web_search_config.searxng_url("https://username:password@search.example")


@pytest.mark.parametrize(
    ("mode", "supported", "route"),
    [
        ("auto", True, "native"),
        ("auto", False, "builtin"),
        ("native", True, "native"),
        ("native", False, "unavailable"),
        ("builtin", True, "builtin"),
        ("builtin", False, "builtin"),
        ("off", True, "off"),
        ("off", False, "off"),
    ],
)
def test_web_mode(mode, supported, route):
    assert backend_for(mode, supported) == route
    assert prepare_turn(RuntimeTurn(messages=[]), route).web_mcp is (route == "builtin")


def test_native_rejection_cache_and_native_only():
    attempted = []

    class Adapter:
        name = "test-web-search"
        native_web_search = True

        async def stream(self, turn, cancel=None):
            attempted.append(turn.web_backend)
            if turn.web_backend == "native":
                yield RuntimeEvent("session", "rejected")
                yield RuntimeEvent("step", {"kind": "thinking"})
                raise RuntimeFailure("web_search is not supported by this endpoint")
            yield RuntimeEvent("session", "healthy")
            yield RuntimeEvent("done")

    async def collect(mode):
        return [
            ev
            async for ev in stream_with_web(
                Adapter(),
                RuntimeTurn(messages=[], model="some-model"),
                WebSearchConfig(mode=mode),
            )
        ]

    assert [
        ev.value for ev in asyncio.run(collect("auto")) if ev.kind == "session"
    ] == ["healthy"]
    asyncio.run(collect("auto"))
    assert attempted == ["native", "builtin", "builtin"]
    with pytest.raises(RuntimeFailure, match="not supported"):
        asyncio.run(collect("native"))
    assert attempted[-1] == "native"


def test_compat_native_rejects_then_resends_with_builtin_schemas(monkeypatch):
    client = httpx.AsyncClient
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "web_search_options" in body:
            return httpx.Response(
                400, json={"error": {"message": "Unknown field web_search_options"}}
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(
            transport=httpx.MockTransport(respond),
            **kwargs,
        ),
    )
    adapter = OpenAICompatAdapter(
        "https://native.example/v1/chat/completions", native_web_search=True
    )
    turn = RuntimeTurn(
        messages=[{"role": "user", "content": "Query"}],
        model="arbitrary-model",
        stream_response=False,
    )
    schema = {"type": "function", "function": {"name": "web_search"}}

    def prepare(turn, backend):
        return replace(
            prepare_turn(turn, backend),
            tools=[schema] if backend == "builtin" else None,
        )

    async def run():
        return [
            event.kind
            async for event in stream_with_web(
                adapter,
                turn,
                WebSearchConfig(),
                prepare=prepare,
            )
        ]

    assert asyncio.run(run()) == ["progress", "meta", "delta", "done"]
    assert bodies[0]["web_search_options"] == {}
    assert bodies[1]["tools"] == [schema]
    assert "web_search_options" not in bodies[1]


@pytest.mark.parametrize(
    ("provider", "host"),
    [
        ("duckduckgo", "html.duckduckgo.com"),
        ("searxng", "search.example"),
        ("tavily", "api.tavily.com"),
        ("brave", "api.search.brave.com"),
    ],
)
def test_provider_adapters(provider, host, monkeypatch):
    async def resolve(*args, **kwargs):
        return [(None, None, None, None, ("1.1.1.1", 443))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    url = "https://example.org/result"
    row = {"title": "A <b>result</b>", "url": url, "content": "A snippet"}

    def respond(request):
        assert request.headers["host"] == host
        assert request.headers["Accept-Encoding"] == "identity"
        if provider == "duckduckgo":
            assert request.url.params["q"] == "test"
            return httpx.Response(
                200,
                text="""
                <div class="result"><a class="result__a"
                href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fresult">A result</a>
                <a class="result__snippet">A snippet</a></div>
            """,
            )
        if provider == "searxng":
            assert request.url.path == "/custom/search"
            assert dict(request.url.params) == {"q": "test", "format": "json"}
        elif provider == "tavily":
            assert request.headers["Authorization"] == "Bearer tavily-test"
            assert json.loads(request.content) == {"query": "test", "max_results": 1}
        else:
            assert request.headers["X-Subscription-Token"] == "brave-test"
            assert request.url.params["count"] == "1"
            return httpx.Response(200, json={"web": {"results": [row]}})
        return httpx.Response(200, json={"results": [row]})

    config = WebSearchConfig(
        provider=provider,
        searxng_base_url="https://search.example/custom/",
        tavily_api_key="tavily-test",
        brave_api_key="brave-test",
    )
    tools = WebTools(config, transport=httpx.MockTransport(respond))
    results = asyncio.run(tools.search("test", 1))
    assert results == {
        "provider": provider,
        "query": "test",
        "results": [{"title": "A result", "url": url, "snippet": "A snippet"}],
    }


def test_fetch_pins_addresses_extracts_text_and_truncates(monkeypatch):
    calls = []

    async def resolve(self, hostname, *_args, **_kwargs):
        calls.append(hostname)
        return [(0, 0, 0, "", ("93.184.216.34", 443))]

    def respond(request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "example.org"
        assert request.extensions["sni_hostname"] == "example.org"
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "/entry"})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<title>Article</title><body><nav>menu</nav><main><script>script</script>"
            "<style>style</style><p>Hello world!</p><p>"
            + "a" * 12_000
            + "</p></main></body>",
        )

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    tools = WebTools(WebSearchConfig(), transport=httpx.MockTransport(respond))
    page = asyncio.run(tools.fetch("https://example.org/"))
    assert page["url"] == "https://example.org/entry"
    assert page["title"] == "Article"
    assert not page["truncated"] and len(page["text"]) == 12_000 + len("Hello world!\n")
    assert page["text"].startswith("Hello world!\n")
    assert not any(word in page["text"] for word in ("script", "style", "menu"))
    assert calls == ["example.org", "example.org"]


@pytest.mark.parametrize("host,path,mime,body", [
    ("api.github.com", "/repos/example/repo/pulls/1", "application/json", '{"body":"<script>data</script>"}'),
    ("api.github.com", "/repos/example/repo/commits", "application/vnd.github+json", '[{"sha":"abc"}]'),
    ("raw.githubusercontent.com", "/example/repo/" + "a" * 40 + "/app.py", "text/plain", '\n  # <src>\ndef main():\n    pass\n'),
])
def test_public_review_fetch_preserves_json_and_raw_source(monkeypatch, host, path, mime, body):
    async def resolve(*args, **kwargs):
        return [(0, 0, 0, "", ("93.184.216.34", 443))]

    def respond(request):
        assert request.headers["host"] == host and request.url.path == path
        assert "authorization" not in request.headers and "cookie" not in request.headers
        return httpx.Response(200, headers={"Content-Type": mime + "; charset=utf-8"}, content=body.encode())

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    tools = WebTools(WebSearchConfig().public_review(), transport=httpx.MockTransport(respond))
    url = "https://" + host + path
    assert asyncio.run(tools.fetch(url)) == {"url": url, "title": "", "text": body, "truncated": False}


def test_json_fetch_keeps_watch_private_address_and_size_limits(monkeypatch):
    from backend.runtime import web_tools

    async def resolve(loop, host, *_args, **_kwargs):
        return [(0, 0, 0, "", ("10.0.0.1" if host == "internal.example" else "93.184.216.34", 443))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    monkeypatch.setattr(web_tools, "MAX_BODY", 8)
    tools = WebTools(WebSearchConfig(intranet_access="allow_all"), transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"message": "over limit"} if req.url.path == "/large" else {})))
    assert asyncio.run(tools.fetch("https://example.org/large"))["truncated"]
    with pytest.raises(WebToolError):
        asyncio.run(tools.fetch_watch("https://example.org"))
    with pytest.raises(WebToolError):
        asyncio.run(tools.fetch("https://internal.example"))


@pytest.mark.parametrize(
    "target",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "::ffff:127.0.0.1",
    ],
)
def test_fetch_does_not_follow_redirect_to_nonpublic_address(monkeypatch, target):
    async def resolve(self, hostname, *_args, **_kwargs):
        address = "93.184.216.34" if hostname == "example.org" else target
        return [(0, 0, 0, "", (address, 443))]

    def respond(request):
        assert request.headers["host"] == "example.org"
        return httpx.Response(302, headers={"Location": "http://redirect.example/"})

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    tools = WebTools(WebSearchConfig(), transport=httpx.MockTransport(respond))
    with pytest.raises(WebToolError, match="禁止访问"):
        asyncio.run(tools.fetch("https://example.org/"))


def test_native_failure_resumes_without_replaying_commands():
    class Adapter:
        name = "resumable-web-search"
        native_web_search = True

        async def stream(self, turn, cancel=None):
            if turn.web_backend == "native":
                yield RuntimeEvent("session", "active-session")
                yield RuntimeEvent("step", {"kind": "command", "status": "done"})
                raise RuntimeFailure("web_search blocked")
            assert turn.session_id == "active-session"
            assert turn.require_session
            assert turn.web_mcp
            assert "do not repeat commands or edits" in turn.user_text
            yield RuntimeEvent("done")

    async def run():
        return [
            event.kind
            async for event in stream_with_web(
                Adapter(),
                RuntimeTurn(messages=[{"role": "user", "content": "initial"}]),
                WebSearchConfig(),
            )
        ]

    assert asyncio.run(run()) == ["session", "step", "progress", "web_retry", "done"]


def test_duckduckgo_lite_fallback_after_html_challenge():
    attempted = []

    def respond(request):
        attempted.append(request.url.host)
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(202, text='<form id="challenge-form"></form>')
        return httpx.Response(
            200,
            text="""
            <table><tr><td><a class="result-link" href="https://example.org">Example</a></td></tr>
            <tr><td class="result-snippet">A snippet</td></tr></table>
        """,
        )

    tools = WebTools(WebSearchConfig(), transport=httpx.MockTransport(respond))
    results = asyncio.run(tools.search("test"))
    assert attempted == ["html.duckduckgo.com", "lite.duckduckgo.com"]
    assert results["results"] == [
        {"title": "Example", "url": "https://example.org", "snippet": "A snippet"}
    ]


def test_private_network_policy_and_redirect(monkeypatch):
    from backend.runtime.web_tools import _permitted

    public = WebSearchConfig()
    full = WebSearchConfig.parse({'execution_permission_mode':'full_access'})
    assert full.full_access and full.intranet_access == 'allow_all'
    for address in ('169.254.169.254','fd00:ec2::254','::ffff:169.254.169.254','100.100.100.200'):
        assert not _permitted(address,'trusted.example',443,full)
    for ip in ('198.18.0.1','198.19.255.254'):
        assert _permitted(ip,'public.example',443,public)
    assert not _permitted('127.0.0.1','localhost',None,public)
    assert _permitted('::1','localhost',None,full)
    trusted = WebSearchConfig.parse({'intranet_access':'allowlist','intranet_allowlist':'Trusted.Example.'})
    async def resolve(*a,**kw):
        return [(None,None,None,None,('10.0.0.1',443))]
    monkeypatch.setattr(asyncio.BaseEventLoop,'getaddrinfo',resolve)
    seen=[]
    def respond(request):
        seen.append(request.headers['Host'])
        return httpx.Response(302,headers={'location':'https://other.example/'})
    tools=WebTools(trusted,transport=httpx.MockTransport(respond))
    with pytest.raises(WebToolError):
        asyncio.run(tools.fetch('https://trusted.example/'))
    assert seen==['trusted.example']


def test_execution_mode_persists_across_roles(memory_trust_home):
    from backend.api.settings import update_settings
    from backend.runtime.runners import dsh_subtask_sandbox, subtask_sandbox

    for permission, expected in (("full_access", "danger-full-access"), ("standard", "read-only")):
        update_settings(SettingsPatch(execution_permission_mode=permission))
        assert storage.web_search_settings().execution_permission_mode == permission
        for resolve in (subtask_sandbox, dsh_subtask_sandbox):
            for role in ("design", "review", "research", " Research "):
                sandbox = "read-only" if role == "review" else expected
                assert resolve({"task_mode": role}) == sandbox
                assert resolve({"task_mode": role, "_isolated_checkout": True}) == sandbox
            assert resolve({"main": True}) == expected
            for flag in ("_lead", "auxiliary", "local_analysis"):
                assert resolve({flag: True, "task_mode": "review"}) == "read-only"
            isolated = resolve({"task_mode": "execute", "_isolated_checkout": True})
            assert (isolated == "danger-full-access") == (permission == "full_access")


@pytest.mark.parametrize("external", ["198.18.0.4", "1.1.1.1"])
def test_intranet_grants_do_not_follow_public_redirects(monkeypatch, external):
    async def resolve(loop, host, port, **kwargs):
        ip = external if host == "outside.example" else "10.0.0.4"
        return [(None, None, None, None, (ip, port))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    visited = []

    def respond(req):
        visited.append(req.url.host)
        host = "outside" if len(visited) == 1 else "inside"
        return httpx.Response(302, headers={"location": f"https://{host}.example/"})

    tools = WebTools(WebSearchConfig(intranet_access="allow_all"), transport=httpx.MockTransport(respond))
    with pytest.raises(WebToolError):
        asyncio.run(tools.fetch("https://inside.example/"))
    assert visited == ["10.0.0.4", external]


def test_loopback_self_and_bracketed_ipv6(memory_trust_home):
    from backend.core import config

    assert web_search_config.trusted_hosts("[::1],::1") == ("::1",)
    with pytest.raises(ValueError):
        web_search_config.trusted_hosts("[::1]:9000")
    runtime = config.ROOT / "runtime"
    runtime.mkdir(exist_ok=True)
    (runtime / "server.json").write_text(json.dumps({"port": 32109}))
    tools = WebTools(WebSearchConfig(intranet_access="allow_all"), transport=httpx.MockTransport(lambda _: pytest.fail()))
    for host in ("127.0.0.1", "[::1]", "[::ffff:127.0.0.1]"):
        with pytest.raises(WebToolError, match="Neko"):
            asyncio.run(tools.fetch(f"http://{host}:32109/"))


@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.1.2", "1.1.1.1", "fd00:ec2::254", "169.254.2.1", "224.0.0.1", "::"])
def test_configured_searxng_only_pins_configured_endpoint(monkeypatch, ip):
    async def resolve(*args, **kwargs):
        return [(None, None, None, None, (ip, 31234))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)
    def respond(request):
        assert request.url.host == ip and request.url.port == 31234
        assert request.headers["host"] == "search.example:31234"
        return httpx.Response(200, json={"results": []})
    config = WebSearchConfig(provider="searxng", searxng_base_url="http://search.example:31234")
    tools = WebTools(config, transport=httpx.MockTransport(respond))
    if ip in ("127.0.0.1", "192.168.1.2", "1.1.1.1"):
        assert asyncio.run(tools.search("query"))["results"] == []
    else:
        with pytest.raises(WebToolError):
            asyncio.run(tools.search("query"))
    with pytest.raises(WebToolError):
        asyncio.run(tools.fetch(config.searxng_base_url))
