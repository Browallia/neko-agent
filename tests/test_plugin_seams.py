"""Integration tests for universal plugin seams: HTTP, workbench UI assets, navigation and attention inbox."""

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import attention, config, events, storage
from backend.plugins import manager, package_store
from backend.plugins.http import ManagedStream
from backend.plugins.manifest import load_manifest

PLUGIN = "/api/plugins/sample"
BASE = PLUGIN + "/api"
AUTH = {"Authorization": "Bearer local-test"}
SECRET = "sk-" + "test1234" * 3


@pytest.fixture
def root(monkeypatch, tmp_path, init_test_db):
    data = tmp_path / "data"
    data.mkdir()
    for obj in (storage, config):
        monkeypatch.setattr(obj, "ROOT", data)
    monkeypatch.setattr(storage, "MEM", data / "memory")
    monkeypatch.setitem(web.app.state._state, "auth_token", None)
    monkeypatch.setattr(web, "_SYNCED_TOKEN", "")
    monkeypatch.setattr(web, "TOKEN", "local-test")
    init_test_db()
    with storage.database() as db:
        db.execute("UPDATE schedules SET enabled=0")
    return data


@pytest.fixture
def sample(root, tmp_path, monkeypatch):
    folder = tmp_path / "builtins" / "sample"
    (folder / "ui").mkdir(parents=True)
    monkeypatch.setattr(manager, "BUILTINS", folder.parent)
    manifest = dict(
        schema_version="1.0",
        id="sample",
        name="Example",
        description="Example",
        version="1.0.0",
        author=dict(name="Test"),
        license="MIT",
        min_pa_version="1.2.0",
        runtime=dict(type="python_inproc", entry="plugin:Example", timeout_sec=1),
        capabilities=["api", "attention", "ui_slots"],
        permissions=["secrets:own", "storage:own", "attention:publish"],
        config_schema={
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "key": {"type": "string", "x-secret": True},
            },
        },
        ui_slots=[
            dict(
                slot="workspace.nav",
                id="demo",
                route_hash="#demo",
                label="Demo",
                entry="ui/workbench.js",
                style="ui/workbench.css",
            )
        ],
    )
    (folder / "plugin.json").write_text(json.dumps(manifest))
    (folder / "ui/workbench.js").write_text(
        "export default (sdk) => function Demo() { return sdk.React.createElement('div', null, 'demo'); };\n"
    )
    (folder / "ui/workbench.css").write_text(".demo-workbench { display: block; }\n")
    (folder / "plugin.py").write_text("""
import asyncio
import json
from threading import Event
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect
from backend.plugins.sdk import PluginBase

class Example(PluginBase):
    def _state(self):
        path = self.ctx.data_dir / "state.json"
        if path.is_file():
            return json.loads(path.read_text())
        return {"revision": 1, "gate": None}

    def _save(self, state):
        self.ctx.data_dir.mkdir(parents=True, exist_ok=True)
        (self.ctx.data_dir / "state.json").write_text(json.dumps(state))
        return state

    async def on_load(self):
        state = self._state()
        gate = state.get("gate")
        self.ctx.set_nav_badge(
            count=1 if gate and gate.get("status") == "open" else 0,
            label="待拍板" if gate and gate.get("status") == "open" else "",
        )

    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        state = self._state()
        gate = state.get("gate")
        if item_key != "gate:demo" or not gate or expected_revision != state["revision"]:
            return False
        state = self._save(
            {
                "revision": state["revision"] + 1,
                "gate": {
                    **gate,
                    "status": "approved"
                    if mode in {"option", "custom", "delegate"}
                    else "changes_requested",
                    "resolution_mode": mode,
                    "option_id": option_id,
                },
            }
        )
        self.ctx.set_nav_badge(count=0, label="")
        return True

    def get_api_router(self):
        self.started = Event()
        self.closed = Event()
        router = APIRouter()

        @router.get("/")
        def main():
            state = self._state()
            return dict(value=self.ctx.secrets.get("key", ""), **state)

        @router.post("/gate")
        def open_gate(payload: dict):
            state = self._state()
            if payload.get("expected_revision") != state["revision"]:
                raise HTTPException(409, "stale revision")
            state = self._save(
                {
                    "revision": state["revision"] + 1,
                    "gate": dict(
                        id="g",
                        status="open",
                        options=payload.get("options", [dict(id="yes", label="Ship")]),
                    ),
                }
            )
            self.ctx.set_nav_badge(count=1, label="待拍板")
            self.ctx.attention.upsert(
                "gate:demo",
                revision=state["revision"],
                level="decision",
                title="Deploy",
                decision=dict(
                    questions=[
                        dict(
                            id="q1",
                            prompt="Ready?",
                            options=[
                                dict(
                                    id="choice_0",
                                    label=state["gate"]["options"][0]["label"],
                                )
                            ],
                        )
                    ]
                ),
            )
            return state

        @router.post("/gate/resolve")
        def resolve_gate(payload: dict):
            state = self._state()
            if payload.get("expected_revision") != state["revision"]:
                raise HTTPException(409, "stale revision")
            state = self._save(
                {
                    "revision": state["revision"] + 1,
                    "gate": {**(state.get("gate") or {}), "status": payload["status"]},
                }
            )
            self.ctx.set_nav_badge(count=0, label="")
            self.ctx.attention.resolve("gate:demo", revision=state["revision"])
            return state

        @router.put("/item/{number}")
        def item(number: int):
            raise HTTPException(409, dict(number=number, secret=self.ctx.secrets["key"]))

        @router.get("/binary")
        def binary():
            return Response(b"\\x89PNG\\r\\n\\x1a\\n\\xff\\xd8", media_type="image/png")

        @router.get("/download")
        def download(text: bool = False):
            path = self.ctx.data_dir / ("sample.txt" if text else "sample.bin")
            secret = self.ctx.secrets["key"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((secret + "\\n").encode() if text else bytes([255, 0, 128]))
            return FileResponse(path, filename=path.name, headers={"x-note": secret})

        @router.get("/untyped")
        def untyped(stream: bool = False):
            data = bytes([255, 0, 128])
            return StreamingResponse(iter([data])) if stream else Response(data)

        @router.get("/bad-json")
        def bad_json():
            return Response(
                b"{invalid " + self.ctx.secrets["key"].encode(),
                media_type="Application/JSON ; charset=utf-8",
            )

        @router.get("/slow")
        async def slow():
            await asyncio.Event().wait()

        @router.get("/disconnect")
        async def disconnect():
            async def body():
                yield "first"
                raise ClientDisconnect()
            return StreamingResponse(body())

        @router.get("/live")
        async def stream(end: bool = False):
            async def body():
                try:
                    yield self.ctx.secrets["key"][:5]
                    yield self.ctx.secrets["key"][5:] + "\\n"
                    yield "sk-" + "test1234"
                    yield "test1234" * 2 + "\\n"
                    self.started.set()
                    if end:
                        await asyncio.sleep(1.05)
                        yield "end"
                    else:
                        await asyncio.Event().wait()
                finally:
                    self.closed.set()
            return StreamingResponse(body(), media_type="text/plain")

        return router
""")
    return folder


