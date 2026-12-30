import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from ipaddress import IPv4Interface
from types import SimpleNamespace

import pytest

from backend import app as web
from backend.core import storage
from backend.ops import doctor
from backend.plugins import secrets


def test_read_only_and_five_redaction_layers(batch_a_home, monkeypatch):
    monkeypatch.setenv("AGENT_TOKEN", "local-doctor-token")
    monkeypatch.delenv("OLLAMA_EMBED_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_FAST_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_STRONG_MODEL", raising=False)
    monkeypatch.setattr(doctor, "_selection", lambda: ("codex", "default"))
    monkeypatch.setattr(
        doctor.providers,
        "probe",
        lambda name, **kw: {"status": "ready" if name == "codex" else "not_installed"},
    )
    (batch_a_home / "secrets.json").write_text(
        json.dumps({"STT_API_KEY": "file-private-value"})
    )
    (batch_a_home / "secrets.json").chmod(0o644)
    storage.set_settings({"web_search_tavily_api_key": "setting-private-value"})
    secrets.register("doctor-test", ["plugin-private-value"])
    protected = "NEVER EXPOSE PRIVATE CHAT"
    log = batch_a_home / "server.log"
    log.write_text(
        "\n".join(
            ["INFO:     Application startup complete."] * 20
            + [
                "Neko listening on [::]:8000 (auth=auto, lan_reachable=false)",
                f"ERROR: {protected}",
                "ERROR: Exception in ASGI application",
            ]
        )
    )
    with storage.database() as db:
        db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'','2026-01-01',0)",
            (protected,),
        )
    tracked = [
        file
        for file in batch_a_home.rglob("*")
        if file.is_file() and not file.name.endswith(("-wal", "-shm"))
    ]
    before = {file: file.read_bytes() for file in tracked}
    try:
        values, logs = doctor._diagnostic_material(batch_a_home)
        values_to_check = [
            "local-doctor-token",
            "file-private-value",
            "setting-private-value",
            "plugin-private-value",
            "sk-Jd29xK94WZu782hd3A9bcv",
            "reader@example.com",
            "13812345678",
            "192.168.1.20",
            "host.example.net",
            "secrets.json.example.net",
            "2001:db8::7",
            "::ffff:192.168.1.20",
            str(batch_a_home),
        ]
        safe = doctor._redact(" | ".join(values_to_check), batch_a_home, values)
        assert not any(value in safe for value in values_to_check)
        assert "$AGENT_HOME" in safe and "192.168.x.x" in safe
        assert len(logs) == 15 and logs[-2:] == [
            "Neko listener started",
            "Server reported a request error",
        ]

        async def check():
            view = doctor.ServerView({"host": "127.0.0.1"}, True, None, True)
            return await doctor.Doctor().inspect(view=view)

        result = asyncio.run(check())
        assert protected not in json.dumps(result, ensure_ascii=False)
        assert "Application startup complete" in result["assistant_prompt"]
        assert "Neko listener started" in result["assistant_prompt"]
        system = next(card for card in result["tech"] if card["id"] == "system")
        for text in (system["reason"], result["assistant_prompt"]):
            assert "credentials=secrets.json" in text
            assert "file-private-value" not in text and "[::]:8000" not in text
        memory = next(card for card in result["human"] if card["id"] == "memory")
        # A CLI-only install has search but no consented auxiliary route.
        assert memory["status"] == "warn" and "关键词" in memory["message"]
        assert before == {file: file.read_bytes() for file in tracked}
        assert not (batch_a_home / "runtime").exists()
    finally:
        secrets.register("doctor-test", [])


def test_parallel_deadline_singleflight_and_force_cooldown(batch_a_home, monkeypatch):
    slow = []

    def no_response(*args, **kw):
        slow.append(1)
        time.sleep(2.2)
        return {"status": "ready"}

    monkeypatch.setattr(doctor.providers, "probe", no_response)
    offset = [0]
    monkeypatch.setattr(
        doctor, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0])
    )

    async def check():
        start = time.monotonic()
        view = doctor.ServerView(None, False, None, True)
        core = doctor.Doctor()
        abandoned = asyncio.create_task(core.get(view=view))
        await asyncio.sleep(0)
        pending = [asyncio.create_task(core.get(view=view)) for _ in range(4)]
        abandoned.cancel()
        await asyncio.gather(abandoned, return_exceptions=True)
        reports = await asyncio.gather(*pending)
        assert all(item is reports[0] for item in reports)
        assert time.monotonic() - start < 3 and len(slow) == 2
        assert await core.get(view=view, force=True) is reports[0]
        offset[0] = 4
        assert await core.get(view=view) is reports[0]
        monkeypatch.setattr(
            doctor.providers, "probe", lambda name, **kw: {"status": "not_installed"}
        )
        fresh = await core.get(view=view, force=True)
        assert fresh is not reports[0]
        offset[0] = 15
        assert await core.get(view=view) is not fresh

    asyncio.run(check())


