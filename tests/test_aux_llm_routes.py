import asyncio
import json
from pathlib import Path

import pytest

from backend.agent import preferences
from backend.core import storage
from backend.knowledge import organizer, wiki
from backend.runtime import aux_llm


def test_cli_requires_opt_in():
    args = dict(available={"codex": ["m"], "unknown": ["m"], "dsh": ["m"], "ollama": ["local"]},
                selection=("codex", "m"), settings={})
    assert aux_llm.routes(**args) == [("ollama", "local")]
    assert aux_llm.routes(**args, allow_cli=True) == [("codex", "m"), ("dsh", "m"), ("ollama", "local")]


def test_event_screening_prefers_fast_http_route_over_main_model(monkeypatch):
    monkeypatch.setenv("OLLAMA_FAST_MODEL", "fast")
    monkeypatch.setattr(preferences, "read", lambda: pytest.fail("screening read main model preference"))
    assert aux_llm.routes(
        available={"codex": ["cli"], "ollama": ["strong", "fast"]},
        settings={"ollama_model": "strong"}, allow_cli=True, purpose="event_screening",
    ) == [("ollama", "fast"), ("codex", "cli")]


def test_profile_needs_both_permissions(monkeypatch):
    from backend.plugins.sdk import (
        ModelDescriptor,
        ProviderCapabilities,
        ProviderDescriptor,
        ProviderHealth,
    )
    from backend.runtime.provider_registry import RegisteredProvider, registry

    def entry(name, allowed, kind):
        caps = ProviderCapabilities(execution_kind=kind, supports_auxiliary=allowed)
        return RegisteredProvider("example", ProviderDescriptor(name, name, capabilities=caps), None, None,
                                  (ModelDescriptor("m"),), ProviderHealth(True, "ready"))

    entries = {"api": entry("api", True, "api"), "off": entry("off", False, "api"),
               "native": entry("native", True, "codex_profile")}
    monkeypatch.setattr(registry, "snapshot", lambda: entries)
    args = dict(available={k: ["m"] for k in entries}, selection=("off", ""), settings={})
    assert aux_llm.routes(**args) == [("api", "m")]
    assert aux_llm.routes(**args, allow_cli=True) == [("api", "m"), ("native", "m")]
    del entries["api"]
    monkeypatch.setattr(aux_llm.runners, "http_routes", dict)
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", dict)
    monkeypatch.setattr(preferences, "read", str)
    monkeypatch.setattr(storage, "get_settings", dict)
    assert aux_llm.internal_routes() == [("native", "m")]


def test_new_transport_is_selected_by_capability(monkeypatch):
    from types import SimpleNamespace

    from backend.runtime.adapters.registry import _ADAPTERS

    monkeypatch.setitem(_ADAPTERS, 'example-transport', SimpleNamespace(supports_auxiliary=True))
    assert aux_llm.routes(available={'example-transport': ['sample']}, selection=('auto', ''), settings={}) == [
        ('example-transport', 'sample')
    ]


def test_plugin_selection_uses_saved_model_and_profile_scratch(monkeypatch):
    from types import SimpleNamespace

    from backend.runtime.provider_registry import registry

    routes = {'sample': ['first','default','chosen']}
    monkeypatch.setattr(registry,'auxiliary_routes',lambda **kw:routes)
    monkeypatch.setattr(registry,'get_descriptor',lambda name:SimpleNamespace(default_model='default'))
    for settings, expected in [({},'default'),({'provider_model:sample':'chosen'},'chosen')]:
        assert aux_llm.routes(available=routes, selection=('sample',''),settings=settings)==[('sample',expected)]
    paths=[]
    async def collect(adapter, turn, **kwargs):
        directory = Path(turn.workdir)
        assert directory.parent != directory and await asyncio.to_thread(lambda: not list(directory.iterdir()))
        paths.append(directory)
        return 'ok',1,{}
    monkeypatch.setattr(registry,'is_profile',lambda name:True)
    monkeypatch.setattr(aux_llm.adapters,'get_adapter',lambda _:object())
    monkeypatch.setattr(aux_llm,'_collect_adapter',collect)
    asyncio.run(aux_llm._invoke('sample','chosen',[],False,deadline=1))
    assert not paths[0].exists()