def activate(api):
    assert api.patch(
        PLUGIN + "/config",
        json={"config": {"tag": "keep", "key": "private-value"}},
    ).is_success
    response = api.post(PLUGIN + "/enable")
    assert response.json()["status"] == "active", response.text
    return manager.host().get("sample")


def test_disabled_workbench_assets_and_reactivation(sample):
    (sample / "ui/undeclared.js").write_text("export default () => null;\n")
    with TestClient(web.app, headers=AUTH) as api:
        assert api.get(BASE).json() == {"detail": "插件未启用或不存在"}
        assert api.get(BASE).status_code == 404
        assert api.get(PLUGIN + "/ui/ui/workbench.js").status_code == 404
        assert api.get(PLUGIN).json()["workspace_nav"] == []
        package = activate(api)
        nav = api.get(PLUGIN).json()["workspace_nav"][0]
        assert nav["id"] == "demo" and nav["route_hash"] == "#demo"
        assert nav["entry"] == "ui/workbench.js" and nav["style"] == "ui/workbench.css"
        assert nav["isolation"] == "trusted_esm"
        assert nav["fingerprint"] == package.fingerprint
        js = api.get(PLUGIN + "/ui/ui/workbench.js")
        css = api.get(PLUGIN + "/ui/ui/workbench.css")
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]
        assert js.headers["x-content-type-options"] == "nosniff"
        assert css.status_code == 200 and "text/css" in css.headers["content-type"]
        assert api.get(PLUGIN + "/ui/ui/undeclared.js").status_code == 404
        assert api.get(PLUGIN + "/ui/plugin.py").status_code == 404
        assert api.post(PLUGIN + "/disable").json()["workspace_nav"] == []
        assert api.get(PLUGIN + "/ui/ui/workbench.js").status_code == 404
        assert api.get(BASE).status_code == 404