def test_device_only_receives_human_view_without_writes(batch_a_client, monkeypatch):
    service = web.app.state.devices
    token = service.redeem(service.issue()["code"], "phone", "ios")["token"]
    calls = []

    def unexpected(*a, **kw):
        calls.append(1)
        raise AssertionError("doctor authentication must not write a last-seen record")

    monkeypatch.setattr(service, "_touch_locked", unexpected)

    async def check():
        async with batch_a_client(
            token, peer="192.0.2.30", host="home.example.com"
        ) as phone:
            device_result = await phone.post(
                "/api/system/doctor", json={"force": False}
            )
            assert device_result.status_code == 200, device_result.text
            assert set(device_result.json()) == {
                "mode",
                "human",
                "status",
                "duration_ms",
            }
            assert device_result.headers["cache-control"] == "no-store"
        async with batch_a_client() as host:
            host_result = await host.post("/api/system/doctor", json={"force": True})
            assert (
                "assistant_prompt" in host_result.json()
                and "tech" in host_result.json()
            )
            assert host_result.json()["human"] == device_result.json()["human"]
        async with batch_a_client(
            None, peer="192.0.2.30", host="home.example.com"
        ) as unknown:
            assert (await unknown.post("/api/system/doctor")).status_code == 401
        assert not calls

    asyncio.run(check())


@pytest.mark.slow
def test_server_ctl_offline_exit_codes(batch_a_home):
    env = {
        **os.environ,
        "PERSONAL_AGENT_HOME": str(batch_a_home),
        "DSH_BIN": "not-an-executable",
        "CODEX_BIN": "",
        "CLAUDE_BIN": "",
        "AGY_BIN": "",
    }
    for key in (
        "OLLAMA_FAST_MODEL",
        "OLLAMA_STRONG_MODEL",
        "OLLAMA_EMBED_MODEL",
        "NEKO_PUBLIC_URL",
    ):
        env.pop(key, None)
    command = [
        sys.executable,
        "-m",
        "backend.ops.server_ctl",
        "doctor",
        "--offline",
        "--json",
    ]
    clean = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    result = json.loads(clean.stdout)
    assert result["mode"] == "offline" and result["status"] == "warn"
    assert not (batch_a_home / "runtime").exists()
    assert not (batch_a_home / "agent.sqlite3-wal").exists()
    assert not (batch_a_home / "agent.sqlite3-shm").exists()
    copy = subprocess.run(
        [*command[:-1], "--copy-prompt"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert copy.returncode == 0, copy.stdout + copy.stderr
    assert copy.stdout.startswith("请协助排查 Neko。以下是只读诊断")
    assert "- system [warn]:" in copy.stdout
    assert "assistant_prompt" not in copy.stdout
    (batch_a_home / "agent.sqlite3").rename(batch_a_home / "missing.sqlite3")
    error = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert error.returncode == 1
    assert json.loads(error.stdout)["status"] == "error"
    assert not (batch_a_home / "agent.sqlite3").exists()


@pytest.mark.parametrize("large", [False, True])
def test_library_scopes_handler_to_quick_check(batch_a_home, monkeypatch, large):
    if large:
        with storage.database() as db:
            db.execute("CREATE TABLE padding(payload BLOB)")
            db.execute("INSERT INTO padding VALUES (zeroblob(?))", (51 * doctor.MIB,))
    assert ((batch_a_home / "agent.sqlite3").stat().st_size > 50 * doctor.MIB) == large
    storage.set_settings({"codex_model": "test-model"})
    readonly = doctor._readonly_database
    queries = []
    handlers = []

    @contextmanager
    def observe(*args, **kwargs):
        with readonly(*args, **kwargs) as db:

            class Connection:
                def execute(self, sql, *args):
                    queries.append(sql)
                    return db.execute(sql, *args)

                def set_progress_handler(self, handler, n):
                    handlers.append((handler is not None, n))
                    db.set_progress_handler(handler, n)

            yield Connection()

    monkeypatch.setattr(doctor, "_readonly_database", observe)
    integrity, check, fts, _, models = doctor._library(batch_a_home)
    if large:
        assert (integrity, check) == (None, "light_large_database")
        assert queries[0] == "PRAGMA schema_version" and handlers == []
        assert all("quick_check" not in query for query in queries)
    else:
        assert (integrity, check) == (True, "quick_check")
        assert handlers == [(True, 500), (False, 0)]
    assert fts and models["codex_model"] == "test-model"


@pytest.mark.parametrize(
    ("available", "state", "severity"),
    [(None, "unknown", "warn"), (False, "unavailable", "error"), (True, "ready", "ok")],
)
def test_doctor_distinguishes_unloaded_and_unavailable_plugins(
    batch_a_home, available, state, severity
):
    provider = "private.extension"
    view = doctor.ServerView(None, False, None, True)
    data = {
        "selection": (provider, "default"),
        "plugins_providers": {}
        if available is None
        else {provider: {"health": {"available": available}, "models": ["default"]}},
    }
    report = doctor._report(batch_a_home, view, data, mode="online", duration=0)
    human = next(item for item in report["human"] if item["id"] == "models")
    tech = next(item for item in report["tech"] if item["id"] == "models")
    assert human["status"] == tech["status"] == severity
    assert f"selected=extension; active={state}" in tech["reason"]
    assert provider not in report["assistant_prompt"]


def test_legacy_lan_client_cannot_run_doctor(batch_a_client, monkeypatch):
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", IPv4Interface("192.168.33.2/24"))

    async def check():
        async with batch_a_client(
            None, peer="192.168.33.3", host="192.168.33.2"
        ) as client:
            assert (await client.get("/api/search/quick")).status_code == 200
            response = await client.post("/api/system/doctor")
            assert response.status_code == 403
            assert "系统体检需要主机或已配对设备访问" == response.json()["detail"]

    asyncio.run(check())
    assert web.app.state.doctor is None
