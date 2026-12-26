import asyncio
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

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
    (batch_a_home / "secrets.json").chmod(0o600)
    storage.set_settings({"web_search_tavily_api_key": "setting-private-value"})
    secrets.register("doctor-test", ["plugin-private-value"])
    protected = "NEVER EXPOSE PRIVATE CHAT"
    log = batch_a_home / "server.log"
    log.write_text(
        "\n".join(
            ["INFO:     Application startup complete."] * 20
            + [f"ERROR: {protected}", "ERROR: Exception in ASGI application"]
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
            str(batch_a_home),
        ]
        safe = doctor._redact(" | ".join(values_to_check), batch_a_home, values)
        assert not any(value in safe for value in values_to_check)
        assert "$AGENT_HOME" in safe and "192.168.x.x" in safe
        assert len(logs) == 15 and logs[-1] == "Server reported a request error"

        async def check():
            view = doctor.ServerView({"host": "127.0.0.1"}, True, None, True)
            return await doctor.Doctor().inspect(view=view)

        result = asyncio.run(check())
        assert protected not in json.dumps(result, ensure_ascii=False)
        assert "Application startup complete" in result["assistant_prompt"]
        memory = next(card for card in result["human"] if card["id"] == "memory")
        assert memory["status"] == "ok" and "关键词" in memory["message"]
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
    (batch_a_home / "agent.sqlite3").rename(batch_a_home / "missing.sqlite3")
    error = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert error.returncode == 1
    assert json.loads(error.stdout)["status"] == "error"
    assert not (batch_a_home / "agent.sqlite3").exists()