@pytest.mark.parametrize("tier,limit", [("sandbox_iframe", 1024 * 1024), ("trusted_esm", 512 * 1024)])
def test_workbench_tier_asset_limits_and_stale_fingerprint(sample, tier, limit):
    manifest_file = sample / "plugin.json"
    manifest = json.loads(manifest_file.read_text())
    manifest.update(schema_version="2.0", min_pa_version="1.4.0")
    if tier == "trusted_esm":
        manifest["ui_slots"][0]["isolation"] = tier
    manifest_file.write_text(json.dumps(manifest))
    entry = sample / "ui/workbench.js"
    entry.write_bytes(b" " * (limit + 1))
    with pytest.raises(ValueError, match="工作台资源文件过大"):
        load_manifest(sample)
    entry.write_bytes(b" " * limit)
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)
        nav, = api.get(PLUGIN).json()["workspace_nav"]
        assert nav["isolation"] == tier
        url = PLUGIN + "/ui/ui/workbench.js"
        assert api.get(url, params={"fingerprint": "stale"}).status_code == 409
        response = api.get(url, params={"fingerprint": package.fingerprint})
        assert response.status_code == 200
        assert len(response.content) == limit


def test_shared_asset_uses_stricter_tier_in_any_manifest_order(sample):
    manifest = json.loads((sample / "plugin.json").read_text())
    manifest.update(schema_version="2.0", min_pa_version="1.4.0")
    sandbox, = manifest["ui_slots"]
    trusted = {**sandbox, "id": "other", "route_hash": "#other", "isolation": "trusted_esm"}
    for slots in ([sandbox, trusted], [trusted, sandbox]):
        manifest["ui_slots"] = slots
        assets = package_store.workbench_assets(manifest)
        assert assets["ui/workbench.js"][1] == assets["ui/workbench.css"][1] == 512 * 1024


def gate(api, rev, option="yes"):
    response = api.post(
        BASE + "/gate",
        json=dict(
            expected_revision=rev,
            options=[dict(id=option, label="Ship")],
        ),
    )
    assert response.is_success, response.text
    with storage.database() as db:
        row = db.execute(
            "SELECT * FROM attention_items WHERE level='decision'"
        ).fetchone()
        assert row["status"] == "open"
        card = storage.fetch_turn(db, row["chat_message_id"])["decision"]
        assert card["attention_source"]["revision"] == rev + 1
        return row["chat_message_id"]


def test_main_chat_and_workspace_close_each_other(sample):
    with TestClient(web.app, headers=AUTH) as api:
        activate(api)
        mid = gate(api, 1, option="上线")
        assert api.get(PLUGIN).json()["workspace_nav"][0]["badge_count"] == 1
        item, = api.get("/api/pending-decisions").json()["items"]
        body = dict(
            provider="local",
            text="Ship",
            decision_reply=dict(
                message_id=mid, mode="option", answers=[dict(option_id="choice_0")],
                item_uid=item["item_uid"], expected_version=item["state_version"],
                idempotency_key="plugin-approval",
            ),
        )
        assert api.post(PLUGIN + "/disable").is_success
        denied = api.post("/api/chat/send", json=body)
        assert denied.status_code == 409 and "未启用" in denied.text
        assert api.get(f"/api/messages/{mid}").json()["decision"]["status"] == "pending"
        activate(api)
        accepted = api.post("/api/chat/send", json=body)
        assert accepted.is_success, accepted.text
        ack = accepted.json()["turn"]
        assert (
            ack["resolved_decision_turn"]["decision"]["resolution"]["reply_message_id"]
            == ack["id"]
        )
        assert api.get(BASE).json()["gate"]["status"] == "approved"
        assert (
            api.get(f"/api/messages/{mid}").json()["decision"]["resolution"]["mode"]
            == "option"
        )
        retry = api.post("/api/chat/send", json=body)
        assert retry.status_code == 200
        assert retry.json()["turn"]["id"] == ack["id"]
        body["decision_reply"]["idempotency_key"] = "another-device"
        stale = api.post("/api/chat/send", json=body)
        assert stale.status_code == 409
        assert stale.json()["detail"]["current_version"] == item["state_version"] + 1
        assert api.get(PLUGIN).json()["workspace_nav"][0]["badge_count"] == 0
        second = gate(api, 3)
        assert api.post(
            f"/api/messages/{second}/decision/dismiss", json={"mode": "dismiss"}
        ).is_success
        assert (
            api.get(BASE).json()["gate"]["status"] == "changes_requested"
        )
        third = gate(api, 5)
        assert api.post(
            BASE + "/gate/resolve",
            json=dict(
                expected_revision=6,
                status="approved",
            ),
        ).is_success
        assert (
            api.get(f"/api/messages/{third}").json()["decision"]["status"] == "resolved"
        )
        with storage.database() as db:
            assert (
                db.execute(
                    "SELECT status FROM attention_items WHERE level='decision'"
                ).fetchone()[0]
                == "resolved"
            )


