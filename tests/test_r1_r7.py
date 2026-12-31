import asyncio
import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Lock

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import compaction, preferences
from backend.core import config, storage
from backend.knowledge import dreaming, organizer
from backend.runtime import local_tools, subtasks


@pytest.fixture
def agent_home(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(preferences, "read", lambda: "")
    monkeypatch.setattr(organizer, "submit", lambda turn: None)
    init_test_db()
    return root


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(web, "TOKEN", "")
    monkeypatch.setattr(web, "LAN", None)
    return TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))


def add_turn(db, text="问个问题", decision=None):
    return db.execute(
        """INSERT INTO messages(domain,content,reply,created_at,archived,decision)
           VALUES ('daily',?,'','2026-01-01',0,?)""",
        (text, json.dumps(decision) if decision else None),
    ).lastrowid


@pytest.mark.parametrize(
    "origin,allowed",
    [
        ("http://localhost", True),
        ("HTTP://LOCALHOST", True),
        ("http://localhost:5173", False),
        ("https://localhost", False),
        ("http://127.0.0.1", False),
        ("https://127.0.0.1:65535", False),
        ("http://[::1]:8000", False),
        ("https://external.invalid", False),
        ("http://localhost.external.invalid", False),
        ("http://external.invalid@localhost:8000", False),
        ("http://localhost:65536", False),
        ("http://localhost:8000/path", False),
        ("null", False),
        ("", False),
        ("http://localhost, https://external.invalid", False),
    ],
)
def test_r1_local_context_endpoint_checks_origin(client, monkeypatch, origin, allowed):
    monkeypatch.setattr(compaction, "compact_session", lambda **kw: {"ok": True})
    result = client.post("/api/context/compact", headers={"Origin": origin})
    assert result.status_code == (200 if allowed else 403)


def test_r1_upload_and_referer_fallback(client, monkeypatch):
    monkeypatch.setattr(web, "respond", lambda *args, **kwargs: {"ok": True})
    endpoint = "/api/chat/upload"

    def upload(headers):
        return client.post(
            endpoint,
            headers=headers,
            files={"file": ("note.txt", b"benign", "text/plain")},
        )

    assert upload({"Origin": "https://external.invalid"}).status_code == 403
    assert upload({"Referer": "https://external.invalid/path"}).status_code == 403
    assert upload({"Referer": "http://localhost:5173/path"}).status_code == 403
    assert upload({"Referer": "http://localhost/path"}).status_code == 200
    assert upload({}).status_code == 200
    assert (
        upload(
            [("Origin", "http://localhost"), ("Origin", "http://localhost")]
        ).status_code
        == 403
    )
    monkeypatch.setattr(compaction, "context_state", lambda: {})
    assert (
        client.get(
            "/api/context", headers={"Origin": "https://external.invalid"}
        ).status_code
        == 200
    )
    monkeypatch.setattr(web, "TOKEN", "synthetic-test-token")
    assert (
        upload(
            {
                "Authorization": "Bearer synthetic-test-token",
                "Origin": "https://external.invalid",
            }
        ).status_code
        == 200
    )


@pytest.fixture
def tool_home(monkeypatch, tmp_path):
    home = tmp_path / "workspace"
    home.mkdir()
    for key in local_tools._CREDENTIAL_LOCATIONS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(config, "ROOT", home / "agent")
    monkeypatch.setattr(config, "PROJECT_ROOT", home)
    return home


def write_fixture(path, text="synthetic placeholder"):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text, encoding="utf8")
    return path


def test_r2_file_primitives_keep_reads_and_writes_in_workspace(tool_home):
    write_fixture(tool_home / "file.txt")
    outside = write_fixture(tool_home.parent / "outside.txt")
    (tool_home / "escape").symlink_to(tool_home.parent, target_is_directory=True)
    (tool_home / "internal").symlink_to("file.txt")
    tools = local_tools.LocalTools(tool_home, {})
    assert tools.read_file("internal") == "synthetic placeholder"
    tools.edit_file("file.txt", "placeholder", "updated")
    assert tools.read_file(str(tool_home / "file.txt")) == "synthetic updated"
    tools.write_file("nested/new.txt", "ok")
    for path in (
        "../outside.txt",
        str(outside),
        "escape/outside.txt",
        "escape/new.txt",
    ):
        with pytest.raises(PermissionError, match="超出工作目录"):
            tools.read_file(path)
        with pytest.raises(PermissionError, match="超出工作目录"):
            tools.write_file(path, "forbidden")
        with pytest.raises(PermissionError, match="超出工作目录"):
            tools.edit_file(path, "placeholder", "forbidden")
    with pytest.raises(PermissionError, match="超出工作目录"):
        asyncio.run(tools.run_command("true", cwd=".."))
    assert outside.read_text() == "synthetic placeholder"
    assert not (outside.parent / "new.txt").exists()


