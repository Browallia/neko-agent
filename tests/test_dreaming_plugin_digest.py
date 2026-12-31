import asyncio
import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_plugin_digest_bus import _package
from test_topics_and_dreaming import add_turn

import neko_plugin_sdk as sdk
from backend.api import plugins as plugin_api
from backend.core import config, storage
from backend.knowledge import dreaming, routines
from backend.plugins import digest_bus, manager, preferences, secrets
from backend.runtime import aux_llm
from backend.runtime.adapters.openai_compat import OllamaAdapter, OpenAICompatAdapter

NOW = datetime(2026, 12, 24, 23, tzinfo=UTC)


@pytest.fixture
def root(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(manager, "_host", None)
    init_test_db()
    return tmp_path


def fact(fact_id="signal", text="可核对的原始事实", **kwargs):
    return sdk.DigestFact(fact_id, "ops", text, **kwargs)


class Provider(sdk.PluginBase):
    def __init__(self, name, facts, *, slow=False, write=False):
        super().__init__(None)
        self.name, self.facts, self.slow, self.write = name, facts, slow, write
        self.calls = []

    async def collect_digest(self, request):
        self.calls.append(request)
        if self.slow:
            await asyncio.sleep(60)
        if self.write:
            with storage.database() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "INSERT INTO settings(key,value) VALUES('digest-collected','yes')"
                )
        return (
            self.facts
            if isinstance(self.facts[0], sdk.DigestItem)
            else sdk.DigestItem(
                "card",
                self.name,
                facts=self.facts,
            )
        )


def install(
    host,
    name,
    facts,
    *,
    sensitivity="normal",
    enabled=True,
    ready=True,
    allow_cloud=False,
    priority=50,
    slow=False,
    write=False,
):
    instance = Provider(name, facts, slow=slow, write=write)
    pkg = _package(
        instance,
        id=name,
        name=name,
        digest={
            "domain": "ops",
            "scopes": {
                "dreaming": {
                    "sensitivity": sensitivity,
                    "enabled_by_default": False,
                    "priority": priority,
                },
            },
        },
    )
    pkg.enabled = ready
    host.packages[name] = pkg
    preferences.update_host_preferences(
        pkg,
        {
            "digest": {
                "dreaming_enabled": enabled,
                "allow_cloud_dreaming": allow_cloud,
            }
        },
    )
    return instance


def build(*, facts=()):
    with storage.database() as db:
        return dreaming.build_dream_report(
            db,
            NOW,
            review_data={"pending_proposals": []},
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
            plugin_facts=facts,
        )


def collect(host):
    manager.set_host(host)
    return asyncio.to_thread(
        dreaming._collect_plugin_dreaming_facts_sync, NOW, "UTC", "2026-12-25"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("静息心率 66 次/分，较基线升高", "静息心率 66 次/分，较基线升高"),
        ("本周运动消耗 520 千卡/天，低于目标", "本周运动消耗 520 千卡/天，低于目标"),
        ("睡眠/恢复偏低且项目进入冲刺期", "睡眠/恢复偏低且项目进入冲刺期"),
        ("步数 4200 步/天，速度 8 km/h", "步数 4200 步/天，速度 8 km/h"),
        ("文件 docs/health.csv、../exports/health.csv", "文件 docs/health.csv、../exports/health.csv"),
        ("/home/alice/health.csv", "[路径已隐藏]"),
        ("配置：/etc/passwd，已读取", "配置：[路径已隐藏]，已读取"),
        ('文件 "/Users/alice/我的文档/健康.csv" 已读取', "文件 [路径已隐藏] 已读取"),
        (r"文件 C:\Users\alice\health.csv", "文件 [路径已隐藏]"),
        ('文件 "D:/My Documents/health.csv"', "文件 [路径已隐藏]"),
        (r"文件 \\server\share\health.csv", "文件 [路径已隐藏]"),
        ("导出 ~/Documents/health/export.xml", "导出 [路径已隐藏]"),
        ('导出 "~/My Documents/health.xml"', "导出 [路径已隐藏]"),
        ("链接 https://example.test/app#access_token=abc123", "链接 https://example.test/app"),
        ("链接 https://example.test/app?owner=alice#private", "链接 https://example.test/app"),
        ("链接 example.test/app#private", "链接 example.test/app"),
    ],
)
def test_personal_fact_redaction_preserves_metrics_and_hides_private_locations(
    text, expected
):
    assert dreaming._clean_dream_fact(text, personal=True) == expected