def test_followup_coalescing_digest_and_backpressure(root):
    async def scenario():
        inbox = attention.AttentionInbox("demo")
        with storage.database() as db:
            db.execute("INSERT INTO plugins(id,enabled) VALUES('demo',1)")
        for level in ("badge", "digest", "followup"):
            assert inbox.upsert(
                level, revision=1, level=level, title="update", facts={"msg": SECRET}
            )
            assert not inbox.upsert(level, revision=1, level=level, title="retry")
        inbox.upsert(
            "followup",
            revision=2,
            level="followup",
            title="new",
            facts={"msg": "</plugin_attention> " + SECRET},
        )
        inbox.upsert("second", revision=2, level="followup", title="cancel")
        assert not inbox.resolve("second", revision=1)
        assert inbox.resolve("second", revision=2)
        await asyncio.sleep(0)
        inbox.flush()
        with storage.database() as db:
            assert len(attention.digest_sections(db)) == 1
            rows = db.execute(
                "SELECT content FROM messages WHERE system_record=1 AND steer_status='done'"
            ).fetchall()
            assert len(rows) == 1
            text = rows[0][0]
            assert SECRET not in text and "new" in text and "cancel" not in text
            assert (
                '<plugin_attention plugin="demo">' in text
                and text.count("</plugin_attention>") == 1
            )
        entry = events.subscribe()
        try:
            q = entry[1]
            for _ in range(200):
                q.put_nowait({})
            events.publish_plugin_event(
                "demo", "diff", dict(msg=SECRET), droppable=True
            )
            events.publish_plugin_event("demo", "done", dict(msg=SECRET))
            await asyncio.sleep(0)
            assert q.qsize() == 201
            for _ in range(200):
                q.get_nowait()
            event = q.get_nowait()
            assert event["event"] == "done" and SECRET not in str(event)
        finally:
            events.unsubscribe(entry)
            inbox.close()

    asyncio.run(scenario())

@pytest.mark.parametrize("shutdown", [True, False])
def test_stream_lifetime_and_api_status(sample, shutdown):
    url = "/api/plugins/sample/api"
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)
        instance = package.instance
        assert instance.ctx.runtime is None and instance.ctx.attention is not None
        assert "private-value" not in api.get(url).text
        result = api.put(url + "/item/2")
        assert result.status_code == 409 and result.json()["detail"]["number"] == 2
        assert "private-value" not in result.text
        assert api.get(url + "/disconnect").text == "first"
        assert not package.active_streams and not package.failures
        if not shutdown:
            response = api.get(url + "/live?end=true")
            assert response.text == "[已脱敏]\n[已脱敏]\nend"
            instance.started.clear()
            instance.closed.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(api.get, url + "/live")
            assert instance.started.wait(timeout=4)
            assert package.active_streams
            if shutdown:
                events.begin_shutdown()
            else:
                assert api.post("/api/plugins/sample/disable").is_success
            assert "private-value" not in pending.result(timeout=4).text
        assert instance.closed.wait(timeout=2)
        assert not package.active_streams and not package.failures


@pytest.mark.parametrize("shutdown", [False, True])
def test_stream_can_be_cancelled_during_response_start(sample, shutdown):
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)

        async def scenario():
            frames = []
            pulled = []

            async def body():
                pulled.append(True)
                yield b"unexpected"

            async def send(frame):
                frames.append(frame)
                if frame["type"] == "http.response.start":
                    (pump,) = package.active_streams
                    if shutdown:
                        events.begin_shutdown()
                        # Only shutdown (not the test timeout) should cancel the pump.
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(asyncio.shield(pump), timeout=2)
                    else:
                        await manager.host().enable("sample", False)
                    assert pump.cancelled()

            stream = ManagedStream(
                manager.host(), package, package.instance, StreamingResponse(body())
            )
            await stream.stream_response(send)
            assert not pulled
            assert [frame["type"] for frame in frames] == [
                "http.response.start",
                "http.response.body",
            ]
            assert frames[-1]["body"] == b"" and not frames[-1]["more_body"]
            assert not package.active_streams and not package.failures

        api.portal.call(scenario)