def test_r2_sensitive_paths_inside_workspace(tool_home):
    paths = (
        ".ssh/example",
        ".codex/auth.json",
        ".agy/example",
        ".aws/credentials",
        ".gnupg/example",
        "agent/agent.sqlite3",
        "agent/agent.sqlite3-wal",
        "custom-credentials.json",
        "nested/.env",
    )
    for path in paths:
        write_fixture(tool_home / path, "TEST_TOKEN=synthetic-test-value")
    (tool_home / "alias").symlink_to(".ssh/example")
    (tool_home / "env-alias").symlink_to("nested/.env")
    (tool_home / "db-hardlink").hardlink_to(tool_home / "agent/agent.sqlite3")
    tools = local_tools.LocalTools(
        tool_home,
        {
            "GOOGLE_APPLICATION_CREDENTIALS": str(
                tool_home / "custom-credentials.json"
            ),
            "EXAMPLE_TOKEN": "synthetic-test-value",
        },
    )
    for path in (
        *paths,
        "alias",
        "env-alias",
        "db-hardlink",
        "agent/agent.sqlite3-shm",
    ):
        with pytest.raises(PermissionError):
            tools.read_file(path)
        with pytest.raises(PermissionError):
            tools.write_file(path, "blocked")
        with pytest.raises(PermissionError):
            tools.edit_file(path, "TEST", "OTHER")
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in tools.env
    assert "EXAMPLE_TOKEN" not in tools.env
    tools.write_file(".env.example", "TEST_TOKEN=example")
    assert tools.read_file(".env.example") == "TEST_TOKEN=example"


@pytest.mark.parametrize("writing", [False, True])
def test_r2_symlink_swap_cannot_redirect_file_open(tool_home, monkeypatch, writing):
    inside = write_fixture(tool_home / "nested/file.txt")
    outside = write_fixture(tool_home.parent / "other/file.txt")
    tools = local_tools.LocalTools(tool_home, {})
    resolve = tools.path

    def swap_after_check(*args, **kwargs):
        target = resolve(*args, **kwargs)
        inside.parent.rename(tool_home / "renamed")
        inside.parent.symlink_to(outside.parent, target_is_directory=True)
        return target

    monkeypatch.setattr(tools, "path", swap_after_check)
    with pytest.raises(OSError):
        if writing:
            tools.write_file("nested/file.txt", "blocked")
        else:
            tools.read_file("nested/file.txt")
    assert outside.read_text() == "synthetic placeholder"


def test_r2_command_sandbox_mounts_and_fail_closed(tool_home, monkeypatch):
    write_fixture(tool_home / ".ssh/example")
    env = write_fixture(tool_home / "nested/.env", "TEST_TOKEN=synthetic-test-value")
    tools = local_tools.LocalTools(tool_home, {})
    monkeypatch.setattr(shutil, "which", lambda *args, **kw: "/usr/bin/bwrap")
    argv = tools._command_sandbox()
    assert argv.count("--bind") == 1
    workspace_mount = argv.index("--bind")
    assert argv[workspace_mount + 1 : workspace_mount + 3] == [str(tool_home)] * 2
    assert str(tool_home / ".ssh") in argv
    assert ["/dev/null", str(env)] in [argv[i : i + 2] for i in range(len(argv))]
    monkeypatch.setattr(shutil, "which", lambda *args, **kw: None)
    with pytest.raises(PermissionError, match="缺少 bwrap"):
        asyncio.run(tools.run_command("true"))


def complete_main_turn(turn, prompt):
    yield {"finish": {"reply": "已收到。", "tool_calls": []}}


def sse_events(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


def test_r3_guardian_persisted_and_streamed_for_explicit_reminders(
    agent_home, client, monkeypatch
):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "synthetic-test")
    monkeypatch.setattr(web.agent, "run_deepseek_turn", complete_main_turn)
    monkeypatch.setattr(compaction, "maybe_auto_compact", lambda **kw: None)
    with storage.database() as db:
        for _ in range(5):
            db.execute("INSERT INTO tasks(source_msg_id,status) VALUES (?, 'todo')", (add_turn(db),))
        db.execute("UPDATE spaces SET keywords='财报分析' WHERE slug='stock'")
    for text, domain, has_guard in (
        ("讨论财报分析", None, False),
        ("提醒我拿快递", "daily", True),
    ):
        events = sse_events(
            client.post(
                "/api/chat/send",
                json={"provider": "deepseek", "text": text},
                headers={"Accept": "text/event-stream"},
            )
        )
        initial, final = events[0], events[-1]["turn"]
        assert initial["domain"] == final["domain"] == domain
        assert bool(initial["guardian"]) is has_guard
        assert initial["guardian"] == final["guardian"]
        history = client.get("/api/messages?view=history").json()["messages"]
        historical = next(turn for turn in history if turn["id"] == initial["id"])
        assert historical["guardian"] == initial["guardian"]