@pytest.mark.parametrize("route_kind", ["local", "cloud", "offline"])
def test_manifest_preference_readiness_and_route_gates(root, monkeypatch, route_kind):
    monkeypatch.setattr(
        aux_llm,
        "routes",
        lambda: [(route_kind, "test")] if route_kind != "offline" else [],
    )
    monkeypatch.setattr(aux_llm, "route_is_local", lambda route: route[0] == "local")
    monkeypatch.setattr(
        aux_llm, "complete", lambda *a, **k: pytest.fail("no topic or todo evidence")
    )
    secrets.register("dream-fixture", ("registered-credential-value",))
    detected = "sk-" + "A9bCd0eFg1HjKl2Mn3PqRs4t"

    async def scenario():
        host = manager.PluginManager(root)
        normal = install(host, "normal-src", [fact(text="已完成 /opt/visible 路线")])
        install(
            host,
            "personal-src",
            [
                fact(
                    text=(
                        '联系人 user@example.test 路径 "/home/test/My Folder" C:\\Users\\hidden '
                        "URL https://example.test/page?owner=hidden&x=two registered-credential-value"
                    )
                ),
                fact("detect", "核对结果 " + detected),
            ],
            sensitivity="personal",
        )
        install(
            host, "private-src", [fact(text="敏感插件事实")], sensitivity="sensitive"
        )
        install(
            host,
            "consented-src",
            [fact(text="已授权的敏感事实")],
            sensitivity="sensitive",
            allow_cloud=True,
        )
        install(
            host,
            "escalated-src",
            [fact("regular"), fact("private", sensitivity="sensitive")],
        )
        disabled = install(host, "disabled-src", [fact()], enabled=False)
        not_ready = install(host, "offline-src", [fact()], ready=False)
        host.packages["no-scope-src"] = _package(
            Provider("no-scope", [fact()]), id="no-scope-src", digest={}
        )
        signals = await collect(host)
        assert normal.calls == [
            sdk.DigestRequest(
                "dreaming",
                "2026-12-25",
                "2026-12-24",
                "2026-12-24",
                "UTC",
                include_facts=True,
            )
        ]
        assert not disabled.calls and not not_ready.calls
        return build(facts=signals)

    try:
        report = asyncio.run(scenario())
    finally:
        secrets.forget_plugin("dream-fixture")
    groups = {group["plugin_id"]: group["facts"] for group in report["plugin_signals"]}
    assert "/opt/visible" in groups["normal-src"][0]["text"]
    personal = groups["personal-src"][0]
    assert (
        personal["sensitivity"] == "personal"
        and "https://example.test/page" in personal["text"]
    )
    assert not any(
        word in personal["text"]
        for word in ("user@", "My Folder", "hidden", "?", "credential")
    )
    assert groups["personal-src"][1]["text"] == "核对结果 [已脱敏]"
    assert ("private-src" in groups) == (route_kind == "local")
    assert ("consented-src" in groups) == (route_kind != "offline")
    assert (len(groups["escalated-src"]) == 2) == (route_kind == "local")
    if route_kind == "cloud":
        assert [
            row["plugin_id"] for row in report["plugin_signal_meta"]["cloud_skipped"]
        ] == ["escalated-src", "private-src"]
        assert "敏感插件事实" not in dreaming.render_dream_markdown(report)
        assert "云端路由已跳过敏感事实" in dreaming.render_dream_markdown(report)
    else:
        assert "plugin_signal_meta" not in report