@pytest.mark.parametrize("http", [False, True], ids=["cli-only", "prefer-http"])
def test_organizer_and_subtask_wiki_use_internal_routes(memory_trust_home, monkeypatch, http):
    http_routes = {"ollama": ["local"]} if http else {}
    monkeypatch.setattr(aux_llm.runners, "http_routes", lambda: http_routes)
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", lambda: {"codex": ["m"], **http_routes})
    monkeypatch.setattr(preferences, "read", lambda: "main: codex")
    monkeypatch.setattr(aux_llm.adapters, "resolve_auto_provider", lambda: "codex")
    monkeypatch.setattr(organizer, "_submit", lambda _pool, _capacity, fn, *args: fn(*args) or True)
    monkeypatch.setattr(organizer, "_submit_wiki", lambda fn, *args: fn(*args))

    seen = []
    scratch = []

    async def collect(adapter, turn, **kwargs):
        assert turn.auxiliary and not turn.allow_native_tools and turn.sandbox == "read-only"
        assert not turn.session_id and not turn.web_mcp and not turn.app_mcp_context
        if adapter.name == "codex":
            assert turn.workdir and await asyncio.to_thread(Path(turn.workdir).is_dir)
            scratch.append(Path(turn.workdir))
            messages = json.loads(turn.user_text.split("\n", 1)[1])
        else:
            messages = turn.messages
        assert adapter.name == ("ollama" if http else "codex")
        prompt, data = messages[0]["content"], json.loads(messages[-1]["content"])
        if "回合整理器" in prompt:
            stage, value = "organize", {"domain": "work", "archived": True, "domain_confidence": "high"}
        elif "subtask" in data and "spaces" in data:
            stage, value = "space", {"domain": "work", "confidence": "high"}
        elif turn.json_mode:
            stage, value = "gate", {"should_save": True, "durable_kind": "conclusion"}
        else:
            stage, value = "distill", {"summary": "Cache retention policy", "body": "Keep recent snapshots."}
        seen.append(stage)
        return json.dumps(value), 42, {}

    monkeypatch.setattr(aux_llm, "_collect_adapter", collect)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,?,?,0)",
            ("Compare two cache layouts", "Use a two-tier cache.", wiki.now()),
        ).lastrowid
        tid = db.execute(
            """INSERT INTO subtasks(title,prompt,target_provider,target_model,created_at,status,result,runner_meta)
               VALUES('Cache retention','Compare cache retention','codex','m',?,'done',?,?)""",
            (wiki.now(), "Keep recent snapshots.", json.dumps({"closeout": {"answer": "Keep recent snapshots."}})),
        ).lastrowid
    organizer.submit({"id": mid})
    organizer.submit_subtask_wiki(tid, force=True)
    assert seen == ["organize", "space", "gate", "distill"]
    assert all(not path.exists() for path in scratch)
    with storage.database() as db:
        assert tuple(db.execute("SELECT domain,archived FROM messages WHERE id=?", (mid,)).fetchone()) == ("work", 1)
        page = db.execute("SELECT id FROM wiki_pages WHERE space_slug='work'").fetchone()
        assert wiki.page(db, page["id"])["sources"][0]["subtask_id"] == tid


def test_external_inference_never_uses_cli(memory_trust_home, monkeypatch):
    monkeypatch.setattr(aux_llm.runners, "http_routes", dict)
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", lambda: {"codex": ["m"]})
    assert aux_llm.internal_routes()[0][0] == "codex"
    assert aux_llm.routes() == []
    assert aux_llm.untrusted_route() is None
    with pytest.raises(ValueError, match="tool-free HTTP"):
        asyncio.run(aux_llm.infer_once(("codex", "m"), []))