def test_file_response_preserves_downloads_and_redacts_text(sample):
    with TestClient(web.app, headers=AUTH) as api:
        activate(api)
        url = f"{BASE}/download"
        download = api.get(url)
        assert download.status_code == 200 and download.content == bytes([255, 0, 128])
        assert download.headers["content-disposition"] == (
            'attachment; filename="sample.bin"'
        )
        assert download.headers["content-length"] == "3"
        assert "private-value" not in download.headers["x-note"]

        partial = api.get(url, headers={"Range": "bytes=1-2"})
        assert partial.status_code == 206 and partial.content == bytes([0, 128])
        assert partial.headers["content-range"] == "bytes 1-2/3"

        text = api.get(url, params={"text": True}, headers={"Range": "bytes=0-2"})
        assert text.status_code == 200 and text.text == "[已脱敏]\n"
        assert "content-range" not in text.headers and "accept-ranges" not in text.headers


def test_refresh_builtin_preserves_config_and_approval(sample):
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)
        original = package.fingerprint
    (sample / "new.txt").write_text("first")
    with TestClient(web.app, headers=AUTH) as api:
        package = manager.host().get("sample")
        assert (
            package.instance
            and package.fingerprint != original
            and package.config["tag"] == "keep"
        )
        assert package.official
        (package.source / "new.txt").write_text("local")
        local = api.post("/api/plugins/sample/reload").json()
        assert local["requires_trust"]
        assert api.post(
            "/api/plugins/sample/enable", json={"fingerprint": local["fingerprint"]}
        ).json()["enabled"]
    (sample / "new.txt").write_text("second")
    with TestClient(web.app, headers=AUTH):
        assert (package.source / "new.txt").read_text() == "local"
    manifest = load_manifest(sample)
    for route in ("#../bad", "#plugins", "#wiki"):
        manifest["ui_slots"][0]["route_hash"] = route
        (sample / "plugin.json").write_text(json.dumps(manifest))
        with pytest.raises(ValueError):
            load_manifest(sample)


def test_external_metadata_excludes_package_from_builtin_sync(sample):
    with TestClient(web.app, headers=AUTH):
        installed = manager.host().get("sample").source
    metadata = installed / ".install_meta.json"
    metadata.write_text(json.dumps({"kind": "local", "location": str(sample)}))
    (sample / "new.txt").write_text("upstream")
    with TestClient(web.app, headers=AUTH):
        assert not manager.host().get("sample").official
        assert metadata.exists() and not (installed / "new.txt").exists()


def test_ordinary_api_respects_package_timeout(sample):
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)
        for stream in (True, False):
            assert api.get(f"{BASE}/untyped", params={"stream": stream}).content == bytes([255, 0, 128])
        assert api.get("/api/plugins/sample/api/binary").content == b"\x89PNG\r\n\x1a\n\xff\xd8"
        bad = api.get("/api/plugins/sample/api/bad-json")
        assert bad.status_code == 200 and "private-value" not in bad.text
        assert api.get("/api/plugins/sample/api/slow").status_code == 502
        assert package.failures == 1
        assert not package.calls and not package.active_streams


def test_review_hardening_guards(sample, root, monkeypatch):
    # 1. runtime_codex_provider requires exact integer host_pid; validate_codex_provider blocks .. & symlinks.
    runtime_dir = root / "runtime"
    runtime_dir.mkdir(mode=0o700, exist_ok=True)
    reg = runtime_dir / "codex_provider.json"
    catalog = root / "models.json"
    catalog.write_text('{"models":[]}')
    payload = {"name": "bridge", "base_url": "http://127.0.0.1:22690", "model_catalog_json": "models.json"}
    reg.write_text(json.dumps(payload))
    reg.chmod(0o600)
    assert config.runtime_codex_provider() is None
    reg.write_text(json.dumps({**payload, "host_pid": True}))
    assert config.runtime_codex_provider() is None
    reg.write_text(json.dumps({**payload, "host_pid": os.getpid()}))
    assert config.runtime_codex_provider() is not None
    assert config.validate_codex_provider({**payload, "model_catalog_json": "../escape.json"}) is None
    sym = root / "sym.json"
    sym.symlink_to(catalog)
    assert config.validate_codex_provider({**payload, "model_catalog_json": "sym.json"}) is None

    assert config.validate_codex_provider({**payload, "model_catalog_json": str(catalog.resolve())})
    alias = root / "alias"
    alias.symlink_to(runtime_dir, target_is_directory=True)
    nested = root.resolve() / "alias" / "subdir" / "catalog.json"
    assert config.validate_codex_provider({**payload, "model_catalog_json": str(nested)}) is None

    # 2. attention_source card submits even when unconfigured main chat provider would fail.
    monkeypatch.setattr(web, "DEEPSEEK_API_KEY", "", raising=False)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    with TestClient(web.app, headers=AUTH) as api:
        activate(api)
        mid = gate(api, 1, option="yes")
        accepted = api.post(
            "/api/chat/send",
            json=dict(
                provider="deepseek",
                text="Approve",
                decision_reply=dict(message_id=mid, mode="option", answers=[dict(option_id="choice_0")]),
            ),
        )
        assert accepted.is_success, accepted.text