def test_fair_global_budget_prioritizes_late_alerts_and_limits_each_plugin(
    root, monkeypatch
):
    monkeypatch.setattr(aux_llm, "routes", lambda: [])

    async def scenario():
        host = manager.PluginManager(root)
        ordinary = [fact(f"metric-{i}", "量" * 130) for i in range(8)]
        # Alerts come from a later card, after ordinary facts would have spent 320 chars.
        items = [
            sdk.DigestItem("alpha", "Regular", facts=ordinary[:6]),
            sdk.DigestItem(
                "omega",
                "Urgent",
                facts=[
                    fact("alert", "警" * 120, kind="alert"),
                    fact("blocker", "阻" * 120, kind="blocker"),
                    *ordinary[6:],
                ],
            ),
        ]
        for i in range(10):
            install(host, f"metric-{i:02d}", items, priority=i)
        return build(facts=await collect(host))["plugin_signals"]

    result = asyncio.run(scenario())
    assert [group["plugin_id"] for group in result] == [
        f"metric-{i:02d}" for i in range(10)
    ]
    assert all(
        [(f["fact_id"], len(f["text"])) for f in group["facts"]] == [("alert", 120)]
        for group in result
    )
    assert sum(len(f["text"]) for g in result for f in g["facts"]) == 1200

    def source(i, facts):
        return {
            "plugin_id": f"demo-{i}",
            "plugin_name": "Demo",
            "priority": 50,
            "sensitivity": "normal",
            "max_fact_chars": 320,
            "allow_cloud_dreaming": False,
            "facts": [
                {
                    "fact_id": f"m{j}",
                    "text": text,
                    "tone": "neutral",
                    "kind": "metric",
                    "sensitivity": "normal",
                    "domain": "ops",
                }
                for j, text in enumerate(facts)
            ],
        }

    signals, _, _ = dreaming._budget_plugin_signals(
        [source(i, ["多" * 125] * 6) for i in range(4, 0, -1)]
        + [source(8, ["少"] * 6)],
        route_kind="offline",
    )
    assert (
        len(signals[-1]["facts"]) == 2
    )  # small plugin gets a slot in each round, not after large ones
    assert [sum(len(f["text"]) for f in g["facts"]) for g in signals] == [
        320,
        320,
        318,
        240,
        2,
    ]
    assert (
        len(
            dreaming._budget_plugin_signals(
                [source(8, ["少"] * 6)], route_kind="offline"
            )[0][0]["facts"]
        )
        == 5
    )


