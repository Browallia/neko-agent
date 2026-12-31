"""Tests for Neko Plugin Platform Phase 1: bundled_skills & universal briefing."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import get_ident

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import config, events, storage
from backend.knowledge import routines, skills
from backend.plugins import manager
from backend.plugins.manifest import HOST_VERSION, load_manifest
from backend.runtime import app_mcp
from backend.safety.broker import get_approval_broker
from backend.version import VERSION

HOST_TOKEN = "neko-p1-host-token-3f8c2a9b4e1d7c6a5b2e9f0d"
HOST_AUTH = {"Authorization": f"Bearer {HOST_TOKEN}"}


@pytest.fixture()
def env_root(tmp_path, monkeypatch, init_test_db):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "ROOT", data)
    monkeypatch.setattr(storage, "ROOT", data)
    monkeypatch.setattr(storage, "MEM", data / "memory")
    monkeypatch.setattr(manager, "BUILTINS", tmp_path / "builtins")
    monkeypatch.setattr(web, "TOKEN", HOST_TOKEN)
    init_test_db()
    with storage.database() as db:
        db.execute("UPDATE schedules SET enabled=0")
    yield data
    manager.set_host(None)


def make_plugin(
    root: Path,
    plugin_id: str,
    *,
    manifest_overrides: dict | None = None,
    code: str | None = None,
    skill_files: dict[str, str | bytes] | None = None,
) -> Path:
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": "1.0.0",
        "description": "Generic test plugin for platform contract tests",
        "author": {"name": "Test"},
        "license": "MIT",
        "min_pa_version": "0.9.0",
        "runtime": {"type": "python_inproc", "entry": "plugin:TestPlugin", "timeout_sec": 10},
        "capabilities": ["skills", "briefing"],
        "permissions": [],
        "config_schema": {
            "type": "object",
            "properties": {
                "api_mode": {"type": "string", "enum": ["basic", "pro"], "default": "basic"},
                "endpoint_url": {"type": "string"},
            },
            "required": ["endpoint_url"],
            "additionalProperties": False,
        },
        "bundled_skills": [
            {"slug": "daily-review", "path": "skills/daily-review.md", "priority": 30},
            "skills/yaml-guide.md",
        ],
        "briefing": {
            "daily": {
                "enabled_by_default": True,
                "title": "昨日插件概览",
                "target_offset_days": -1,
                "supports_history": True,
                "priority": 20,
            },
            "weekly": {
                "enabled_by_default": True,
                "title": "每周插件汇总",
                "supports_history": True,
                "priority": 25,
            },
        },
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (pkg / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    default_code = """
from backend.plugins.sdk import BriefingRequest, BriefingSection, PluginBase


class TestPlugin(PluginBase):
    async def build_briefing_section(self, request: BriefingRequest) -> BriefingSection | None:
        return BriefingSection(
            section_id=f"{request.period_type}_summary",
            title="昨日插件概览" if request.period_type == "daily" else "每周插件汇总",
            subtitle=f"{request.start_date} ~ {request.end_date}",
            status="ok",
            badge={"label": "正常", "tone": "ok"},
            summary=f"周期 {request.period_key} 数据已聚合。",
            metrics=[
                {"label": "完成率", "value": "92%", "delta": "+4%", "tone": "ok"},
                {"label": "异常项", "value": "0", "tone": "neutral"},
            ],
            highlights=["连续 5 天达标"],
            alerts=[{"tone": "info", "text": "本周节奏稳定"}],
            detail_view={"view_id": "overview", "params": {"date": request.start_date}, "label": "查看详情"},
            ask_prompt=f"请帮我解读 {request.period_key} 的插件数据",
            data_as_of="2026-12-20T08:00:00+08:00",
        )
