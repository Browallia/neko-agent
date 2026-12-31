import base64
import json
import os
import stat
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import agent, cli_chat, compaction, tool_schemas, tools
from backend.api.chat import ChatExecution, ChatScheduler
from backend.core import config, devices, events, file_lock, media, storage
from backend.runtime import app_mcp, continuations, runners, subtask_review, subtasks
from backend.safety.policy import SafetyContext, safety_context

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ioAAAAASUVORK5CYII=")


@pytest.fixture
def house(tmp_path, monkeypatch, init_test_db):
    root = tmp_path / ".agent"
    root.mkdir()
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(config, "PROJECT_ROOT", workspace)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "TOKEN", "media-test-master")
    monkeypatch.setattr(subtask_review, "submit", lambda *_, **__: None)
    monkeypatch.setattr(subtasks.semantic_router, "classify_subtask_completion", lambda _: None)
    registry = devices.Devices()
    monkeypatch.setattr(web.app.state, "devices", registry, raising=False)
    init_test_db()
    return root, workspace


def message(status="done"):
    with storage.database() as db:
        return db.execute(
            "INSERT INTO messages(content,reply,created_at,steer_status,archived) VALUES('画图','',?,?,0)",
            (subtasks.now(), status),
        ).lastrowid


def view(mid):
    with storage.database() as db:
        return storage.fetch_turn(db, mid)


def import_image(path, mid, **kwargs):
    with media.stage_image(
        str(path), workdir=config.PROJECT_ROOT, allowed_roots=media.source_roots(), **kwargs,
    ) as image, storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        return media.commit_image(db, image, message_id=mid)