def test_internal_http_failure_does_not_enable_cli(monkeypatch):
    monkeypatch.setattr(aux_llm.runners, "http_routes", lambda: {"ollama": ["local"]})
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", lambda: pytest.fail("CLI checked with HTTP available"))
    monkeypatch.setattr(preferences, "read", str)
    monkeypatch.setattr(storage, "get_settings", dict)

    async def collect(adapter, turn, **kwargs):
        assert adapter.name == "ollama"
        return "", None, {}

    monkeypatch.setattr(aux_llm, "_collect_adapter", collect)
    assert aux_llm.complete([], structured=True, internal=True) == {}


def test_internal_skips_are_observable(monkeypatch, caplog):
    monkeypatch.setattr(aux_llm.runners, "http_routes", dict)
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", dict)
    with caplog.at_level("INFO"):
        organizer.submit({"id": 45})
        organizer.submit_subtask_wiki(46, force=True)
    assert "回合 #45 整理跳过" in caplog.text
    assert "子任务 #46 Wiki 沉淀跳过" in caplog.text


def test_codex_auxiliary_disables_inherited_tools(monkeypatch, tmp_path):
    from backend.core import config
    from backend.runtime.adapters import RuntimeTurn
    from backend.runtime.adapters.codex import CodexAppServerAdapter
    from backend.runtime.app_mcp import APP_MCP_NAME

    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    adapter = CodexAppServerAdapter()
    monkeypatch.setattr(adapter, "_mcp_configs", lambda _: [("external", {}), (APP_MCP_NAME, {})])
    argv = adapter._command(auxiliary=True) + adapter._project_overrides(tmp_path, auxiliary=True)
    for flag in ("shell_tool", 'web_search="disabled"', "features.plugins=false",
                 "mcp_servers.external.enabled=false", f"mcp_servers.{APP_MCP_NAME}.enabled=false"):
        assert flag in argv

    class Rpc:
        async def request(self, method, params, **kwargs):
            assert method == "thread/start"
            assert params["ephemeral"] is True
            assert params["cwd"] == str(tmp_path)
            assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
            assert "dynamicTools" not in params
            return {"thread": {"id": "disposable"}}

    turn = RuntimeTurn(messages=[], workdir=str(tmp_path), auxiliary=True, isolated_auxiliary=True)
    assert asyncio.run(adapter._prepare_thread(
        Rpc(), turn, str(tmp_path), False, False, "", "", False, False, None, False, {},
    )) == ("disposable", False, False)


@pytest.mark.parametrize("error", ["closed", "exit", "spawn", "used"])
def test_cli_startup_fallback_and_cooldown(memory_trust_home, monkeypatch, error):
    from backend.runtime import budget_guard
    from backend.runtime.adapters import RuntimeEvent
    from backend.runtime.adapters.process import RuntimeTransportClosed

    now = [100]
    seen = []
    enabled = [False]

    class CLI:
        supports_auxiliary_cli = True

        def __init__(self, name):
            self.name = name

        async def stream(self, turn, cancel):
            assert turn.isolated_auxiliary and turn.sandbox == "read-only" and not turn.allow_native_tools
            seen.append(self.name)
            if self.name == "first" and not enabled[0]:
                if error == "spawn":
                    raise FileNotFoundError("missing test executable")
                if error == "exit":
                    yield RuntimeEvent("meta", {"exit_code": 1})
                    return
                if error == "used":
                    yield RuntimeEvent("usage", 7, {"input_tokens": 7, "output_tokens": 0})
                raise RuntimeTransportClosed("closed test pipe")
            yield RuntimeEvent("delta", json.dumps({"route": self.name}))

    fake = {name: CLI(name) for name in ("first", "second")}
    monkeypatch.setattr(aux_llm.adapters, "get_adapter", fake.get)
    monkeypatch.setattr(aux_llm, "internal_routes", lambda: [(name, "m") for name in fake])
    monkeypatch.setattr(aux_llm, "monotonic", lambda: now[0])
    monkeypatch.setattr(aux_llm, "_cli_retry_at", {})
    monkeypatch.setenv("NEKO_BUDGET_GUARD_DISABLED", "0")
    monkeypatch.setattr(budget_guard, "check", lambda *a, **kw: None)
    reservations, settled = [], []
    monkeypatch.setattr(budget_guard, "record", lambda *a, **kw: reservations.append(a[2]))
    monkeypatch.setattr(budget_guard, "settle_call", lambda _r, tokens, _text, **kw: settled.append(tokens))
    with budget_guard.dreaming_run():
        assert aux_llm.complete([], structured=True, internal=True) == (
            {} if error == "used" else {"route": "second"}
        )
        enabled[0] = True
        # A cooled route doesn't consume the attempt or budget slots of the next route.
        assert aux_llm.complete([], structured=True, internal=True, max_attempts=1) == {
            "route": "first" if error == "used" else "second"
        }
        now[0] += 31
        assert aux_llm.complete([], structured=True, internal=True) == {"route": "first"}
    assert seen == reservations == (
        ["first", "first", "first"] if error == "used" else ["first", "second", "second", "first"]
    )
    if error == "used":
        assert settled[0] == 7