@pytest.mark.real_storage_init
def test_attention_fts_rebuild_and_upgrade_keep_user_quotes_and_legacy_reply(root):
    raw = '<plugin_attention plugin="demo">quotedpayload</plugin_attention>'
    with storage.database() as db:
        system, user = [db.execute(
            "INSERT INTO messages(content,reply,created_at,archived,system_record) VALUES(?, 'publicreply', 'now', 0, ?)",
            (raw, flag),
        ).lastrowid for flag in (1, 0)]
        storage.sync_message_fts(db, system, raw, "publicreply")
        storage.sync_message_fts(db, user)

    def matching(token):
        with storage.database() as db:
            return {r[0] for r in db.execute("SELECT rowid FROM message_fts WHERE message_fts MATCH ?", (token,))}

    assert matching("quotedpayload") == {user}
    with storage.database() as db:
        db.execute("DROP TABLE message_fts")
    storage.init()
    assert matching("quotedpayload") == {user}
    assert matching("publicreply") == {system, user}
    with storage.database() as db:
        db.execute("UPDATE message_fts SET content='quotedpayload' WHERE rowid=?", (system,))
        db.execute("DELETE FROM message_fts WHERE rowid=?", (user,))
    storage.init()
    assert matching("quotedpayload") == {user}
    assert matching("publicreply") == {system, user}


def test_followup_revision_dedup_and_reopen(root):
    async def scenario():
        inbox = attention.AttentionInbox("demo")

        async def send(revision, proof):
            assert inbox.upsert("done", revision=revision, title="verified", level="followup", facts={"proof": proof})
            await asyncio.sleep(0)
            inbox.flush()

        def count():
            with storage.database() as db:
                return db.execute("SELECT count(*) FROM messages WHERE system_record=1").fetchone()[0]

        await send(1, "a")
        await send(3, "a")
        assert count() == 1
        assert not inbox.resolve("done", revision=2)
        await send(4, "b")
        assert count() == 2
        assert inbox.resolve("done", revision=5)
        await send(6, "b")
        assert count() == 3
        inbox.close()

    asyncio.run(scenario())


def test_history_attention_is_display_only_and_does_not_reclassify_user_quotes(root):
    items = [
        dict(title="#279", summary="web", deep_link="#inbox/abc-123", facts=dict(receipts=["one", 42, "two"])),
        dict(title="other", deep_link="javascript:alert(1)", facts=dict(receipts=False)),
        dict(title="访谈", facts=dict(source_label=" 产品\n 上线 ", status_label="好" * 50, private="secret")),
    ]
    raw = 'internal\n<plugin_attention plugin="demo">' + json.dumps(items) + "</plugin_attention>"
    with storage.database() as db:
        def insert(system, content):
            return db.execute(
                "INSERT INTO messages(content, reply, created_at, archived, system_record) VALUES(?, 'reply', 'now', 0, ?)",
                (content, system),
            ).lastrowid

        mid = insert(1, raw)
        turn = storage.fetch_turn(db, mid)
        assert turn["content"] == "" and turn["reply"] == "reply"
        assert turn["attention_cards"] == [
            dict(title="#279", summary="web", deep_link="#inbox/abc-123", receipts=["one", "two"]),
            dict(title="other", summary="", receipts=[]),
            dict(title="访谈", summary="", receipts=[], source_label="产品 上线", status_label="好" * 40),
        ]
        assert storage.fetch_turn(db, insert(0, raw))["content"] == raw
        broken = storage.fetch_turn(db, insert(1, raw.replace("[{", "!")))
        assert not broken["content"] and broken["attention_cards"][0]["title"] == "插件提醒"