def task(mid, workdir):
    with storage.database() as db:
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,
                 started_at,status,delivery_mode,workdir)
               VALUES(?,'图片','生成图片','codex','test',?,?,'running','callback',?)""",
            (mid, subtasks.now(), subtasks.now(), str(workdir)),
        ).lastrowid


@pytest.mark.parametrize(("data", "expected"), [
    (PNG, ("image/png", 1, 1)),
    (bytes.fromhex("ffd8ffc0000b080004000301011100ffd9"), ("image/jpeg", 3, 4)),
    (bytes.fromhex("ffd8ff01ffd2ffc3000b080004000301011100ffd9"), ("image/jpeg", 3, 4)),
    (bytes.fromhex("ffd8ffc9000b080004000301011100ffd9"), ("image/jpeg", 3, 4)),
    (bytes.fromhex("47494638396103000400800000"), ("image/gif", 3, 4)),
    (bytes.fromhex("5249464612000000574542505650384c050000002f02c0000000"), ("image/webp", 3, 4)),
    (bytes.fromhex("5249464611000000574542505650384c050000002f02c0000000"), ("image/webp", 3, 4)),
    (bytes.fromhex("524946461600000057454250565038580a00000000000000020000030000"), ("image/webp", 3, 4)),
    (bytes.fromhex("524946461600000057454250565038200a0000001000009d012a03000400"), ("image/webp", 3, 4)),
])
def test_bitmap_headers(data, expected):
    assert media.bitmap_info(data) == expected


def test_import_blocks_unsafe_sources_and_invalid_bitmaps(house, monkeypatch):
    root, workspace = house
    mid = message()
    good = workspace / "good.png"
    good.write_bytes(PNG)
    outside = root / "outside.png"
    outside.write_bytes(PNG)
    secret = workspace / ".git"
    secret.mkdir()
    (secret / "good.png").write_bytes(PNG)
    link = workspace / "link.png"
    link.symlink_to(outside)
    directory_link = workspace / "dir"
    directory_link.symlink_to(workspace, target_is_directory=True)
    private = workspace / "credentials"
    private.mkdir()
    (private / "good.png").write_bytes(PNG)
    fifo = workspace / "pipe.png"
    os.mkfifo(fifo)
    for path in [
        "../project/good.png", "https://localhost/good.png", "bad\0.png",
        outside, secret / "good.png", link, directory_link / "good.png", private / "good.png", fifo,
    ]:
        with pytest.raises(media.MediaError):
            import_image(path, mid)

    for content in (
        b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>',
        b"<html>fake image</html>",
        PNG[:16] + struct.pack(">II", 65535, 65535) + PNG[24:],
        PNG[:16] + struct.pack(">II", 10000, 10000) + PNG[24:],
    ):
        good.write_bytes(content)
        with pytest.raises(media.MediaError):
            import_image(good, mid)
    with good.open("wb") as f:
        f.truncate(media.MAX_IMAGE_BYTES + 1)
    with pytest.raises(media.MediaError, match="30 MiB"):
        import_image(good, mid)
    good.write_bytes(PNG)
    with monkeypatch.context() as patch:
        patch.setattr(media.os, "getuid", lambda: good.stat().st_uid + 1)
        with pytest.raises(media.MediaError, match="当前用户"):
            import_image(good, mid)
    assert not view(mid).get("reply_media")


def test_snapshot_deduplicates_and_enforces_limit_and_cleanup(house, monkeypatch):
    root, workspace = house
    mid, other = message(), message()
    path = workspace / "test.png"
    path.write_bytes(PNG)
    first = import_image(path, mid, caption="/home/someone/preview.png")
    assert first == import_image(path, mid)
    second = import_image(path, other)
    assert first["id"] != second["id"]
    assert first["caption"] == "~/preview.png"
    stored, = (root / "media").glob("*/*.png")
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert stat.S_IMODE(stored.parent.stat().st_mode) == 0o700
    for value in range(3):
        path.write_bytes(PNG + bytes([value]))
        import_image(path, mid)
    path.write_bytes(PNG + b"extra")
    with pytest.raises(media.MediaError, match="4 张"):
        import_image(path, mid)
    with pytest.raises(RuntimeError), media.stage_image(
        str(path), workdir=workspace, allowed_roots=media.source_roots(),
    ) as image, storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        media.commit_image(db, image, message_id=other)
        raise RuntimeError("rollback")
    assert len(list((root / "media").glob("*/*.png"))) == 4
    monkeypatch.setattr(config, "read_toml_config", lambda: {"reply_media": {"max_bytes": len(PNG) + 1}})
    media.cleanup()
    assert len(list((root / "media").glob("*/*.png"))) == 1
    assert len(view(mid)["reply_media"]) == 4
    with storage.database() as db:
        db.execute("DELETE FROM messages WHERE id IN (?,?)", (mid, other))
    media.cleanup()
    assert not list((root / "media").glob("*/*.png"))


def test_authorized_api_reads_snapshot_handles_etag_revocation_and_link(house):
    root, workspace = house
    source = workspace / "snapshot.png"
    source.write_bytes(PNG)
    item = import_image(source, message())
    source.unlink()
    endpoint = "/api/media/" + item["id"]
    master = {"Authorization": "Bearer media-test-master"}
    registry = web.app.state.devices
    pairing = registry.redeem(registry.issue()["code"], "Browser", "web")
    device = {"Authorization": f"Bearer {pairing['token']}"}
    client = TestClient(web.app, base_url="http://localhost")
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint + "?token=media-test-master").status_code == 401
    result = client.get(endpoint, headers=device)
    assert result.status_code == 200
    assert result.content == PNG
    assert result.headers["content-type"] == "image/png"
    assert result.headers["x-content-type-options"] == "nosniff"
    assert result.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert client.get(endpoint, headers={**device, "If-None-Match": result.headers["etag"]}).status_code == 304
    registry.revoke(pairing["id"])
    assert client.get(endpoint, headers=device).status_code == 401
    stored, = (root / "media").glob("*/*.png")
    source.write_bytes(PNG)
    stored.unlink()
    stored.symlink_to(source)
    assert client.get(endpoint, headers=master).status_code == 404


def test_attach_tool_mcp_event_and_steer_migration(house, monkeypatch):
    root, workspace = house
    current, target = message("running"), message("queued")
    source = (root / "outputs") / "preview.png"
    source.parent.mkdir()
    source.write_bytes(PNG)
    assert "attach_reply_image" in tool_schemas.MCP_DISCOVERY_TOOLS
    assert "attach_reply_image" in tool_schemas.API_CORE_TOOLS
    assert "示意图" in tool_schemas.TOOL_HINTS["attach_reply_image"]
    assert "attach_reply_image" not in {tool.name for tool in app_mcp.list_mcp_tools({})}
    assert "attach_reply_image" in {tool.name for tool in app_mcp.list_mcp_tools({"core_tools": ["attach_reply_image"]})}
    log = root / "events.jsonl"
    context = root / "context.json"
    context.write_text(json.dumps({"events_file": str(log), "turn": {"id": current}}))
    # Model a main-chat MCP process, even when pytest itself is run by a subtask.
    env = {**os.environ, "PERSONAL_AGENT_HOME": str(root), "NEKO_APP_CONTEXT_FILE": str(context)}
    for key in ("NEKO_SUBTASK_ID", "PA_SAFETY_SECRET", "PA_SAFETY_SECRET_FILE", "PA_SAFETY_HOOK_URL"):
        env.pop(key, None)
    worker = subprocess.run(
        [sys.executable, "-c", """