"""
    (pkg / "plugin.py").write_text(code if code is not None else default_code, encoding="utf-8")

    default_skills: dict[str, str | bytes] = {
        "skills/daily-review.md": (
            '<!-- {"title": "每日插件复盘", "trigger": "用户询问每日插件指标或复盘", "executor": "main"} -->\n'
            "1. 先拉取插件最新状态\n2. 结合基线给出建议\n"
        ),
        "skills/yaml-guide.md": (
            "---\n"
            "name: YAML 社区技能\n"
            "description: 当用户需要标准 YAML Frontmatter 流程指导时使用\n"
            "executor: main\n"
            "---\n"
            "步骤一：检查输入\n步骤二：输出结构化总结\n"
        ),
    }
    if skill_files is not None:
        default_skills = skill_files
    for rel, content in default_skills.items():
        target = pkg / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return pkg


# ---------------------------------------------------------------------------
# 1. Host version & manifest validation (bundled_skills + briefing)
# ---------------------------------------------------------------------------


def test_host_version_supports_0_9_and_legacy_0_8(tmp_path):
    assert HOST_VERSION == VERSION
    for ver in ("0.6.0", "0.8.0", "0.9.0"):
        pkg = make_plugin(
            tmp_path / f"v-{ver.replace('.', '-')}",
            "neko-demo-compat",
            manifest_overrides={
                "min_pa_version": ver,
                "capabilities": [],
                "bundled_skills": [],
            },
            skill_files={},
        )
        # remove briefing key when capabilities is empty
        data = json.loads((pkg / "plugin.json").read_text())
        data.pop("briefing", None)
        data.pop("bundled_skills", None)
        (pkg / "plugin.json").write_text(json.dumps(data))
        loaded = load_manifest(pkg)
        assert loaded["min_pa_version"] == ver


@pytest.mark.parametrize(
    ("bundled_skills", "extra_files"),
    [
        (["../evil.md"], {}),
        (["skills/../evil.md"], {}),
        (["skills/nested/a.md"], {"skills/nested/a.md": "x"}),
        (["docs/guide.md"], {"docs/guide.md": "x"}),
        (["skills/a.txt"], {"skills/a.txt": "x"}),
        ([f"skills/s{i}.md" for i in range(5)], {f"skills/s{i}.md": "x" for i in range(5)}),
        ([{"slug": "dup", "path": "skills/a.md"}, {"slug": "dup", "path": "skills/b.md"}], {"skills/a.md": "x", "skills/b.md": "x"}),
        ([{"slug": "bad:slug", "path": "skills/a.md"}], {"skills/a.md": "x"}),
        ([{"slug": "too-big", "path": "skills/big.md"}], {"skills/big.md": b"x" * (16 * 1024 + 1)}),
        (["skills/missing.md"], {}),
        ([{"slug": "bad-prio", "path": "skills/a.md", "priority": 101}], {"skills/a.md": "x"}),
    ],
)
def test_manifest_rejects_invalid_bundled_skills(tmp_path, bundled_skills, extra_files):
    pkg = make_plugin(
        tmp_path,
        "neko-bad-skills",
        manifest_overrides={"bundled_skills": bundled_skills, "capabilities": ["skills"]},
        skill_files=extra_files,
    )
    data = json.loads((pkg / "plugin.json").read_text())
    data.pop("briefing", None)
    (pkg / "plugin.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_manifest(pkg)


@pytest.mark.parametrize(
    "briefing_decl",
    [
        {},
        {"daily": {"target_offset_days": 1}},
        {"daily": {"target_offset_days": -31}},
        {"daily": {"priority": 200}},
        {"daily": {"unknown": True}},
        {"supports_daily": "yes"},
    ],
)
def test_manifest_rejects_invalid_briefing(tmp_path, briefing_decl):
    pkg = make_plugin(
        tmp_path,
        "neko-bad-briefing",
        manifest_overrides={"capabilities": ["briefing"], "briefing": briefing_decl},
        skill_files={},
    )
    data = json.loads((pkg / "plugin.json").read_text())
    data.pop("bundled_skills", None)
    (pkg / "plugin.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_manifest(pkg)


# ---------------------------------------------------------------------------
# 2. Bundled skills lifecycle, dual format, namespace, override, toggle, budget
# ---------------------------------------------------------------------------


def test_app_mcp_reads_skills_over_authenticated_loopback_bridge(env_root, monkeypatch):
    plugin_id = "neko-alpha"
    src = make_plugin(
        env_root / "src",
        plugin_id,
        manifest_overrides={"config_schema": {"type": "object", "properties": {}}},
    )
    bridge = app_mcp.PLUGIN_BRIDGE_PATH
    read = {"operation": "read_skill", "slug": f"{plugin_id}:daily-review"}
    with TestClient(
        web.app, base_url="http://127.0.0.1", client=("127.0.0.1", 41000),
    ) as client, closing(TestClient(web.app, client=("192.0.2.1", 41000))) as remote:
        host = manager.host()
        installed = client.portal.call(host.external, "local", str(src), plugin_id)
        client.portal.call(lambda: host.enable(plugin_id, True, installed["fingerprint"], confirm=True))
        secret = get_approval_broker().hook_secret
        internal = {"X-PA-Safety-Secret": secret}
        assert client.post(bridge, json=read).status_code == 403
        assert remote.post(bridge, json=read, headers=internal).status_code == 403

        caller = get_ident()
        monkeypatch.setattr(manager, "host", lambda: None if get_ident() == caller else host)
        monkeypatch.setenv("PA_SAFETY_HOOK_URL", "http://127.0.0.1/internal/safety/pre-tool")
        secret_path = env_root / "safety.secret"
        app_mcp.write_safety_secret_file(secret_path, secret)
        monkeypatch.setenv("PA_SAFETY_SECRET_FILE", str(secret_path))
        monkeypatch.delenv("PA_SAFETY_SECRET", raising=False)
        real_client = httpx.Client

        def send(request):
            assert request.url.path == bridge and request.url.host == "127.0.0.1"
            response = client.post(bridge, content=request.content, headers=request.headers)
            return httpx.Response(response.status_code, content=response.content)

        def rpc_client(**kwargs):
            return real_client(transport=httpx.MockTransport(send), **kwargs)

        monkeypatch.setattr(httpx, "Client", rpc_client)
        trace = env_root / "mcp-events.jsonl"
        ctx = {"events_file": str(trace)}
        canonical = app_mcp.execute_mcp_call("read_skill", {"slug": read["slug"]}, ctx)
        assert canonical["ok"] and canonical["slug"] == read["slug"]
        assert canonical["content"] == "1. 先拉取插件最新状态\n2. 结合基线给出建议\n"
        assert app_mcp.execute_mcp_call("read_skill", {"slug": "daily-review"}, ctx) == canonical

        skills.save_skill("daily-review", "自定义复盘", "用户询问复盘", "main", "用户的 Skill")
        user = app_mcp.execute_mcp_call("read_skill", {"slug": "daily-review"}, ctx)
        assert user["ok"] and user["content"] == "用户的 Skill"

        missing = app_mcp.execute_mcp_call("read_skill", {"slug": f"{plugin_id}:missing"}, ctx)
        assert missing == {"ok": False, "error": "Skill 不存在", "status": 404}
        invalid = app_mcp.execute_mcp_call("read_skill", {"slug": ""}, ctx)
        assert invalid == {"ok": False, "error": "无效的 Skill 标识", "status": 422}

        monkeypatch.delenv("PA_SAFETY_HOOK_URL")
        assert app_mcp.execute_mcp_call("read_skill", {"slug": "daily-review"}, ctx) == user
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        assert [(event["name"], event["ok"]) for event in events] == [
            ("read_skill", True), ("read_skill", True), ("read_skill", True),
            ("read_skill", False), ("read_skill", False), ("read_skill", True),
        ]
        assert events[0]["summary"] == "已读取「每日插件复盘」"
        assert events[3]["summary"] == "读取 Skill 未成功：Skill 不存在"


def test_bundled_skills_lifecycle_override_toggle_and_api(env_root):
    src = make_plugin(env_root / "src", "neko-alpha")

    async def run_scenario():
        host = manager.PluginManager(env_root, builtins=env_root / "builtins", token=HOST_TOKEN)
        manager.set_host(host)
        await host.start()
        try:
            installed = await host.external("local", str(src), "neko-alpha")
            fp = installed["fingerprint"]
            # Installed but disabled -> no skills injected
            assert host.skills() == {}

            # Enabled but missing required config (`endpoint_url`) -> still not injected
            await host.enable("neko-alpha", True, fp, confirm=True)
            assert host.skills() == {}

            # Save required config -> both Neko-header and YAML-frontmatter skills load
            await host.configure("neko-alpha", {"endpoint_url": "https://example.org"}, [])
            loaded_skills = host.skills()
            assert set(loaded_skills.keys()) == {
                "neko-alpha:daily-review",
                "neko-alpha:yaml-guide",
            }
            assert loaded_skills["neko-alpha:yaml-guide"].title == "YAML 社区技能"

            # Verify skills.list_skills() & read_skill()
            listed = skills.list_skills()
            by_slug = {item["slug"]: item for item in listed}
            assert by_slug["neko-alpha:daily-review"]["read_only"] is True
            assert by_slug["neko-alpha:daily-review"]["source_plugin_id"] == "neko-alpha"
            assert by_slug["neko-alpha:daily-review"]["enabled"] is True

            # Short slug fallback resolves uniquely
            detail = skills.read_skill("daily-review")
            assert detail["slug"] == "neko-alpha:daily-review"
            assert "先拉取插件最新状态" in detail["content"]

            # Prompt index includes both plugin skills
            idx = skills.prompt_index()
            assert "neko-alpha:daily-review" in idx
            assert "neko-alpha:yaml-guide" in idx

            # Independent toggle disables one plugin skill without touching the other
            toggled = skills.set_plugin_skill_enabled("neko-alpha:yaml-guide", False)
            assert toggled["enabled"] is False
            idx_after_toggle = skills.prompt_index()
            assert "neko-alpha:daily-review" in idx_after_toggle
            assert "neko-alpha:yaml-guide" not in idx_after_toggle

            # Clone plugin skill into user custom skill -> user skill takes precedence
            cloned = skills.clone_plugin_skill("neko-alpha:daily-review")
            assert cloned["slug"] == "daily-review"
            assert cloned["read_only"] is False
            resolved = skills.read_skill("daily-review")
            assert resolved["source"] == "user"

            # Overridden plugin skill is suppressed from prompt_index in favor of user skill
            idx_after_clone = skills.prompt_index()
            assert "- daily-review /" in idx_after_clone
            assert "neko-alpha:daily-review" not in idx_after_clone

            # Direct write/delete on plugin canonical slug rejected (403)
            with pytest.raises(Exception) as put_exc:
                skills.save_skill("neko-alpha:daily-review", "t", "tr", "main", "body")
            assert getattr(put_exc.value, "status_code", None) == 403
            with pytest.raises(Exception) as del_exc:
                skills.delete_skill("neko-alpha:daily-review")
            assert getattr(del_exc.value, "status_code", None) == 403

            # Disabling plugin immediately removes its bundled skills
            await host.enable("neko-alpha", False)
            assert host.skills() == {}
            assert "neko-alpha:daily-review" not in {s["slug"] for s in skills.list_skills()}
        finally:
            await host.close()

    asyncio.run(run_scenario())


def test_prompt_index_budget_user_floor_and_plugin_fairness(env_root):
    # Create many user skills exceeding 1600 chars + two plugins with skills
    for i in range(18):
        skills.save_skill(
            f"user-skill-{i:02d}",
            f"用户技能标题编号{i:02d}",
            "这是一个用于测试系统提示词预算分配的用户自定义触发条件描述文本" * 2,
            "main",
            "步骤正文",
        )

    p1 = make_plugin(
        env_root / "src1",
        "neko-plug-a",
        manifest_overrides={
            "capabilities": ["skills"],
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "bundled_skills": [
                {"slug": f"pa-{i}", "path": f"skills/pa-{i}.md", "priority": 10}
                for i in range(3)
            ],
        },
        skill_files={
            f"skills/pa-{i}.md": f'<!-- {{"title": "插件A技能{i}", "trigger": "插件A触发词描述内容测试用{i}" , "executor": "main"}} -->\n正文A{i}\n'
            for i in range(3)
        },
    )
    p2 = make_plugin(
        env_root / "src2",
        "neko-plug-b",
        manifest_overrides={
            "capabilities": ["skills"],
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "bundled_skills": [
                {"slug": f"pb-{i}", "path": f"skills/pb-{i}.md", "priority": 20}
                for i in range(3)
            ],
        },
        skill_files={
            f"skills/pb-{i}.md": f'<!-- {{"title": "插件B技能{i}", "trigger": "插件B触发词描述内容测试用{i}" , "executor": "main"}} -->\n正文B{i}\n'
            for i in range(3)
        },
    )
    for p in (p1, p2):
        d = json.loads((p / "plugin.json").read_text())
        d.pop("briefing", None)
        (p / "plugin.json").write_text(json.dumps(d))

    async def scenario():
        host = manager.PluginManager(env_root, builtins=env_root / "builtins", token=HOST_TOKEN)
        manager.set_host(host)
        await host.start()
        try:
            for pid, src in (("neko-plug-a", p1), ("neko-plug-b", p2)):
                info = await host.external("local", str(src), pid)
                await host.enable(pid, True, info["fingerprint"], confirm=True)
            idx = skills.prompt_index()
            # Total body fits within budget (header + <= 3200 chars)
            body = idx.split("\n", 1)[1]
            assert len(body) <= skills.PROMPT_INDEX_TOTAL_BUDGET
            # Both user skills and both plugins are represented
            assert "user-skill-" in body
            assert "neko-plug-a:pa-0" in body
            assert "neko-plug-b:pb-0" in body
        finally:
            await host.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. Universal Briefing: parallel gather, 3s timeout, exception isolation,
#    Daily history (?date=), Calendar, Weekly, Refresh, weekly_briefing schedule
# ---------------------------------------------------------------------------


def test_briefing_parallel_timeout_and_exception_isolation(env_root, monkeypatch):
    monkeypatch.setattr(manager, "BRIEFING_TIMEOUT", 0.15)
    ok_src = make_plugin(
        env_root / "s_ok",
        "neko-good",
        manifest_overrides={
            "capabilities": ["briefing"],
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        skill_files={},
    )
    slow_code = """