def test_r4_atomic_storage_write_separates_concurrent_temporaries(
    tmp_path, monkeypatch
):
    path = tmp_path / "atomic.md"
    writers = Barrier(2)
    opened = []
    original_replace = Path.replace

    def replace(self, target):
        opened.append(self)
        writers.wait(timeout=5)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    samples = ["甲" * 32768, "乙" * 32768]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda value: storage.write(path, value), samples))
    assert len(set(opened)) == 2
    assert path.read_text() in samples
    assert list(tmp_path.iterdir()) == [path]


def test_r4_dreaming_profile_read_modify_write_holds_lock(agent_home, monkeypatch):
    state = dreaming.meta()
    state["pending_proposals"] = [{"id": "proposal", "text": "偏好条目"}]
    dreaming.save(state)
    lock = Lock()
    monkeypatch.setattr(preferences, "LOCK", lock)
    read_profile = storage.read_profile
    write_profile = storage.write_profile

    def checked_read():
        assert lock.locked()
        return read_profile()

    def checked_write(value, **kwargs):
        assert lock.locked() and kwargs["db"].in_transaction
        write_profile(value, **kwargs)

    monkeypatch.setattr(storage, "read_profile", checked_read)
    monkeypatch.setattr(storage, "write_profile", checked_write)
    dreaming.resolve("proposal", dreaming.Resolve(action="accept"))
    assert "- 偏好条目" in read_profile()
    assert not lock.locked()


def test_r5_network_summary_releases_connection_before_writing(agent_home, monkeypatch):
    from backend.runtime.adapters import dsh_acp

    retired = []
    monkeypatch.setattr(dsh_acp, "retire_main_session", lambda: retired.append(True))
    storage.set_settings({"dsh_main_thread_id": "old-session"})
    with storage.database() as db:
        add_turn(db)
    original_database = storage.database
    open_connections = set()

    @contextmanager
    def tracked_database():
        with original_database() as db:
            open_connections.add(db)
            try:
                yield db
            finally:
                open_connections.remove(db)

    def summarize(*args):
        assert not open_connections
        with original_database() as db:
            db.execute("INSERT INTO usage(provider,tokens) VALUES ('test', 1)")
        return "合成摘要"

    monkeypatch.setattr(storage, "database", tracked_database)
    monkeypatch.setattr(compaction.deepseek, "summarize_context", summarize)
    result = compaction.compact_session(force=True)
    assert result["compacted"]
    assert result["compaction"]["summary"] == "合成摘要"
    assert "合成摘要" in (storage.MEM / "session_summary.md").read_text()
    assert storage.get_settings()["dsh_main_thread_id"] == ""
    assert retired == [True]


def test_r5_simultaneous_summaries_commit_once(agent_home, monkeypatch):
    with storage.database() as db:
        for _ in range(compaction.KEEP_RECENT_TURNS + 2):
            add_turn(db)
    summarizing = Barrier(2)

    def summarize(*args):
        summarizing.wait(timeout=5)
        return "合成摘要"

    monkeypatch.setattr(compaction.deepseek, "summarize_context", summarize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(compaction.compact_session, mode=mode, force=(mode == "manual"))
            for mode in ("auto", "manual")
        ]
        results = [f.result(timeout=10) for f in futures]
    assert sorted(result["compacted"] for result in results) == [False, True]
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM session_compactions").fetchone()[0] == 1