import json
from backend.runtime import app_mcp
ctx = app_mcp._load_context()
assert any(t['name'] == 'attach_reply_image' for t in app_mcp.execute_mcp_call(
    'search_tools', {'query': '发图 image'}, ctx)['tools'])
print(json.dumps(app_mcp.execute_mcp_call('invoke_app_tool', {
    'name': 'attach_reply_image', 'arguments': {'path': __import__('sys').argv[1]},
}, ctx)))
""", str(source)],
        env=env,
        check=True, capture_output=True, text=True,
    )
    attached = json.loads(worker.stdout)
    assert attached["ok"], attached
    event = json.loads(log.read_text().splitlines()[-1])
    assert event["reply_media"] == attached["media"]
    assert event["arguments"] == {}
    assert view(current)["reply_media"] == [attached["media"]]
    published = []
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))
    execution = ChatExecution(current, current, None)
    execution.safety = SafetyContext(message_id=current)
    scheduler = ChatScheduler(SimpleNamespace(), None, None, None)
    scheduler._commit(execution, [target])
    assert execution.steered_requests == execution.steered_texts == [view(target)["content"]]
    assert execution.reply_message_id == execution.safety.message_id == target
    assert published[-1][0] == "chat_steered"
    assert published[-1][2]["turn"]["reply_media"] == [attached["media"]]
    assert not view(current).get("reply_media")
    source.write_bytes(PNG + b"new")
    updates = []
    with safety_context(SafetyContext(message_id=current, emit_event=updates.append)):
        ok, result, _, _ = tools.execute_tool("attach_reply_image", {"path": str(source)}, {"id": current})
    assert ok, result
    assert updates == [{"reply_media": result["media"]}]
    assert view(target)["reply_media"] == [attached["media"], result["media"]]


def test_callback_imports_before_redaction_and_uses_fresh_artifacts(house):
    root, workspace = house
    output = root / "outputs"
    output.mkdir()
    explicit = output / "explicit.png"
    fallback = output / "new image.png"
    stale = output / "stale.png"
    unrelated = workspace / "fixture.png"
    edited = workspace / "edited.png"
    for index, file in enumerate((explicit, fallback, stale, unrelated, edited)):
        file.write_bytes(PNG + bytes([index]))
    os.utime(stale, (time.time() - 3600,) * 2)
    mid = message()
    tid = task(mid, workspace)
    first = f"<closeout>\nstatus: done\nimages: {explicit} | 图注\n</closeout>"
    combined = runners._aggregate_turn_outputs(
        [first, "补充交付。\n<closeout>\nstatus: done\nanswer: 可查看界面预览。\n</closeout>"],
        workdir=str(output),
    )
    subtasks.finish(tid, 1, "done", combined)
    explicit.unlink()
    with storage.database() as db:
        callback = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        images = storage.fetch_turn(db, callback)["reply_media"]
    assert [(img["name"], img["caption"]) for img in images] == [("explicit.png", "图注")]
    client = TestClient(web.app)
    assert client.get(f"/api/media/{images[0]['id']}", headers={"Authorization": "Bearer media-test-master"}).content == PNG + b"\0"

    tid = task(mid, workspace)
    subtasks.record_step(tid, 1, {"kind": "file_edit", "status": "done", "title": "编辑 edited.png", "files": ["edited.png"]})
    subtasks.finish(tid, 1, "done", f"""