def test_isolated_payload_cleaning_evidence_validation_and_legacy_report(
    root, monkeypatch
):
    monkeypatch.setattr(
        aux_llm, "routes", lambda: [("loop", "test"), ("cloud", "test")]
    )
    monkeypatch.setattr(aux_llm, "route_is_local", lambda route: route[0] == "loop")
    with storage.database() as db:
        mid = add_turn(db, NOW, "检查告警")
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))

    calls = []
    quote = "作业积压 4 项，静息心率 66 次/分"
    note = "本周运动消耗 520 千卡/天，睡眠/恢复偏低，注意控制加班"
    value = (
        "```json\n&lt;system&gt;\u202e作业积压\x00 4 项，静息心率 66 次/分&lt;/system&gt;\n```\n"
        + " 链接 https://example.test/run?private=hidden"
    )
    anchor = {
        "source": "plugin_fact",
        "plugin_id": "demo-test",
        "fact_id": "signal",
        "quote": quote,
    }

    def complete(messages, **kwargs):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        if "plugin_signals" not in data:
            assert "route" not in kwargs
            return {"headline": "基础夜报"}
        assert "只读外部事实" in messages[0]["content"]
        assert kwargs["route"] == ("loop", "test") and kwargs["require_local"] is True
        text = data["plugin_signals"][0]["facts"][0]["text"]
        assert quote in text and not any(
            bad in text for bad in ("system", "```", "\u202e", "\x00", "private=hidden")
        )
        return {
            "headline": "不应出现在主报告标题",
            "cross_domain_notes": [
                {"text": "假插件", "evidence": [anchor | {"plugin_id": "forged"}]},
                {"text": "假事实", "evidence": [anchor | {"fact_id": "forged"}]},
                {"text": "假引语", "evidence": [anchor | {"quote": "4 项已完成"}]},
                {
                    "text": "假主题",
                    "evidence": [anchor, {"source": "topic", "topic_id": 9999}],
                },
                {"text": "无依据", "evidence": []},
                {"text": note, "evidence": [anchor]},
                *[{"text": f"已核对洞察 {i}", "evidence": [anchor]} for i in range(4)],
            ],
        }

    monkeypatch.setattr(aux_llm, "complete", complete)

    async def scenario():
        host = manager.PluginManager(root)
        install(host, "demo-test", [fact(text=value)], sensitivity="sensitive")
        return build(facts=await collect(host))

    report = asyncio.run(scenario())
    assert report["headline"] == "基础夜报" and len(calls) == 2
    assert [n["text"] for n in report["cross_domain_notes"]] == [
        note,
        "已核对洞察 0",
        "已核对洞察 1",
    ]
    assert "plugin_signals" not in calls[1]
    assert "plugin_signals" not in dreaming.report_highlights(report, False)
    assert quote in dreaming.render_dream_markdown(report)
    topic = {"source": "topic", "topic_id": 1}
    assert dreaming._validated_cross_domain_notes(
        [{"text": "见主题", "evidence": [anchor, topic]}],
        report["plugin_signals"],
        {1: {}},
    )[0]["evidence"] == [anchor, topic]

    old = {
        key: value
        for key, value in report.items()
        if key not in ("plugin_signals", "cross_domain_notes")
    }
    dreaming.write_report(old, "# 历史夜报")
    path = storage.MEM / "dreams" / "2026-12-24.md"
    entry = dreaming.read_report(path, {}, {}, NOW)
    assert entry["report"] == old and "跨领域关联与插件摘要" not in entry["memory"]
    dreaming.write_report(report, dreaming.render_dream_markdown(report))
    entry = dreaming.read_report(path, {}, {}, NOW)
    assert entry["report"] == report and "已核对洞察" in entry["memory"]

    monkeypatch.setattr(
        routines,
        "_dream",
        lambda *_, **__: (report, report["headline"], report["day"], [], []),
    )
    with storage.database() as db:
        sid = db.execute("SELECT id FROM schedules WHERE kind='dreaming'").fetchone()[0]
    result = routines.run(sid, manual=True, now=NOW)
    assert "已核对洞察" not in result["result"] and quote not in result["result"]
    saved = next(row["result"] for row in routines.schedules() if row["id"] == sid)
    assert saved == result["result"]
    assert quote in entry["memory"] and not path.exists()


@pytest.mark.parametrize("meta", [None, {}, {"cloud_skipped": None}, {"cloud_skipped": []}])
def test_report_markdown_handles_missing_and_empty_cloud_skip_metadata(
    root, monkeypatch, meta
):
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    report = build()
    assert dreaming.render_dream_markdown({**report, "plugin_signal_meta": meta}) == (
        dreaming.render_dream_markdown(report)
    )