def test_custom_codex_provider_bypasses_exhausted_native_subscription_quota(root, monkeypatch):
    from backend.runtime import subtasks

    catalog = root / "custom-models.json"
    catalog.write_text(json.dumps({"models": [{"slug": "gpt-4.1", "visibility": "list", "supported_reasoning_levels": [{"effort": "medium"}]}]}))
    codex_home = root / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-4.1"\nmodel_reasoning_effort = "medium"\n')
    runtime_dir = root / "runtime"
    runtime_dir.mkdir(mode=0o700, exist_ok=True)
    reg = runtime_dir / "codex_provider.json"
    reg.write_text(json.dumps({
        "name": "custom-bridge",
        "base_url": "http://127.0.0.1:22690",
        "model_catalog_json": str(catalog),
        "http_headers": {"X-Example-Surface": "codex"},
        "host_pid": os.getpid(),
    }))
    reg.chmod(0o600)
    monkeypatch.setenv("PERSONAL_AGENT_CODEX_HOME", str(codex_home))
    monkeypatch.setattr(config, "CODEX_BIN", "/usr/bin/true")
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda provider: provider == "codex")

    assert subtasks.resolve_route("codex", "gpt-4.1", "修复 bug", "code") == ("codex", "gpt-4.1", None)
    assert subtasks.resolve_route("codex", "default", "修复 bug", "code") == ("codex", "gpt-4.1", None)

    (codex_home / "config.toml").unlink()
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "gpt-4.1")
    assert subtasks.resolve_route("codex", "default") == ("codex", "gpt-4.1", None)
    monkeypatch.setattr(subtasks, "routes", lambda: {"agy": ["a"], "codex": ["default"]})
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: True)
    assert subtasks.resolve_route("agy") == ("codex", "gpt-4.1", "agy")