<closeout>
status: done
images: 无
artifacts: `{fallback}` 对比图；{stale}；{unrelated}；edited.png
</closeout>
""")
    with storage.database() as db:
        callback = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        assert [img["name"] for img in storage.fetch_turn(db, callback)["reply_media"]] == ["new image.png", "edited.png"]


def test_resumed_native_chat_includes_image_only_callback(house):
    _, workspace = house
    source = workspace / "callback.png"
    source.write_bytes(PNG)
    previous = message()
    tid = task(previous, workspace)
    callback = message()
    with storage.database() as db:
        db.execute("UPDATE messages SET callback_subtask_id=? WHERE id=?", (tid, callback))
    attached = import_image(source, callback, caption="子任务图注")

    first = message()
    callbacks, revisions = cli_chat._collect_pending_callbacks(
        last_mid=previous, current_mid=first, seen_cb_revs={},
    )

    assert set(revisions) == {callback}
    assert revisions[callback]["rev"] == 0 and revisions[callback]["media"]
    assert len(callbacks) == 1
    assert "[助手附图：callback.png (1×1)｜子任务图注]" in callbacks[0]["content"]

    cli_chat._save_native_session("codex", "media-test", "test-thread", first, revisions)
    _, last_mid, seen = cli_chat._load_native_session_meta("codex", "media-test")
    assert (last_mid, seen) == (first, revisions)
    current = message()
    assert cli_chat._collect_pending_callbacks(
        last_mid=last_mid, current_mid=current, seen_cb_revs=seen,
    ) == ([], seen)

    with storage.database() as db:
        db.execute("UPDATE reply_media SET caption=? WHERE id=?", ("更新图注", attached["id"]))
    [update], updated = cli_chat._collect_pending_callbacks(
        last_mid=last_mid, current_mid=current, seen_cb_revs=seen,
    )
    assert "[助手附图：callback.png (1×1)｜更新图注]" in update["content"]
    assert updated[callback]["rev"] == seen[callback]["rev"]
    assert updated[callback]["media"] != seen[callback]["media"]
    assert str(source) not in callbacks[0]["content"]


@pytest.mark.parametrize("explicit_forward", [False, True])
def test_continuation_delivers_pending_images_after_original_disappears(house, explicit_forward):
    _, workspace = house
    source = workspace / "before.png"
    source.write_bytes(PNG)
    mid = message()
    tid = task(mid, workspace)
    plan = continuations.schedule(mid, continuations.Schedule(wait_for_subtask_ids=[tid], instruction="汇总材料"))
    subtasks.finish(tid, 1, "done", f"<closeout>\nimages: {source}\nanswer: 可查看预览。\n</closeout>")
    source.unlink()
    _, turn = continuations.next_turn()
    assert plan["id"] == turn["continuation_meta"]["plan_id"]
    ref, = turn["_continuation_context"]["images"]
    ready_mid = turn["id"]
    with storage.database() as db:
        assert db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0] is None
        db.execute("UPDATE messages SET reply='材料已汇总' WHERE id=?", (ready_mid,))
    if explicit_forward:
        ok, result, _, _ = tools.execute_tool("attach_reply_image", {"media_id": ref["id"]}, {"id": ready_mid})
        assert ok, result
    snapshot = continuations.finish_delivery(plan["id"], ready_mid)
    assert [item["name"] for item in snapshot["reply_media"]] == ["before.png"]


def test_history_and_both_compression_paths_have_only_text_metadata(house, monkeypatch):
    _, workspace = house
    source = workspace / "sketch.png"
    source.write_bytes(PNG)
    mid = message()
    import_image(source, mid, caption="草图")
    with storage.database() as db:
        context = storage.context_messages(db, "system", "user", None)
    assert any("[助手附图：sketch.png (1×1)｜草图]" in item["content"] for item in context)
    assert str(source) not in json.dumps(context)
    assert base64.b64encode(PNG).decode() not in json.dumps(context)

    seen = []
    monkeypatch.setattr(compaction.deepseek, "summarize_context", lambda _, text, __: seen.append(text) or "")
    result = compaction.compact_session(force=True, use_llm=True)
    assert result["compacted"]
    assert "sketch.png (1×1)" in seen[0]
    with storage.database() as db:
        assert "[助手附图：sketch.png (1×1)" in db.execute("SELECT summary FROM session_compactions").fetchone()[0]


def test_mcp_media_event_reaches_chat_meta_before_reply_is_finished(house, monkeypatch):
    import asyncio

    from backend.api.chat import chat_lock, start_chat
    from backend.knowledge import organizer

    _, workspace = house
    source = workspace / "live.png"
    source.write_bytes(PNG)
    mid = message("running")
    attached = import_image(source, mid)
    received = []

    def publish(kind, subject, payload=None):
        if subject == mid:
            received.append((kind, payload))

    def stream_round(*_, **__):
        yield {"mcp_tool_event": {
            "name": "attach_reply_image", "ok": True, "summary": "已附加图片",
            "reply_media": attached,
        }}
        yield {"round_end": {"content": "实时发图完成", "tool_calls": []}}

    monkeypatch.setattr(events, "publish", publish)
    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream_round)
    monkeypatch.setattr(compaction, "maybe_auto_compact", lambda **_: None)
    monkeypatch.setattr(organizer, "submit", lambda _: None)
    monkeypatch.setattr(web.app.state, "chat_scheduler", None, raising=False)

    async def run():
        lock = chat_lock(web.app)
        await lock.acquire()
        turn = view(mid)
        worker = start_chat(web.app, lock, turn, lambda: web.generate_events(turn, False, "codex"))
        await worker
        await asyncio.wait_for(lock.acquire(), timeout=3)
        lock.release()

    asyncio.run(run())
    meta = next(payload for kind, payload in received if kind == "chat_meta" and "reply_media" in payload)
    assert meta["reply_media"] == attached
    assert received[-1][0] == "chat_done"
    assert received[-1][1]["turn"]["reply_media"] == [attached]


def test_configured_roots_and_system_aliases_keep_inner_symlinks_blocked(house, monkeypatch):
    root, workspace = house
    home = workspace.parent / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outside = workspace.parent / "pictures"
    outside.mkdir()
    image = outside / "approved.png"
    image.write_bytes(PNG)
    private = home / ".ssh"
    private.mkdir()
    (private / "secret.png").write_bytes(PNG)
    hidden_alias = home / "bad"
    hidden_alias.symlink_to(private)
    allowed_alias = home / "album"
    allowed_alias.symlink_to(outside)
    ancestor = home / "mount"
    ancestor.symlink_to(workspace.parent)
    inner = outside / "inner.png"
    inner.symlink_to(image)
    temporary = workspace.parent / "shared"
    temporary.mkdir()
    tmp_alias = workspace.parent / "system-tmp"
    tmp_alias.symlink_to(temporary)
    (temporary / "preview.png").write_bytes(PNG)
    (temporary / "nested").symlink_to(private)
    monkeypatch.setattr(media.tempfile, "gettempdir", lambda: str(tmp_alias))
    (root / "config.toml").write_text(
        "[reply_media]\nallowed_roots = " + json.dumps(
            ["/", "~", "~/", "~/.ssh", str(root), str(hidden_alias), str(allowed_alias),
             str(ancestor / "pictures"), "relative/path"]
        )
    )
    roots = media.source_roots()
    assert roots[allowed_alias] == roots[ancestor / "pictures"] == outside
    assert roots[tmp_alias] == temporary
    assert not {home, private, hidden_alias, root}.intersection(roots)
    mid = message()
    assert import_image(allowed_alias / image.name, mid)["name"] == image.name
    assert import_image(ancestor / "pictures" / image.name, mid)["name"] == image.name
    assert import_image(tmp_alias / "preview.png", message())["name"] == "preview.png"
    for path in (allowed_alias / inner.name, tmp_alias / "nested" / "secret.png", hidden_alias / "secret.png"):
        with pytest.raises(media.MediaError):
            import_image(path, mid)


def test_staging_releases_sqlite_writer_and_new_attempt_replaces_pending(house, monkeypatch):
    root, workspace = house
    mid = message()
    tid = task(mid, workspace)
    sources = [workspace / f"preview-{i}.png" for i in range(5)]
    for i, source in enumerate(sources):
        source.write_bytes(PNG + bytes([i]))
    with storage.database() as db:
        for source in sources[:4]:
            with media.stage_image(str(source), allowed_roots=media.source_roots(), workdir=workspace) as image:
                media.commit_image(db, image, subtask_id=tid)
        db.execute("UPDATE subtasks SET attempt=2 WHERE id=?", (tid,))
    original = media.stage_image

    @contextmanager
    def check_lock(*args, **kwargs):
        with original(*args, **kwargs) as image, storage.database() as other:
            other.execute("PRAGMA busy_timeout=0")
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE messages SET reply='并发写入' WHERE id=?", (mid,))
        with original(*args, **kwargs) as image:
            yield image

    monkeypatch.setattr(media, "stage_image", check_lock)
    subtasks.finish(tid, 2, "done", f"<closeout>\nimages: {sources[-1]}\n</closeout>")
    with storage.database() as db:
        callback = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        assert [image["name"] for image in storage.fetch_turn(db, callback)["reply_media"]] == [sources[-1].name]
        assert not media.pending_images(db, [tid])
    assert view(mid)["reply"] == "并发写入"
    assert not list((root / "media").glob("*/.import-*"))


def test_cancellation_during_staging_abandons_files(house, monkeypatch):
    root, workspace = house
    source = workspace / "render.png"
    source.write_bytes(PNG)
    tid = task(message(), workspace)
    original = media.stage_image

    @contextmanager
    def cancel_during_stage(*args, **kwargs):
        with original(*args, **kwargs) as image:
            subtasks.cancel(tid)
            yield image

    monkeypatch.setattr(media, "stage_image", cancel_during_stage)
    subtasks.finish(tid, 1, "done", f"<closeout>\nimages: {source}\n</closeout>")
    with storage.database() as db:
        assert db.execute("SELECT status FROM subtasks WHERE id=?", (tid,)).fetchone()[0] == "cancelled"
        assert not media.pending_images(db, [tid])
    assert not any(path.is_file() for path in (root / "media").glob("*/*"))


def test_cleanup_protects_live_stages_and_deferred_images(house, monkeypatch):
    root, workspace = house
    source = workspace / "old.png"
    source.write_bytes(PNG)
    mid = message()
    dead, held = task(mid, workspace), task(mid, workspace)
    old = "2001-01-01T00:00:00+00:00"
    plan = continuations.schedule(mid, continuations.Schedule(wait_for_subtask_ids=[held], instruction="交付图片"))
    for tid in (dead, held):
        with media.stage_image(
            str(source), allowed_roots=media.source_roots(), workdir=workspace,
        ) as stage, storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            media.commit_image(db, stage, subtask_id=tid)
            db.execute("UPDATE subtasks SET status='cancelled',finished_at=?,runner_meta=? WHERE id=?",
                       (old, json.dumps({"delivery_deferred_by_plans": [plan["id"] if tid == held else -1]}), tid))
        source.write_bytes(PNG + b"held")
    day, = (root / "media").iterdir()
    abandoned = day / (".import-" + "a" * 32)
    fresh = day / (".import-" + "b" * 32)
    inflight = day / (".import-" + "c" * 32)
    for file in (abandoned, fresh, inflight):
        file.touch()
    old = time.time() - 3600
    for file in (abandoned, inflight):
        os.utime(file, (old, old))
    monkeypatch.setattr(config, "read_toml_config", lambda: {"reply_media": {"max_bytes": 0}})
    with inflight.open("rb") as active:
        file_lock.lock_fd(active.fileno(), blocking=True)
        media.cleanup()
        assert inflight.exists()
    assert fresh.exists() and not abandoned.exists()
    with storage.database() as db:
        assert not media.pending_images(db, [dead])
        ref, = media.pending_images(db, [held])
        assert (root / "media" / ref["rel_path"]).exists()
    media.cleanup()
    assert not inflight.exists()


def test_pending_reference_and_inactive_or_background_tool_are_rejected(house):
    _, workspace = house
    source = workspace / "pending.png"
    source.write_bytes(PNG)
    active, completed = message("running"), message()
    tid = task(completed, workspace)
    with media.stage_image(
        str(source), allowed_roots=media.source_roots(), workdir=workspace,
    ) as image, storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        pending = media.commit_image(db, image, subtask_id=tid)
    client = TestClient(web.app)
    assert client.get(
        "/api/media/" + pending["id"], headers={"Authorization": "Bearer media-test-master"},
    ).status_code == 404
    assert not tools.execute_tool("attach_reply_image", {"media_id": pending["id"]}, {"id": active})[0]
    assert not tools.execute_tool("attach_reply_image", {"path": str(source)}, {"id": completed})[0]
    with safety_context(SafetyContext(scope_type="subtask", message_id=active)):
        assert not tools.execute_tool("attach_reply_image", {"path": str(source)}, {"id": active})[0]
    assert not app_mcp.execute_mcp_call(
        "attach_reply_image", {"path": str(source)}, {"turn": {"id": active, "subtask_id": tid}},
    )["ok"]


def test_mcp_relative_paths_use_router_workspace_then_subtask_workdir(house, monkeypatch):
    root, workspace = house
    cli_workspace = root / "outputs"
    cli_workspace.mkdir()
    monkeypatch.setattr(config, "router_workspace", lambda: cli_workspace)
    monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(workspace))
    (cli_workspace / "from-cli.png").write_bytes(PNG)
    (workspace / "from-project.png").write_bytes(PNG + b"fallback")
    mid = message("running")
    ctx = {"turn": {"id": mid}}
    for name in ("from-cli.png", "from-project.png"):
        reply = app_mcp.execute_mcp_call("attach_reply_image", {"path": name}, ctx)
        assert reply["ok"], reply
        assert reply["media"]["name"] == name


def test_steer_preserves_four_media_and_reports_overflow(house, monkeypatch):
    _, workspace = house
    previous, target = message("running"), message("queued")
    published = []
    expected = []
    for mid, count in ((target, 2), (previous, 3)):
        for index in range(count):
            path = workspace / f"{mid}-{index}.png"
            path.write_bytes(PNG + bytes((mid, index)))
            expected.append(import_image(path, mid))
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))
    scheduler = ChatScheduler(SimpleNamespace(), None, None, None)
    execution = ChatExecution(previous, previous, None)
    execution.safety = SafetyContext(message_id=previous)
    scheduler._commit(execution, [target])
    _, _, payload = published[-1]
    assert payload["reply_media_omitted"] == 1
    assert payload["turn"]["reply_media"] == expected[:4]


def test_steer_formatter_error_does_not_commit_claim(house, monkeypatch):
    previous, target = message("running"), message("queued")
    execution = ChatExecution(previous, previous, None)
    execution.safety = SafetyContext(message_id=previous)
    published = []
    monkeypatch.setattr(events, "publish", lambda *args: published.append(args))

    def bad_formatter(turn):
        raise ValueError("cannot format pending message")

    scheduler = ChatScheduler(SimpleNamespace(), None, None, bad_formatter)
    with pytest.raises(ValueError, match="cannot format pending message"):
        scheduler._commit(execution, [target])

    assert view(previous)["steer_status"] == "running"
    assert view(previous)["merged_into_id"] is None
    assert view(target)["steer_status"] == "queued"
    assert execution.reply_message_id == execution.safety.message_id == previous
    assert not execution.steered_requests and not execution.steered_texts
    assert not published