import asyncio
from backend.plugins.sdk import BriefingRequest, BriefingSection, PluginBase


class TestPlugin(PluginBase):
    async def build_briefing_section(self, request: BriefingRequest) -> BriefingSection | None:
        await asyncio.sleep(2.0)
        return BriefingSection(section_id="slow", title="Too Slow")
"""
    slow_src = make_plugin(
        env_root / "s_slow",
        "neko-slow",
        manifest_overrides={
            "capabilities": ["briefing"],
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        code=slow_code,
        skill_files={},
    )
    crash_code = """
from backend.plugins.sdk import BriefingRequest, PluginBase


class TestPlugin(PluginBase):
    async def build_briefing_section(self, request: BriefingRequest):
        raise RuntimeError("boom")
"""
    crash_src = make_plugin(
        env_root / "s_crash",
        "neko-crash",
        manifest_overrides={
            "capabilities": ["briefing"],
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        code=crash_code,
        skill_files={},
    )
    for p in (ok_src, slow_src, crash_src):
        d = json.loads((p / "plugin.json").read_text())
        d.pop("bundled_skills", None)
        (p / "plugin.json").write_text(json.dumps(d))

    async def scenario():
        host = manager.PluginManager(env_root, builtins=env_root / "builtins", token=HOST_TOKEN)
        manager.set_host(host)
        await host.start()
        try:
            for pid, src in (("neko-good", ok_src), ("neko-slow", slow_src), ("neko-crash", crash_src)):
                info = await host.external("local", str(src), pid)
                await host.enable(pid, True, info["fingerprint"], confirm=True)

            t0 = asyncio.get_running_loop().time()
            sections = await host.collect_briefing_sections(
                period_type="daily",
                period_key="2026-12-20",
                start_date="2026-12-19",
                end_date="2026-12-19",
                base_date="2026-12-20",
            )
            elapsed = asyncio.get_running_loop().time() - t0
            assert elapsed < 1.0
            assert len(sections) == 1
            assert sections[0]["plugin_id"] == "neko-good"
            assert sections[0]["badge"] == {"label": "正常", "tone": "ok"}
        finally:
            await host.close()

    asyncio.run(scenario())


def test_briefing_api_history_calendar_weekly_refresh_and_schedules(env_root, monkeypatch):
    src = make_plugin(
        env_root / "src_api",
        "neko-metrics",
        manifest_overrides={
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    )

    with TestClient(web.app) as client:
        # Install and enable plugin via HTTP API
        inst = client.post(
            "/api/plugins/install",
            headers=HOST_AUTH,
            json={"kind": "local", "location": str(src), "plugin_id": "neko-metrics"},
        )
        assert inst.status_code == 201, inst.text
        fp = inst.json()["fingerprint"]
        en = client.post(
            "/api/plugins/neko-metrics/enable",
            headers=HOST_AUTH,
            json={"fingerprint": fp},
        )
        assert en.status_code == 200, en.text

        # Skills API: list, toggle, clone
        sk_list = client.get("/api/skills", headers=HOST_AUTH)
        assert sk_list.status_code == 200
        slugs = {s["slug"] for s in sk_list.json()}
        assert "neko-metrics:daily-review" in slugs
        assert "neko-metrics:yaml-guide" in slugs

        tog = client.patch(
            "/api/skills/neko-metrics:yaml-guide/toggle",
            headers=HOST_AUTH,
            json={"enabled": False},
        )
        assert tog.status_code == 200 and tog.json()["enabled"] is False

        cl = client.post(
            "/api/skills/neko-metrics:daily-review/clone",
            headers=HOST_AUTH,
            json={},
        )
        assert cl.status_code == 200 and cl.json()["slug"] == "daily-review"

        # 1. GET /api/briefing (no args -> backwards compatible + plugin_sections)
        today_res = client.get("/api/briefing", headers=HOST_AUTH)
        assert today_res.status_code == 200, today_res.text
        today_data = today_res.json()
        assert len(today_data["plugin_sections"]) == 1
        assert today_data["plugin_sections"][0]["plugin_id"] == "neko-metrics"

        # 2. GET /api/briefing?date=YYYY-MM-DD (historical lookback)
        hist_day = (datetime.now().date() - timedelta(days=3)).isoformat()
        hist_res = client.get(f"/api/briefing?date={hist_day}", headers=HOST_AUTH)
        assert hist_res.status_code == 200
        hist_data = hist_res.json()
        assert hist_data["date"] == hist_day
        assert hist_data["is_today"] is False
        assert len(hist_data["plugin_sections"]) == 1
        expected_target = (datetime.now().date() - timedelta(days=4)).isoformat()
        assert expected_target in hist_data["plugin_sections"][0]["subtitle"]

        assert client.get("/api/briefing?date=invalid", headers=HOST_AUTH).status_code == 422

        # 3. GET /api/briefing/calendar
        cal_res = client.get(
            f"/api/briefing/calendar?month={hist_day[:7]}", headers=HOST_AUTH
        )
        assert cal_res.status_code == 200
        assert hist_day in cal_res.json()["dates"]

        # 4. GET /api/briefing/weekly
        wk_res = client.get("/api/briefing/weekly?week=2026-W50", headers=HOST_AUTH)
        assert wk_res.status_code == 200, wk_res.text
        wk_data = wk_res.json()
        assert wk_data["period_key"] == "2026-W50"
        assert wk_data["start_date"] == "2026-12-07"
        assert wk_data["end_date"] == "2026-12-13"
        assert len(wk_data["plugin_sections"]) == 1

        # 5. POST /api/briefing/refresh (daily + weekly)
        ref_d = client.post(
            "/api/briefing/refresh",
            headers=HOST_AUTH,
            json={"period_type": "daily", "period_key": hist_day},
        )
        assert ref_d.status_code == 200 and ref_d.json()["ok"] is True

        ref_w = client.post(
            "/api/briefing/refresh",
            headers=HOST_AUTH,
            json={"period_type": "weekly", "period_key": "2026-W50"},
        )
        assert ref_w.status_code == 200 and ref_w.json()["ok"] is True

        # 6. Weekly schedule creation, weekday patch, due check, and manual run
        sched = client.post(
            "/api/schedules",
            headers=HOST_AUTH,
            json={"kind": "weekly_briefing", "at": "08:30", "weekday": 0},
        )
        assert sched.status_code == 200, sched.text
        sid = sched.json()["id"]
        assert sched.json()["weekday"] == 0

        patched = client.patch(
            f"/api/schedules/{sid}",
            headers=HOST_AUTH,
            json={"weekday": 6, "at": "21:00"},
        )
        assert patched.status_code == 200
        assert patched.json()["weekday"] == 6 and patched.json()["at"] == "21:00"

        # _due respects weekday for weekly_briefing
        sunday_night = datetime(2026, 12, 20, 21, 5, tzinfo=UTC)  # Sunday (weekday=6)
        monday_night = datetime(2026, 12, 21, 21, 5, tzinfo=UTC)  # Monday (weekday=0)
        assert routines._due(patched.json(), sunday_night) is True
        assert routines._due(patched.json(), monday_night) is False

        # Manual run generates weekly message in feed + briefing_snapshots
        domain_seen = []
        monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
        monkeypatch.setattr(
            events,
            "emit_domain_event",
            lambda kind, payload: domain_seen.append((kind, payload)),
        )
        run_res = client.post(f"/api/schedules/{sid}/run", headers=HOST_AUTH)
        assert run_res.status_code == 200, run_res.text
        msg_id = run_res.json()["message_id"]
        msg = client.get(f"/api/messages/{msg_id}", headers=HOST_AUTH).json()
        assert msg["morning_briefing"]["period_type"] == "weekly"
        kinds = [s["kind"] for s in msg["morning_briefing"]["sections"]]
        assert "plugin_sections" in kinds
        assert any(kind == "briefing.weekly_ready" for kind, _ in domain_seen)


def test_plugin_host_preferences_affect_briefing_and_sync_skills(env_root):
    src = make_plugin(
        env_root / "src_prefs",
        "neko-prefs",
        manifest_overrides={
            "config_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    )

    with TestClient(web.app) as client:
        inst = client.post(
            "/api/plugins/install",
            headers=HOST_AUTH,
            json={"kind": "local", "location": str(src), "plugin_id": "neko-prefs"},
        )
        assert inst.status_code == 201, inst.text
        fp = inst.json()["fingerprint"]
        en = client.post(
            "/api/plugins/neko-prefs/enable",
            headers=HOST_AUTH,
            json={"fingerprint": fp},
        )
        assert en.status_code == 200, en.text
        body = en.json()
        assert body["host_preferences"]["briefing"]["daily_enabled"] is True
        assert body["host_preferences"]["briefing"]["weekly_enabled"] is True
        assert body["host_preferences"]["briefing"]["density"] == "detailed"
        assert len(body["bundled_skills"]) == 2
        assert all(sk["enabled"] and sk["active"] for sk in body["bundled_skills"])

        # Switch briefing density to compact and disable metrics
        pref_res = client.patch(
            "/api/plugins/neko-prefs/preferences",
            headers=HOST_AUTH,
            json={
                "briefing": {
                    "density": "compact",
                    "show_metrics": False,
                    "daily_enabled": True,
                    "weekly_enabled": False,
                },
                "views": {
                    "quick_entry_enabled": False,
                    "default_renderer": "declarative",
                },
            },
        )
        assert pref_res.status_code == 200, pref_res.text
        prefs = pref_res.json()["host_preferences"]
        assert prefs["briefing"]["density"] == "compact"
        assert prefs["briefing"]["show_metrics"] is False
        assert prefs["briefing"]["weekly_enabled"] is False
        assert prefs["views"]["quick_entry_enabled"] is False
        assert prefs["views"]["default_renderer"] == "declarative"

        # Daily briefing includes section with compact display prefs
        daily = client.get("/api/briefing", headers=HOST_AUTH).json()
        assert len(daily["plugin_sections"]) == 1
        assert daily["plugin_sections"][0]["display"]["density"] == "compact"
        assert daily["plugin_sections"][0]["display"]["show_metrics"] is False

        # Weekly briefing excludes this plugin because weekly_enabled=False
        weekly = client.get("/api/briefing/weekly?week=2026-W50", headers=HOST_AUTH).json()
        assert weekly["plugin_sections"] == []

        # Disabling daily_enabled hides cached daily section as well
        client.patch(
            "/api/plugins/neko-prefs/preferences",
            headers=HOST_AUTH,
            json={"briefing": {"daily_enabled": False}},
        )
        daily_after = client.get("/api/briefing", headers=HOST_AUTH).json()
        assert daily_after["plugin_sections"] == []

        # Toggling bundled skill reflects in both /api/plugins/{id} and /api/skills
        tog = client.patch(
            "/api/skills/neko-prefs:daily-review/toggle",
            headers=HOST_AUTH,
            json={"enabled": False},
        )
        assert tog.status_code == 200
        plugin_detail = client.get("/api/plugins/neko-prefs", headers=HOST_AUTH).json()
        by_slug = {s["slug"]: s for s in plugin_detail["bundled_skills"]}
        assert by_slug["neko-prefs:daily-review"]["enabled"] is False
        assert by_slug["neko-prefs:yaml-guide"]["enabled"] is True

        # Reject invalid preference payloads
        bad = client.patch(
            "/api/plugins/neko-prefs/preferences",
            headers=HOST_AUTH,
            json={"briefing": {"density": "huge"}},
        )
        assert bad.status_code == 400


def _enable_test_provider(client, root, plugin_id):
    source = make_plugin(
        root,
        plugin_id,
        manifest_overrides={"config_schema": {"type": "object", "properties": {}}},
    )
    installed = client.post(
        "/api/plugins/install", headers=HOST_AUTH,
        json={"kind": "local", "location": str(source), "plugin_id": plugin_id},
    )
    assert installed.status_code == 201, installed.text
    enabled = client.post(
        f"/api/plugins/{plugin_id}/enable", headers=HOST_AUTH,
        json={"fingerprint": installed.json()["fingerprint"]},
    )
    assert enabled.status_code == 200, enabled.text


def _add_digest(db, plugin_id="neko-reminders"):
    db.execute("INSERT OR IGNORE INTO plugins(id,enabled) VALUES(?,1)", (plugin_id,))
    db.execute("""INSERT INTO attention_items(
        plugin_id,item_key,revision,level,title,summary,created_at,updated_at
    ) VALUES(?,'review',1,'digest','待审阅','新项目','2026-12-20','2026-12-20')""", (plugin_id,))


@pytest.mark.parametrize("period_type", ["daily", "weekly"])
def test_briefing_backfills_only_missing_providers_and_projects_live_digest(
    env_root, monkeypatch, period_type,
):
    path = "/api/briefing" if period_type == "daily" else "/api/briefing/weekly"
    with TestClient(web.app) as client:
        _enable_test_provider(client, env_root / "providers", "neko-first")
        first = client.get(path, headers=HOST_AUTH).json()
        key = first["period_key"]
        [original] = first["plugin_sections"]
        assert original["plugin_id"] == "neko-first"
        _enable_test_provider(client, env_root / "providers", "neko-new")
        calls = []
        for pid in ("neko-first", "neko-new"):
            instance = manager.host().packages[pid].instance

            async def build(request, *, pid=pid, original_build=instance.build_briefing_section):
                calls.append(pid)
                # A separate connection must be able to acquire a writer during collection.
                with storage.database() as db:
                    db.execute("PRAGMA busy_timeout=0")
                    db.execute("BEGIN IMMEDIATE")
                return await original_build(request)

            monkeypatch.setattr(instance, "build_briefing_section", build)

        with storage.database() as db:
            _add_digest(db)
            # Before Phase 1, scheduled runs cached attention sections as provider rows.
            stale = {"plugin_id": "neko-new", "section_id": "attention", "title": "旧提醒"}
            storage.upsert_plugin_briefing_section(
                db, period_type, key, "neko-new", "attention", "旧提醒", 50, "ok", stale, key,
            )
        for _ in range(2):
            sections = client.get(path, headers=HOST_AUTH).json()["plugin_sections"]
            assert [sec["plugin_id"] for sec in sections] == ["neko-first", "neko-new", "neko-reminders"]
            assert sections[0] == original
            assert sections[-1]["highlights"] == ["待审阅 新项目"]
        assert calls == ["neko-new"]
        with storage.database() as db:
            assert not storage.list_plugin_briefing_sections(
                db, period_type, key, plugin_ids={"neko-reminders"},
            )
            db.execute("UPDATE attention_items SET status='resolved'")
        sections = client.get(path, headers=HOST_AUTH).json()["plugin_sections"]
        assert [sec["plugin_id"] for sec in sections] == ["neko-first", "neko-new"]
        assert calls == ["neko-new"]


def test_weekly_refresh_hides_cached_provider_with_weekly_disabled(env_root):
    with TestClient(web.app) as client:
        _enable_test_provider(client, env_root / "providers", "neko-metrics")
        weekly = client.get("/api/briefing/weekly", headers=HOST_AUTH).json()
        key = weekly["period_key"]
        assert [sec["plugin_id"] for sec in weekly["plugin_sections"]] == ["neko-metrics"]
        # Updating preferences clears the current weekly provider row.
        prefs = client.patch(
            "/api/plugins/neko-metrics/preferences", headers=HOST_AUTH,
            json={"briefing": {"weekly_enabled": False}},
        )
        assert prefs.status_code == 200, prefs.text
        with storage.database() as db:
            assert not storage.list_plugin_briefing_sections(db, "weekly", key)
            _add_digest(db)
        result = client.post(
            "/api/briefing/refresh", headers=HOST_AUTH,
            json={"period_type": "weekly", "period_key": key},
        )
        assert result.status_code == 200, result.text
        assert [sec["plugin_id"] for sec in result.json()["plugin_sections"]] == ["neko-reminders"]
        daily = client.get("/api/briefing", headers=HOST_AUTH).json()
        assert [sec["plugin_id"] for sec in daily["plugin_sections"]] == ["neko-metrics", "neko-reminders"]


@pytest.mark.parametrize("kind,feed_only", [("morning", True), ("morning", False), ("weekly_briefing", False)])
def test_briefing_publication_collects_outside_writer_and_merges_digest(
    env_root, monkeypatch, kind, feed_only,
):
    from neko_plugin_sdk import BriefingSection

    with TestClient(web.app) as client:
        pid = "neko-metrics"
        _enable_test_provider(client, env_root / "providers", pid)
        with storage.database() as db:
            _add_digest(db, pid)
        schedule = routines.create(routines.Schedule(kind=kind, at="08:30"))
        collected_keys = []

        async def build(request):
            with storage.database() as db:
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE attention_items SET summary='采集期间已变更'")
            collected_keys.append((request.period_type, request.period_key))
            return BriefingSection("attention", "插件数据")

        monkeypatch.setattr(manager.host().get(pid).instance, "build_briefing_section", build)
        mid = routines.run_now(schedule["id"], feed_only=feed_only)["message_id"]
        [(period_type, period_key)] = collected_keys
        with storage.database() as db:
            turn = storage.fetch_turn(db, mid)
            cached = storage.list_plugin_briefing_sections(db, period_type, period_key)
        [section] = [sec for sec in turn["morning_briefing"]["sections"] if sec["kind"] == "plugin_sections"]
        provider, reminder = section["items"]
        assert provider["title"] == "插件数据"
        assert reminder["highlights"] == ["待审阅 采集期间已变更"]
        assert provider["section_id"] != reminder["section_id"]
        assert [sec["title"] for sec in cached] == ([] if feed_only else ["插件数据"])


def test_mcp_search_returns_compact_call_schema_only_on_demand(monkeypatch):
    fn = {
        "name": "plugin__neko-demo__watch_project",
        "description": "设置项目关注级别",
        "parameters": {
            "type": "object",
            "properties": {
                "revision": {"type": "integer", "minimum": 1, "description": "版" * 100},
                "level": {"type": "string", "enum": ["off", "decisions"], "default": "off"},
                "tags": {"type": "array", "items": {"type": "string", "pattern": "^[a-z]+$"}},
            },
            "required": ["revision", "level"],
            "additionalProperties": False,
        },
    }
    monkeypatch.setattr(app_mcp, "_plugin_schemas", lambda: [{"function": fn}])
    exposed = {tool.name for tool in app_mcp.list_mcp_tools({"plugin_only": True})}
    assert exposed == {"search_tools", "invoke_app_tool"}
    result = app_mcp.execute_mcp_call("search_tools", {"query": "关注级别"}, {})
    [tool] = result["tools"]
    assert tool == {
        "name": fn["name"], "description": fn["description"], "required": ["revision", "level"],
        "parameters": {
            "revision": {"type": "integer", "minimum": 1, "description": "版" * 60},
            "level": {"type": "string", "enum": ["off", "decisions"]},
            "tags": {"type": "array", "items": {"type": "string", "pattern": "^[a-z]+$"}},
        },
    }
    assert app_mcp._search_secondary_tools("watch_project", {fn["name"]}, plugin_only=True) == []


def test_mcp_search_bounds_tool_count_and_wire_size():
    def schemas(parameters):
        return [{"function": {"name": f"tool_{i:02}", "parameters": parameters}} for i in range(12)]

    find = app_mcp._search_secondary_tools
    compact = find("tool", set(), plugin_only=True, plugin_schemas=schemas({}))
    assert len(compact) == 10
    large = find("tool", set(), plugin_only=True, plugin_schemas=schemas({"properties": {
        "level": {"type": "string", "enum": ["x" * 1000]},
        **{f"param_{i}": {"type": "string", "description": "详" * 300} for i in range(50)},
    }}))
    assert large
    assert app_mcp._json_size(large) <= 2000
    assert large[0]["truncated"] is True
    assert large[0]["parameters"]["level"] == {"type": "string", "truncated": True}