def test_catalog_allows_system_alias_but_not_user_symlinks(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    mount.mkdir()
    alias = tmp_path / "home"
    alias.symlink_to(mount, target_is_directory=True)
    user = alias / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    models = user / "models"
    models.mkdir()
    catalog = models / "catalog.json"
    catalog.write_text("{}")

    def validate(path):
        return config.validate_codex_provider(dict(
            name="bridge", base_url="https://example.org", model_catalog_json=str(path),
        ))

    assert validate(catalog)
    (user / "linked").symlink_to(models, target_is_directory=True)
    assert validate(user / "linked" / catalog.name) is None
    (alias / "linked.json").symlink_to(catalog)
    assert validate(alias / "linked.json") is None


def test_runtime_invoke_does_not_declare_a_provider(sample):
    path = sample / "plugin.json"
    manifest = json.loads(path.read_text())
    manifest["min_pa_version"] = "1.2.0"
    manifest["permissions"].append("runtime:invoke")
    path.write_text(json.dumps(manifest))
    assert "runtime_provider" not in load_manifest(sample)["capabilities"]

    for permission in ("runtime:provider", "runtime:codex_profile"):
        path.write_text(json.dumps({**manifest, "permissions": [*manifest["permissions"], permission]}))
        with pytest.raises(ValueError, match="runtime_provider requires"):
            load_manifest(sample)

    manifest["permissions"].append("runtime:provider")
    manifest["capabilities"].append("runtime_provider")
    path.write_text(json.dumps(manifest))
    assert "runtime:invoke" in load_manifest(sample)["permissions"]


def test_followups_never_enter_main_execution_even_on_restart(root, monkeypatch):
    from backend.agent import compaction, harness
    from backend.api.chat import recover_chat_state

    def unexpected(*args, **kwargs):
        pytest.fail("a plugin followup touched main chat execution")

    for obj, names in (
        (web, ("model_text", "_effective_auto_provider")),
        (storage, ("previous_interrupted_images",)),
        (compaction, ("prepare_turn_rotation", "pending_handoff_for_prompt", "mark_handoff_consumed")),
        (harness, ("assemble_prompt",)),
    ):
        for name in names:
            monkeypatch.setattr(obj, name, unexpected)

    with storage.database() as db:
        prior = db.execute(
            "INSERT INTO messages (content,reply,created_at,archived) VALUES('private','已停止生成','now',0)"
        ).lastrowid
        db.execute("INSERT INTO attachments(message_id,mime,data) VALUES(?,'image/png',?)", (prior, b"private"))
        db.execute("""INSERT INTO model_handoffs (from_provider,from_model,to_provider,to_model,created_at)
                      VALUES ('codex','a','codex','b','now')""")
        for status in ("queued", "running"):
            db.execute(
                "INSERT INTO messages(content,reply,created_at,archived,system_record,steer_status) VALUES(?,'','now',0,1,?)",
                ('legacy\n<plugin_attention plugin="demo">[{"title":"Legacy"}]</plugin_attention>', status),
            )
        user = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived,steer_status)
               VALUES('<plugin_attention plugin="demo">quoted by user</plugin_attention>','','now',0,'queued')"""
        ).lastrowid

    async def scenario():
        subscriber = events.subscribe()
        inbox = attention.AttentionInbox("demo")
        try:
            assert inbox.upsert("fresh", revision=1, level="followup", title="Newest")
            await asyncio.sleep(0)
            inbox.flush()
            await asyncio.sleep(0)
            assert subscriber[1].get_nowait()["type"] == "message"
        finally:
            inbox.close()
            events.unsubscribe(subscriber)

    asyncio.run(scenario())
    recover_chat_state()
    with storage.database() as db:
        assert [r[0] for r in db.execute("SELECT id FROM messages WHERE steer_status='queued'")] == [user]
        reminders = [storage.fetch_turn(db, r[0]) for r in db.execute(
            "SELECT id FROM messages WHERE system_record=1 ORDER BY id"
        )]
        assert [r["attention_cards"][0]["title"] for r in reminders] == ["Legacy", "Legacy", "Newest"]
        assert all(r["steer_status"] == "done" and not r["reply"] and not r["attachments"] for r in reminders)
        assert all(not list(web.generate_events(r, False, "codex")) for r in reminders)
        assert db.execute("SELECT consumed FROM model_handoffs").fetchone()[0] == 0
        assert db.execute("SELECT data FROM attachments WHERE message_id=?", (prior,)).fetchone()[0] == b"private"


@pytest.mark.parametrize("feature", ["api", "attention", "workspace.nav", "runtime:invoke"])
def test_workbench_feature_requires_accurate_host_floor(sample, monkeypatch, feature):
    from backend.plugins import manifest as validator

    path = sample / "plugin.json"
    data = json.loads(path.read_text())
    data["capabilities"] = []
    data["permissions"] = ["secrets:own", "storage:own"]
    slots = data.pop("ui_slots")
    if feature == "workspace.nav":
        data["capabilities"] = ["ui_slots"]
        data["ui_slots"] = slots
    elif feature == "runtime:invoke":
        data["permissions"].append(feature)
    else:
        data["capabilities"] = [feature]
        if feature == "attention":
            data["permissions"].append("attention:publish")
    path.write_text(json.dumps({**data, "min_pa_version": "1.1.0"}))
    with pytest.raises(ValueError, match="min_pa_version.*1.2.0"):
        load_manifest(sample)
    path.write_text(json.dumps(data))
    assert load_manifest(sample)["min_pa_version"] == "1.2.0"
    monkeypatch.setattr(validator, "HOST_VERSION", "1.1.0")
    with pytest.raises(ValueError, match="宿主版本过低"):
        load_manifest(sample)


def test_attention_declaration_cannot_implicitly_grant_permission(sample):
    path = sample / "plugin.json"
    data = json.loads(path.read_text())
    for field, name in (("capabilities", "attention"), ("permissions", "attention:publish")):
        path.write_text(json.dumps({**data, field: [v for v in data[field] if v != name]}))
        with pytest.raises(ValueError, match="attention:publish"):
            load_manifest(sample)


def test_plugin_receipt_is_display_only_and_redacted(sample, monkeypatch):
    async def resolve(*args, **kwargs):
        return {"ok": True, "feedback": "已交给项目核查 " + SECRET + "。"*500}

    monkeypatch.setattr(web, "accept_chat", lambda *args: pytest.fail("unexpected model run"))
    with TestClient(web.app, headers=AUTH) as api:
        package = activate(api)
        monkeypatch.setattr(package.instance, "resolve_attention_decision", resolve)
        mid = gate(api, 1)
        reply = api.post("/api/chat/send", json=dict(
            provider="local", text="Ship", decision_reply=dict(
                message_id=mid, mode="option", answers=[dict(option_id="choice_0")],
            ),
        )).json()["turn"]
        assert reply["reply"].startswith("已交给项目核查")
        assert len(reply["reply"]) <= 300 and SECRET not in reply["reply"]
        assert not reply.get("steer_status")
        with storage.database() as db:
            assert "plugin:attention" in storage.turn_taint_sources(db, reply["id"])