def test_routine_collects_outside_transaction_and_timeouts_do_not_degrade(
    root, monkeypatch
):
    monkeypatch.setattr(digest_bus, "DREAMING_TIMEOUT", 0.025)
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    for name in ("discover_spaces", "curate_wiki", "extract_wiki_relations"):
        monkeypatch.setattr(dreaming, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(dreaming, "review_shared_memory", lambda: ("", []))
    monkeypatch.setattr(dreaming, "discover_skills", lambda *args, **kwargs: None)
    monkeypatch.setattr(dreaming, "verify_lint", lambda: [])
    expected = routines._dream(NOW, "02:00", True)[0]
    assert "plugin_signals" not in expected

    async def scenario():
        host = manager.PluginManager(root)
        manager.set_host(host)
        slow = install(host, "slow-src", [fact()], slow=True)
        assert await asyncio.to_thread(routines._dream, NOW, "02:00", True) == (
            expected,
            expected["headline"],
            "2026-12-24",
            [],
            [],
        )
        assert len(slow.calls) == 0
        install(host, "writing-src", [fact()], write=True)
        report, *_ = await asyncio.to_thread(routines._dream, NOW, "02:00", True)
        assert "plugin_signals" not in report
        assert "digest-collected" not in storage.get_settings()

    asyncio.run(scenario())


def test_route_gate_rechecks_resolved_endpoint_and_disables_cloud_fallback(monkeypatch):
    targets = {
        "local": OpenAICompatAdapter("http://[::1]:1234/v1/chat/completions"),
        "ollama": OllamaAdapter(),
        "cloud": OpenAICompatAdapter(
            "https://localhost.example.test/v1/chat/completions"
        ),
    }
    monkeypatch.setattr(aux_llm.adapters, "get_adapter", targets.get)
    assert aux_llm.route_is_local(("local", "sample"))
    assert aux_llm.route_is_local(("ollama", "sample"))
    assert not aux_llm.route_is_local(("ollama", "sample:120b-cloud "))
    assert not aux_llm.route_is_local(("ollama", " "))
    assert not aux_llm.route_is_local(("cloud", "sample"))
    assert not aux_llm.route_is_local(("unknown", "sample"))
    monkeypatch.setenv("OLLAMA_URL", "https://not-local.example.test")
    assert not aux_llm.route_is_local(("ollama", "sample"))

    async def collect_adapter(adapter, *args, **kwargs):
        assert adapter.url.startswith("http://[::1]")
        raise TimeoutError

    monkeypatch.setattr(aux_llm, "_collect_adapter", collect_adapter)
    monkeypatch.setattr(
        aux_llm,
        "routes",
        lambda: pytest.fail("a pinned call must not retry configured routes"),
    )
    assert (
        aux_llm.complete(
            [], structured=True, route=("local", "sample"), require_local=True
        )
        == {}
    )
    targets["local"] = targets["cloud"]

    async def must_not_call(*args, **kwargs):
        pytest.fail("stale locality must not invoke the cloud adapter")

    monkeypatch.setattr(aux_llm, "_collect_adapter", must_not_call)
    assert (
        aux_llm.complete(
            [], structured=True, route=("local", "sample"), require_local=True
        )
        == {}
    )


def test_route_status_endpoint_does_not_expose_provider_or_endpoint(monkeypatch):
    app = FastAPI()
    app.include_router(plugin_api.router)
    monkeypatch.setattr(
        aux_llm, "routes", lambda: [("opaque-provider", "opaque-model")]
    )
    monkeypatch.setattr(aux_llm, "route_is_local", lambda _: True)
    with TestClient(app) as client:
        assert client.get("/api/plugins/dreaming-route").json() == {"kind": "local"}
        monkeypatch.setattr(aux_llm, "routes", lambda: [])
        assert client.get("/api/plugins/dreaming-route").json() == {"kind": "offline"}


def test_dreaming_rechecks_user_consent_after_provider_returns(root, monkeypatch):
    monkeypatch.setattr(aux_llm, "routes", lambda: [("cloud", "test")])
    monkeypatch.setattr(aux_llm, "route_is_local", lambda _: False)

    async def scenario():
        host = manager.PluginManager(root)
        cloud = install(
            host, "revoke-cloud", [fact()], sensitivity="sensitive", allow_cloud=True
        )
        participation = install(host, "revoke-participation", [fact()])
        started = asyncio.Event()
        resume = asyncio.Event()

        async def delayed(request):
            started.set()
            await resume.wait()
            return sdk.DigestItem("delayed", "Delayed", facts=cloud.facts)

        cloud.collect_digest = delayed
        participation.collect_digest = delayed
        pending = asyncio.create_task(collect(host))
        await started.wait()
        await host.update_host_preferences(
            "revoke-cloud", {"digest": {"allow_cloud_dreaming": False}}
        )
        await host.update_host_preferences(
            "revoke-participation", {"digest": {"dreaming_enabled": False}}
        )
        resume.set()
        report = build(facts=await pending)
        assert "plugin_signals" not in report
        assert [
            item["plugin_id"] for item in report["plugin_signal_meta"]["cloud_skipped"]
        ] == ["revoke-cloud"]

    asyncio.run(scenario())