def test_r6_cancel_signals_worker_event_from_thread(agent_home, monkeypatch):
    with storage.database() as db:
        mid = add_turn(db)
        tid = db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
                 created_at,status,delivery_mode)
               VALUES (?, 'title', 'prompt', 'deepseek', 'model', 'date', 'running', 'callback')""",
            (mid,),
        ).lastrowid

    async def verify():
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        monkeypatch.setitem(subtasks._cancel_events, tid, (1, loop, event))
        waiter = asyncio.create_task(event.wait())
        await asyncio.sleep(0)
        cancelled = await asyncio.to_thread(subtasks.cancel, tid)
        assert cancelled["status"] == "cancelled"
        assert await asyncio.wait_for(waiter, timeout=1)

    asyncio.run(verify(), debug=True)


@pytest.mark.real_storage_init
def test_r7_legacy_unique_migration_keeps_quota_fallback(agent_home):
    with storage.database() as db:
        mid = add_turn(db)
        db.execute("PRAGMA foreign_keys=OFF")
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='subtasks'"
        ).fetchone()[0]
        db.execute("DROP TABLE subtasks")
        db.execute(
            ddl.replace(
                "message_id INTEGER NOT NULL", "message_id INTEGER NOT NULL UNIQUE", 1
            )
        )
        db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
                                  created_at,quota_fallback_from)
               VALUES (?, 'title', 'prompt', 'ollama', 'model', 'date', 'deepseek')""",
            (mid,),
        )
    storage.init()
    with storage.database() as db:
        old = db.execute(
            "SELECT message_id,quota_fallback_from FROM subtasks"
        ).fetchone()
        assert tuple(old) == (mid, "deepseek")
        db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at)
               VALUES (?, 'second', 'prompt', 'ollama', 'model', 'date')""",
            (mid,),
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("write_applied", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_r7_failed_decision_retries_only_without_writes(
    agent_home, client, monkeypatch, stream, write_applied, closed
):
    card = {
        "status": "pending",
        "questions": [
            {
                "id": "q",
                "prompt": "继续吗？",
                "options": [{"id": "yes", "label": "继续"}],
            }
        ],
    }
    with storage.database() as db:
        mid = add_turn(db, decision=card)
    if closed:
        close = client.post(f"/api/messages/{mid}/decision/dismiss", json={"mode": "cancel"})
        assert close.status_code == 200
        card = close.json()["decision"]
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "synthetic-test")
    monkeypatch.setattr(compaction, "maybe_auto_compact", lambda **kw: None)
    payload = {
        "provider": "deepseek",
        "text": "选择继续",
        "decision_reply": {
            "message_id": mid,
            "mode": "option",
            "answers": [{"question_id": "q", "option_id": "yes"}],
        },
    }
    if closed:
        response = client.post("/api/chat/send", json=payload)
        assert response.status_code == 409
        assert response.json()["detail"]["latest"]["decision"] == card
        return
    headers = {"Accept": "text/event-stream"} if stream else {}

    def disconnected(turn, prompt):
        assert client.post("/api/chat/send", json=payload).status_code == 409
        if write_applied:
            yield {
                "tool_call": {
                    "id": "write",
                    "name": "manage_todo",
                    "arguments": {"action": "add"},
                }
            }
            yield {
                "tool_result": {
                    "id": "write",
                    "name": "manage_todo",
                    "ok": True,
                    "summary": "已创建",
                }
            }
        # A partial reply must still leave the card retryable.
        yield {"delta": "正在继续。"}
        raise OSError("synthetic model disconnect")

    def wait_for_json_completion(response):
        reply_id = response.json()["turn"]["id"]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with storage.database() as db:
                saved = storage.fetch_turn(db, reply_id)
            if saved["steer_status"] == "done":
                return reply_id
            time.sleep(0.01)
        pytest.fail("Decision turn did not leave the queue")

    monkeypatch.setattr(web.agent, "run_deepseek_turn", disconnected)
    failed = client.post("/api/chat/send", json=payload, headers=headers)
    assert failed.status_code == 200
    if stream:
        assert (
            any("decision_resolved" in e for e in sse_events(failed)) is write_applied
        )
    else:
        wait_for_json_completion(failed)
    with storage.database() as db:
        current = storage.fetch_turn(db, mid)["decision"]
    if write_applied:
        assert current["status"] == "resolved"
        assert client.post("/api/chat/send", json=payload).status_code == 409
        return
    assert current == {**card, "state_version": 3}

    monkeypatch.setattr(web.agent, "run_deepseek_turn", complete_main_turn)
    retry = client.post("/api/chat/send", json=payload, headers=headers)
    assert retry.status_code == 200
    if stream:
        events = sse_events(retry)
        resolved = next(
            e["decision_resolved"] for e in events if "decision_resolved" in e
        )
        assert resolved["decision"]["resolution"]["reply_message_id"] == events[0]["id"]
    else:
        reply_id = wait_for_json_completion(retry)
        with storage.database() as db:
            resolved = storage.fetch_turn(db, mid)
        assert resolved["decision"]["resolution"]["reply_message_id"] == reply_id
    assert resolved["decision"]["status"] == "resolved"
    assert (
        client.post("/api/chat/send", json=payload, headers=headers).status_code == 409
    )


@pytest.mark.parametrize("field", ["web_search_tavily_api_key", "web_search_brave_api_key"])
def test_settings_validation_does_not_echo_search_keys(monkeypatch, field):
    monkeypatch.setattr(web, "TOKEN", "settings-test-token")
    client = TestClient(web.app)
    key = "synthetic-key-value-" * 40
    response = client.put(
        "/api/settings",
        json={field: key},
        headers={"Authorization": "Bearer settings-test-token"},
    )
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"detail": "设置参数无效，请检查输入"}
    assert key not in response.text