def test_cli_only_dreaming_uses_internal_routes_without_sending_private_profile(memory_trust_home, monkeypatch):
    from datetime import datetime

    from backend.knowledge import dreaming, topics
    from backend.runtime import budget_guard

    now = datetime.now().astimezone()
    monkeypatch.setattr(aux_llm.runners, "http_routes", dict)
    monkeypatch.setattr(aux_llm.runners, "_builtin_routes", lambda: {"codex": ["m"]})
    monkeypatch.setattr(preferences, "read", lambda: "main: codex")
    monkeypatch.setenv("NEKO_BUDGET_GUARD_DISABLED", "0")
    storage.set_settings({"include_profile_in_cloud": "false"})
    storage.write_behavior("- Follow rule A\n- Follow rule B\n")
    storage.write_profile("- Private detail A\n- Private detail B\n")
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,?,?,0)",
            ("Compare our cache layouts", "Use two tiers.", now.isoformat()),
        ).lastrowid
        wiki.compile_to_wiki(db, space_slug="work", title="Cache layout", content="Use two tiers.", source="turn")

    seen = []

    async def collect(adapter, turn, **kwargs):
        assert adapter.name == "codex" and turn.isolated_auxiliary and turn.workdir
        assert turn.sandbox == "read-only" and not turn.allow_native_tools and not turn.app_mcp_context
        messages = json.loads(turn.user_text.split("\n", 1)[1])
        data = json.loads(messages[-1]["content"])
        if "turns" in data:
            seen.append("domain")
            result = {"assignments": [{"id": mid, "domain": "work", "confidence": "high"}]}
        elif "messages" in data:
            seen.append("topic")
            result = {"topics": [{"title": "Cache layout", "message_ids": [mid]}]}
        elif "editable_pages" in data:
            seen.append("wiki")
            result = {"keep": []}
        else:
            seen.append("preferences")
            assert data["memory"] == {"1": "Follow rule A", "2": "Follow rule B"}
            result = {"conflicts": []}
        return json.dumps(result), 7, {}

    monkeypatch.setattr(aux_llm, "_collect_adapter", collect)
    with budget_guard.dreaming_run() as budget:
        assert budget is not None
        backfill = topics.backfill_topics(now, max_batches=1)
        assert [row["id"] for row in backfill["reclassified"]] == [mid]
        assert backfill["spaces"]["work"]["assigned"] == 1
        with storage.database() as db:
            assert dreaming.curate_wiki(db, now, scope="all")["kept_count"] == 1
        dreaming.review_preferences(now)
    assert seen == ["domain", "topic", "wiki", "preferences"]
