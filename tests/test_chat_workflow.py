import asyncio
import json
import threading
from array import array

import httpx
import pytest

from backend import app as web
from backend.agent import decisions, delivery
from backend.core import config, embeddings, storage
from backend.knowledge import organizer
from backend.runtime.adapters import RuntimeIdleTimeout
from backend.safety.broker import get_approval_broker
from backend.safety.policy import SafetyContext, get_policy_engine

PNG = b"\x89PNG\r\n\x1a\nsynthetic-png-payload"
JPEG = b"\xff\xd8\xffsynthetic-jpeg"
SSE = {"Accept": "text/event-stream"}


@pytest.fixture
def agent_home(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr(web, "MEM", storage.MEM)
    monkeypatch.setattr(web, "TOKEN", "test-agent-token")
    monkeypatch.setattr(web, "FAST", "test-vision")
    monkeypatch.setattr(web, "selection", lambda: ("ollama", "test-vision"))
    monkeypatch.setattr(organizer, "submit", lambda turn: None)
    monkeypatch.setattr(web.app.state, "chat_scheduler", None, raising=False)
    monkeypatch.setattr(web.app.state, "chat_execution", None, raising=False)
    init_test_db()


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web.app),
        base_url="http://localhost",
        headers={"Authorization": "Bearer test-agent-token"},
    )


def _frames(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


@pytest.fixture
def effort_routes(agent_home, monkeypatch):
    from backend.api import settings
    from backend.runtime import codex_catalog

    routes = {
        "codex": ["default", "smaller"],
        "claude": ["default", "claude-sonnet-4-6"],
        "agy": ["default", "gemini-2.5-pro-high"],
    }
    monkeypatch.setattr(web, "selection", settings.selection)
    monkeypatch.setattr(web.subtasks, "routes", lambda: routes)
    monkeypatch.setattr(web.adapters, "resolve_auto_provider", lambda **_: "codex")
    monkeypatch.setattr(config, "CODEX_DEFAULT_MODEL", "default")
    monkeypatch.setattr(codex_catalog, "choices", lambda: {
        "default": ("low", "medium", "high", "xhigh"),
        "smaller": ("low", "medium", "high"),
    })
    monkeypatch.setattr(codex_catalog, "cli_effort_levels", lambda _: ("low", "high", "xhigh"))
    return routes


def test_main_effort_settings_keep_legacy_and_current_preferences(effort_routes, monkeypatch):
    from backend.api import settings

    storage.set_settings({
        "codex_model": "default",
        "codex_effort": "xhigh",
        "codex_effort_model": "default",
        "codex_main_thread_cb_revs": "internal",
        "claude_main_thread_cb_revs": "internal",
    })
    handoffs = []

    def prepare(*args):
        handoffs.append(args)
        return {"prepared": True}

    monkeypatch.setattr(settings.compaction, "prepare_handoff", prepare)

    async def verify():
        async with _client() as client:
            initial = (await client.get("/api/settings")).json()
            assert initial["main_effort"] == initial["effective_effort"] == "xhigh"
            assert not any(key.endswith("_main_thread_cb_revs") for key in initial)
            assert "codex_effort_model" not in initial

            switched = await client.put("/api/settings", json={"codex_model": "smaller"})
            assert switched.status_code == 200
            assert switched.json()["main_effort"] == "xhigh"
            assert switched.json()["effective_effort"] == "high"
            assert switched.json()["handoff"] == {"prepared": True}
            assert len(handoffs) == 1

            invalid = await client.put("/api/settings", json={"main_effort": "xhigh"})
            assert invalid.status_code == 400
            invalid = await client.put("/api/settings", json={"main_effort": "bogus"})
            assert invalid.status_code == 400
            assert storage.get_settings()["main_effort"] == "xhigh"

            for field, level in (("codex_effort", "medium"), ("main_effort", "high")):
                updated = await client.put("/api/settings", json={field: level})
                assert updated.status_code == 200
                result = updated.json()
                assert result["main_effort"] == result["effective_effort"] == result["codex_effort"] == level
                assert result["handoff"] is None
                assert storage.get_settings()["codex_effort_model"] == "smaller"
            assert len(handoffs) == 1

            for provider, model, effective in (
                ("claude", "claude-sonnet-4-6", "high"),
                ("agy", "gemini-2.5-pro-high", ""),
                ("codex", "default", "high"),
            ):
                updated = await client.put(
                    "/api/settings", json={"main_provider": provider, f"{provider}_model": model}
                )
                assert updated.status_code == 200
                result = updated.json()
                assert result["main_effort"] == "high"
                assert result["effective_effort"] == effective
                assert settings.selection() == (provider, model)

            cleared = (await client.put("/api/settings", json={"main_effort": ""})).json()
            assert cleared["main_effort"] == cleared["codex_effort"] == cleared["effective_effort"] == ""
            assert storage.get_settings()["codex_effort_model"] == ""

    asyncio.run(verify())


def test_slash_model_selection_survives_messages_reload(effort_routes, monkeypatch):
    from backend.agent import preferences
    from backend.api import settings
    from backend.runtime import subtasks

    model = "custom/proxy/gemini-2.5-pro"
    effort_routes["codex"].append(model)
    monkeypatch.setattr(settings.compaction, "prepare_handoff", lambda *args: {"prepared": True})

    async def verify():
        async with _client() as client:
            updated = await client.put(
                "/api/settings", json={"main_provider": "codex", "codex_model": model}
            )
            assert updated.status_code == 200
            assert updated.json()["effective_model"] == model
            assert preferences.parse(preferences.read())["main"] == ("codex", model)

            messages = (await client.get("/api/messages")).json()
            assert messages["settings"]["main_provider"] == "codex"
            assert messages["settings"]["effective_model"] == model
            assert settings.selection() == ("codex", model)

            content = preferences.read() + f"- 写代码：codex {model}\n"
            saved = await client.put("/api/instructions", json={"content": content})
            assert saved.status_code == 200
            assert saved.json()["rules"]["code"] == ["codex", model]
            assert subtasks.dispatch_preference("修复测试", "code") == ("codex", model)

            invalid = "team/../model"
            effort_routes["codex"].append(invalid)
            rejected = await client.put("/api/settings", json={"codex_model": invalid})
            assert rejected.status_code == 400
            assert settings.selection() == ("codex", model)

    asyncio.run(verify())


def test_effort_catalog_is_shared_by_messages_and_subtasks(effort_routes):
    async def verify():
        async with _client() as client:
            messages = (await client.get("/api/messages")).json()
            queue = (await client.get("/api/subtasks")).json()
        assert messages["auto_provider"] == messages["settings"]["effective_provider"] == "codex"
        assert messages["models"]["claude"] == "default"
        assert messages["provider_efforts"] == queue["provider_efforts"]
        assert messages["provider_efforts"]["claude"]["default"] == ["low", "high", "xhigh"]
        assert messages["provider_efforts"]["agy"]["gemini-2.5-pro-high"] == []
        assert messages["codex_efforts"] == queue["codex_efforts"]

    asyncio.run(verify())


@pytest.mark.parametrize("binding, expected", [("", "high"), ("smaller", "")])
def test_legacy_effort_with_empty_codex_model(effort_routes, monkeypatch, binding, expected):
    from backend.api import settings

    storage.set_settings({"codex_effort": "high"})
    if binding:
        storage.set_settings({"codex_effort_model": binding})
    assert not storage.get_settings()["codex_model"]
    assert "main_effort" not in storage.get_settings()

    def unexpected_handoff(*args):
        pytest.fail("changing only main_effort should not prepare a handoff")

    monkeypatch.setattr(settings.compaction, "prepare_handoff", unexpected_handoff)

    def check(result, effort):
        assert result["effective_model"] == "default"
        assert result["main_effort"] == result["effective_effort"] == result["codex_effort"] == effort

    async def verify():
        async with _client() as client:
            initial = await client.get("/api/settings")
            assert initial.status_code == 200, initial.text
            check(initial.json(), expected)
            messages = await client.get("/api/messages")
            assert messages.status_code == 200, messages.text
            check(messages.json()["settings"], expected)
            updated = await client.put("/api/settings", json={"main_effort": "medium"})
            assert updated.status_code == 200, updated.text
            check(updated.json(), "medium")
            assert updated.json()["handoff"] is None

    asyncio.run(verify())


@pytest.mark.parametrize(("provider", "model", "expected"), [
    ("claude", "", "xhigh"),
    ("agy", "", "xhigh"),
    ("agy", "gemini-2.5-pro-high", ""),
])
def test_create_subtask_resolves_target_effort(effort_routes, monkeypatch, provider, model, expected):
    monkeypatch.setattr(web.subtasks, "is_runner_quota_exhausted", lambda _: False)

    async def verify():
        async with _client() as client:
            payload = {
                "target_provider": provider,
                "target_effort": "xhigh",
                "prompt": "整理测试结果",
            }
            if model:
                payload["target_model"] = model
            created = await client.post("/api/subtasks", json=payload)
            assert created.status_code == 201, created.text
            assert created.json()["target_model"] == (model or "default")
            assert created.json()["target_effort"] == expected

    asyncio.run(verify())


@pytest.mark.parametrize(("provider", "effective"), [
    ("codex", "codex"), ("claude", "claude"), ("agy", "agy"), ("auto", "codex"),
])
def test_chat_passes_main_effort_to_cli_adapter(effort_routes, monkeypatch, provider, effective):
    from backend.agent import cli_chat
    from backend.runtime.adapters import RuntimeEvent

    calls = []
    keys = []

    class FakeAdapter:
        async def stream(self, turn, cancel_event=None):
            calls.append((turn.model, turn.effort))
            yield RuntimeEvent("delta", "收到。", {"phase": "final_answer"})
            yield RuntimeEvent("done")

    def adapter_for(provider):
        assert provider == effective
        return FakeAdapter()

    def load_session(provider, key, *, settings=None):
        keys.append(key)
        return "", 0, {}

    monkeypatch.setattr(cli_chat, "get_adapter", adapter_for)
    monkeypatch.setattr(cli_chat, "_load_native_session_meta", load_session)
    monkeypatch.setattr(web.agent.checks, "configured", lambda: {})
    monkeypatch.setattr(web.compaction, "maybe_auto_compact", lambda *args, **kwargs: None)

    async def verify():
        async with _client() as client:
            for level in ("high", "xhigh"):
                res = await client.put("/api/settings", json={"main_provider": provider, "main_effort": level})
                assert res.status_code == 200
                assert res.json()["effective_effort"] == level
                reply = await client.post("/api/chat/send", json={"text": "请简短回答", "provider": provider}, headers=SSE)
                assert any(event.get("delta") == "收到。" for event in _frames(reply))

    asyncio.run(verify())
    assert calls == [("default", "high"), ("default", "xhigh")]
    if effective in ("codex", "claude"):
        assert [key.split("|")[2] for key in keys] == ["high", "xhigh"]


@pytest.mark.parametrize("authorization", [None, "Bearer wrong-token"])
@pytest.mark.parametrize(
    ("method", "path", "accept"),
    [
        ("GET", "/api/messages", "application/json"),
        ("GET", "/api/events", "text/event-stream"),
        ("POST", "/api/chat/send", "text/event-stream"),
        ("POST", "/api/chat", "text/event-stream"),
        ("POST", "/api/chat/upload", "text/event-stream"),
    ],
)
def test_agent_token_rejection_is_marked(monkeypatch, authorization, method, path, accept):
    monkeypatch.setattr(web, "TOKEN", "test-agent-token")
    headers = {"Accept": accept}
    if authorization is not None:
        headers["Authorization"] = authorization

    async def verify():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://localhost"
        ) as client:
            response = await client.request(method, path, headers=headers)
        assert response.status_code == 401
        assert response.headers["X-Neko-Auth"] == "invalid_token"
        assert response.json() == {"detail": "请输入正确的访问令牌"}

    asyncio.run(verify())


@pytest.mark.parametrize("mode", ["dismiss", "cancel"])
def test_dismiss_decision_only_updates_the_existing_message(agent_home, monkeypatch, mode):
    def unexpected_model_call(*args, **kwargs):
        pytest.fail("Closing a decision started a chat model")

    monkeypatch.setattr(web.agent, "run_turn", unexpected_model_call)
    notifications = []
    monkeypatch.setattr(storage.events, "publish", lambda *args: notifications.append(args))
    decision, _ = decisions.normalize_decision({
        "question": "继续部署？",
        "options": [{"label": "部署"}, {"label": "暂不处理", "action": "dismiss"}],
    })
    assert decision["questions"][0]["options"][1]["action"] == "dismiss"
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(created_at,content,reply,decision,archived) VALUES(?,?,?,?,0)",
            ("2026-12-18", "", "验收已完成。", json.dumps(decision)),
        ).lastrowid

    async def verify():
        async with _client() as client:
            path = f"/api/messages/{mid}/decision/dismiss"
            assert (await client.post(path, json={"mode": mode}, headers={"Authorization": ""})).status_code == 401
            response = await client.post(path, json={"mode": mode})
            assert response.status_code == 200, response.text
            resolved = response.json()["decision"]
            assert resolved["status"] == "resolved"
            assert resolved["resolution"]["mode"] == mode
            assert resolved["resolution"]["reply_message_id"] is None
            stale = await client.post(path, json={"mode": "cancel"})
            assert stale.status_code == 409
            assert stale.json()["detail"]["latest"]["decision"] == resolved
            assert (await client.get(f"/api/messages/{mid}")).json()["decision"] == resolved

    asyncio.run(verify())
    with storage.database() as db:
        assert [tuple(row) for row in db.execute("SELECT id,content,reply FROM messages")] == [
            (mid, "", "验收已完成。"),
        ]
    assert notifications[0] == ("message", mid)
    assert notifications[1][:2] == ("decision_updated", mid)
    assert notifications[1][2]["status"] == "resolved"
    assert notifications[2:] == [("briefing", None)]


@pytest.mark.parametrize("close_mode", ["dismiss", "cancel"])
@pytest.mark.parametrize("reply_mode", ["option", "custom", "delegate"])
def test_submit_decision_after_closing(agent_home, monkeypatch, close_mode, reply_mode):
    def unexpected_model_call(*args, **kwargs):
        pytest.fail("Submitting a closed decision started a chat model")

    monkeypatch.setattr(web, "generate_events", unexpected_model_call)
    card, _ = decisions.normalize_decision({
        "question": "何时收尾？", "options": ["现在收尾", "今晚收尾"],
    })
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(created_at,content,reply,decision,archived) VALUES(?,?,?,?,0)",
            ("2026-12-18", "", "验收已完成。", json.dumps(card)),
        ).lastrowid

    async def verify():
        async with _client() as client:
            closed = await client.post(f"/api/messages/{mid}/decision/dismiss", json={"mode": close_mode})
            assert closed.status_code == 200
            response = await client.post("/api/chat/send", json={
                "text": "提交选择", "decision_reply": {
                    "message_id": mid, "mode": reply_mode,
                    "answers": [{"question_id": "q1", "mode": reply_mode, "option_id": "o1", "custom_text": "明天"}],
                },
            })
            assert response.status_code == 409
            detail = response.json()["detail"]
            assert detail["code"] == "ALREADY_RESOLVED"
            assert detail["latest"] == closed.json()

    asyncio.run(verify())
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1



def test_checklist_submission_persists_canonical_text_and_history(agent_home, monkeypatch):
    prompts = []

    def generate(turn, cloud, provider):
        prompts.append(web.model_text(turn))
        turn["_decision_applied"] = True
        yield {"delta": "收到选择"}

    monkeypatch.setattr(web, "generate_events", generate)
    card, _ = decisions.normalize_decision({
        "questions": [
            {
                "id": "changes", "prompt": "采纳哪些改进？", "selection_mode": "multiple",
                "min_select": 2, "max_select": 2,
                "options": [{"id": f"item{i}", "label": f"改进建议 {i}"} for i in range(11)],
            },
            {"id": "timing", "prompt": "何时开始？", "options": ["今天", "明天"]},
        ],
    })
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(created_at,content,reply,decision,archived) VALUES(?,?,?,?,0)",
            ("2026-12-18", "", "请选择。", json.dumps(card)),
        ).lastrowid

    async def verify():
        async with _client() as client:
            def payload(ids):
                return {
                    "text": "客户端伪造的文案",
                    "decision_reply": {"message_id": mid, "mode": "option", "answers": [
                        {"question_id": "changes", "option_ids": ids, "custom_text": "先出方案", "label": "伪造"},
                        {"question_id": "timing", "option_id": "o2"},
                    ]},
                }

            for ids in (["item1"], ["item1", "item1"], ["item1", "unknown"], ["item1", "item2", "item3"]):
                assert (await client.post("/api/chat/send", json=payload(ids))).status_code == 400
            invalid = payload(["item1", "item2"])
            invalid["decision_reply"]["answers"][0]["option_id"] = "item0"
            assert (await client.post("/api/chat/send", json=invalid)).status_code == 400
            assert (await client.get(f"/api/messages/{mid}")).json()["decision"] == card

            valid = payload(["item10", "item1"])
            response = await client.post("/api/chat/send", json=valid, headers=SSE)
            frames = _frames(response)
            turn = frames[-1]["turn"]
            assert turn["content"] == (
                "确认以下选择：\n- 采纳哪些改进？：已选 2 项：改进建议 1、改进建议 10"
                "\n补充说明：先出方案\n- 何时开始？：明天"
            )
            history = (await client.get("/api/messages?view=history")).json()["messages"]
            saved = next(row["decision"] for row in history if row["id"] == mid)
            assert saved["resolution"]["reply_message_id"] == turn["id"]
            assert saved["resolution"]["answers"][0] == {
                "question_id": "changes", "mode": "option", "option_id": None,
                "option_ids": ["item1", "item10"], "labels": ["改进建议 1", "改进建议 10"],
                "label": "已选 2 项", "custom_text": "先出方案",
            }
            hint = decisions.format_context_hint(saved)
            assert "用户已勾选 2/11 项：改进建议 1 / 改进建议 10；补充说明：先出方案" in hint
            assert "何时开始？｜明天" in hint
            assert prompts == [turn["content"] + "\n\n" + hint]
            assert (await client.post("/api/chat/send", json=valid)).status_code == 409

    asyncio.run(verify())


def test_checklist_zero_selection_and_bounded_reply():
    def resolve(card, **answer):
        return decisions.validate_and_resolve(
            card, {"mode": "option", "answers": [answer]}, reply_message_id=1, resolved_at="now",
        )

    options = [{"id": f"item{i}", "label": "改进建议" * 18 + str(i)} for i in range(20)]
    card, _ = decisions.normalize_decision({
        "selection_mode": "multiple", "min_select": 0, "options": options,
    })
    assert decisions.format_checklist_reply(resolve(card, option_ids=[])) == "已选 0 项"
    note_only = resolve(card, option_ids=[], mode="custom", custom_text="再收集反馈")
    assert note_only["resolution"]["mode"] == "custom"
    assert decisions.format_checklist_reply(note_only) == "再收集反馈"
    full = resolve(card, option_ids=[o["id"] for o in options], custom_text="补" * 1200)
    preview = decisions.format_checklist_reply(full)
    assert len(preview) == 1400
    assert "等 20 项" in preview
    assert len(full["resolution"]["answers"][0]["labels"]) == 20
    assert len(full["resolution"]["answers"][0]["custom_text"]) == 1200
    with pytest.raises(ValueError, match="不支持补充说明"):
        resolve({**card, "allow_custom": False}, option_ids=[], custom_text="补充")
    with pytest.raises(ValueError, match="至少勾选"):
        resolve({**card, "questions": [{**card["questions"][0], "min_select": 1}]},
                option_ids=[], mode="custom", custom_text="补充")


def test_image_only_reaches_model_and_persists(agent_home, monkeypatch):
    observed = []

    def run(turn, prompt, provider, model, *, images):
        observed.append((prompt, provider, model, images))
        yield {"delta": "图片回复"}
        yield {"finish": {"reply": "图片回复", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with _client() as client:
            frames = _frames(await client.post(
                "/api/chat/upload", headers=SSE,
                files={"file": ("screenshot.png", PNG, "application/octet-stream")},
            ))
            first, final = frames[0], frames[-1]["turn"]
            assert first["attachment"] == "screenshot.png"
            assert first["mime"] == "image/png"
            assert final["reply"] == "图片回复"
            response = await client.get(f"/api/messages/{first['id']}/attachment")
            assert response.content == PNG
            assert response.headers["content-type"] == "image/png"
        with storage.database() as db:
            assert storage.fetch_turn(db, first["id"])["reply"] == "图片回复"

    asyncio.run(verify())
    assert observed == [("", "ollama", "test-vision", [("image/png", PNG)])]


def test_image_fallback_hint_only_exposes_redacted_saved_uploads(agent_home):
    from pathlib import Path

    from backend.api.chat import image_fallback_hint

    sample_key = "sk-proj-o8g4DRweY1ftq2vZ90sdk"
    path = storage.save_upload_file(1, sample_key + ".png", PNG)
    hint = image_fallback_hint(sample_key + ".png", path)
    assert hint.count("[已脱敏]") == 2 and sample_key not in hint
    outside = storage.ROOT / "unrelated.png"
    outside.write_bytes(PNG)
    link = Path(path).with_name("outside-link.png")
    link.symlink_to(outside)
    for invalid in (str(outside), str(link), path + ".missing", "relative.png"):
        assert image_fallback_hint("unrelated.png", invalid) == ""


def test_interrupted_image_gets_saved_path_when_retry_downgrades(agent_home, monkeypatch):
    request = "再试一次"
    with storage.database() as db:
        old = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived,context_kind) VALUES('','','now',0,'interrupted')"
        ).lastrowid
        db.execute("INSERT INTO attachments(message_id,name,mime,data) VALUES(?,'interrupted.png','image/png',?)",
                   (old, PNG))
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'','now',0)", (request,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)
    turn["_model"] = "deepseek-chat"
    observed = []

    def run(turn, prompt, provider, model, *, images):
        observed.append((prompt, images))
        yield {"finish": {"reply": "已回复。", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)
    events = list(web.generate_events(turn, cloud=False, provider="codex"))
    assert "无法读取图片" in events[0]["delta"]
    ((prompt, images),) = observed
    assert images == ()
    with storage.database() as db:
        path = db.execute("SELECT file_path FROM attachments WHERE message_id=?", (old,)).fetchone()[0]
        assert db.execute("SELECT content FROM messages WHERE id=?", (mid,)).fetchone()[0] == request
    assert path and f"［附件：interrupted.png，路径：{path}（" in prompt


def test_followup_persists_before_active_stream_finishes(agent_home, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    order = []

    def generate(turn, cloud, provider):
        content = turn["content"]
        order.append(content)
        if content == "第一条":
            started.set()
            assert release.wait(3)
        else:
            with storage.database() as db:
                assert db.execute("SELECT reply FROM messages WHERE content='第一条'").fetchone()[0] == "答复第一条"
        reply = "答复" + content
        with storage.database() as db:
            db.execute("UPDATE messages SET reply=? WHERE id=?", (reply, turn["id"]))
        for _ in range(270):  # Exceed the producer queue capacity without dropping events.
            yield {"delta": "字"}

    monkeypatch.setattr(web, "generate_events", generate)

    async def verify():
        async with _client() as client:
            first = asyncio.create_task(client.post("/api/chat/send", json={"text": "第一条"}, headers=SSE))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                next_result = await asyncio.wait_for(client.post(
                    "/api/chat/send", json={"text": "追加消息"}, headers=SSE,
                ), 2)
                added = _frames(next_result)
                assert len(added) == 2
                assert added[-1]["queued"] is True
                assert order == ["第一条"]
                with storage.database() as db:
                    assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
            finally:
                release.set()
            initial = _frames(await first)
            assert len(initial) == 272
            assert initial[0]["id"] < added[0]["id"]
            async with asyncio.timeout(3):
                while True:
                    response = await client.get(f"/api/messages/{added[0]['id']}")
                    if response.json()["steer_status"] == "done":
                        assert response.json()["reply"] == "答复追加消息"
                        break
                    await asyncio.sleep(0.01)

    asyncio.run(verify())
    assert order == ["第一条", "追加消息"]



@pytest.mark.parametrize(("explicit_stop", "locale", "expected"), [
    (False, "zh-CN", "完整答复"), (True, "zh-CN", "已停止回复。"), (True, "auto", "Reply stopped."),
])
def test_detached_chat_keeps_running_unless_explicitly_stopped(agent_home, monkeypatch, explicit_stop, locale, expected):
    from backend.core import events
    from backend.runtime.adapters.process import get_current_cancel_token

    release = threading.Event()
    storage.set_settings({"ui_locale": locale})
    observed_cancellation = []
    organized = []
    tool_calls = [{"name": "search_memory", "ok": True, "summary": "已查阅记录"}]
    decision, _ = decisions.normalize_decision({"question": "下一步？", "options": ["继续", "结束"]})

    def run(turn, prompt, provider, model, *, images):
        assert release.wait(5)
        observed_cancellation.append(get_current_cancel_token().is_cancelled)
        for _ in range(270):
            yield {"status": "处理中"}
        if not get_current_cancel_token().is_cancelled:
            assert delivery.deliver(turn["id"], decision, "完整答复")["ok"]
        yield {"delta": "完整答复"}
        yield {"finish": {"reply": "完整答复", "tool_calls": tool_calls, "decision": decision}}

    monkeypatch.setattr(web.agent, "run_turn", run)
    monkeypatch.setattr(organizer, "submit", organized.append)

    async def verify():
        payload = b'{"text":"disconnect test"}'
        disconnect = asyncio.Event()
        posted = False
        mid = None

        async def receive():
            nonlocal posted
            if not posted:
                posted = True
                return {"type": "http.request", "body": payload}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal mid
            if message["type"] == "http.response.start":
                assert message["status"] == 200
            elif message["body"].startswith(b"data: "):
                mid = json.loads(message["body"][6:])["id"]
                disconnect.set()

        scope = {
            "type": "http", "asgi": {"spec_version": "2.3"},
            "method": "POST", "path": "/api/chat/send", "query_string": b"",
            "headers": [
                (b"accept", b"text/event-stream"),
                (b"accept-language", b"en-US"),
                (b"content-type", b"application/json"),
                (b"authorization", b"Bearer test-agent-token"),
            ],
        }
        subscriber = events.subscribe()
        followup = None
        try:
            async with _client() as client:
                await asyncio.wait_for(web.app(scope, receive, send), 2)
                assert mid is not None
                page = (await client.get("/api/messages")).json()
                assert page["generating_message_id"] == mid
                assert page["messages"][0]["reply"] == ""
                followup = await client.post(
                    "/api/chat/send", json={"text": "下一轮", "provider": "local"},
                )
                assert followup.status_code == 200
                if explicit_stop:
                    assert (await client.post(f"/api/chat/{mid}/cancel")).status_code == 200
                release.set()

                while True:
                    event = await asyncio.wait_for(subscriber[1].get(), 2)
                    if event["type"] == "chat_done" and event["id"] == mid:
                        break
                page = (await client.get("/api/messages")).json()
                assert page["generating_message_id"] is None
                saved = next(turn for turn in page["messages"] if turn["id"] == mid)
                assert saved["reply"] == expected
                if explicit_stop:
                    assert not organized
                else:
                    assert saved["tool_calls"] == tool_calls
                    assert saved["decision"] == decision
                    assert organized[0]["id"] == mid
                assert observed_cancellation == [explicit_stop]
        finally:
            release.set()
            events.unsubscribe(subscriber)

    asyncio.run(verify())


@pytest.mark.real_storage_init
def test_memory_search_backfills_legacy_rows_and_updates_reply(agent_home):
    import sqlite3

    with storage.database() as db:
        # Simulate a legacy database that had pre-existing rows + UDF-bound triggers before migration.
        db.execute("DROP TRIGGER IF EXISTS message_fts_delete")
        db.execute("DROP TABLE message_fts")
        mid = db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
            VALUES('work','项目暂缓，等下次评审再安排预算','',datetime('now'),0)""").lastrowid
        db.execute("""CREATE TRIGGER message_fts_insert AFTER INSERT ON messages BEGIN
            INSERT INTO message_fts(rowid,content,reply)
            VALUES(new.id,pa_search_tokens(new.content),pa_search_tokens(new.reply));
        END""")
        db.execute("""CREATE TRIGGER message_fts_update AFTER UPDATE OF content,reply ON messages BEGIN
            DELETE FROM message_fts WHERE rowid=old.id;
            INSERT INTO message_fts(rowid,content,reply)
            VALUES(new.id,pa_search_tokens(new.content),pa_search_tokens(new.reply));
        END""")
    storage.init()
    with storage.database() as db:
        triggers = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert "message_fts_insert" not in triggers
        assert "message_fts_update" not in triggers
        assert storage.search_memory(db, "项目 预算", "work")[0]["id"] == mid
        db.execute("UPDATE messages SET reply='补充风险控制措施' WHERE id=?", (mid,))
        storage.sync_message_fts(db, mid)
        assert storage.search_memory(db, "风险 措施", "work")[0]["id"] == mid

    # External sqlite3 connection without any Python UDF must write messages cleanly.
    raw = sqlite3.connect(storage.ROOT / "agent.sqlite3")
    try:
        cur = raw.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work','外部脚本写入消息','',datetime('now'),0)"""
        )
        ext_id = cur.lastrowid
        raw.execute("UPDATE messages SET reply='外部脚本更新回复' WHERE id=?", (ext_id,))
        raw.execute("DELETE FROM messages WHERE id=?", (ext_id,))
        raw.commit()
    finally:
        raw.close()

    with storage.database() as db:
        db.execute("DELETE FROM messages WHERE id=?", (mid,))
        assert not storage.search_memory(db, "风险 措施", "work")


def test_semantic_retrieval_uses_persisted_vectors_and_invalidates_on_edit(agent_home, monkeypatch):
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "test-embedding")
    monkeypatch.setattr(embeddings, "embed", lambda model, texts, **kw: [
        array("f", [0, 1] if "无关" in text else [1, 0]) for text in texts
    ])
    with storage.database() as db:
        mid = db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
            VALUES('work','坚持止损纪律','',datetime('now'),0)""").lastrowid
        db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
            VALUES('work','无关内容','',datetime('now'),0)""")
    assert embeddings.refresh_batch("test-embedding") == 2
    with storage.database() as db:
        assert storage.search_memory(db, "亏损控制", "work")[0]["id"] == mid
        db.execute("UPDATE messages SET content='无关修订' WHERE id=?", (mid,))
        assert not storage.search_memory(db, "亏损控制", "work")


def test_global_sse_replays_sync_and_sends_durable_notifications(agent_home):
    from backend.api.events import stream_events

    async def verify():
        response = await stream_events()
        stream = response.body_iterator
        try:
            assert json.loads((await anext(stream)).split("data: ", 1)[1]) == {"type": "sync"}
            with storage.database() as db:
                db.notify("subtask_progress", 17)
            assert json.loads((await asyncio.wait_for(anext(stream), 2)).split("data: ", 1)[1]) == {
                "type": "subtask_progress", "id": 17,
            }
        finally:
            await stream.aclose()

    asyncio.run(verify())


def test_mcp_stdio_discovery_and_execution_honor_allowlist(agent_home, monkeypatch, tmp_path):
    import sys

    from backend.runtime import mcp_tools
    from backend.runtime.local_tools import ToolRegistry

    script = tmp_path / "fixture_mcp.py"
    script.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "server = FastMCP('test')\n"
        "@server.tool()\n"
        "def echo(text: str) -> str:\n    return text\n"
        "@server.tool()\n"
        "def hidden() -> str:\n    return 'hidden'\n"
        "server.run()\n",
        encoding="utf-8",
    )
    (config.ROOT / "config.toml").write_text(
        "[mcp.servers.fixture]\n"
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(script))}]\n"
        'tools = ["echo"]\n',
        encoding="utf-8",
    )
    registry = ToolRegistry()

    async def verify():
        assert await mcp_tools.mount(registry) == ["mcp_fixture_echo"]
        result = await registry.execute({
            "function": {"name": "mcp_fixture_echo", "arguments": {"text": "测试内容"}},
        })
        assert "测试内容" in result
        assert registry.get("mcp_fixture_hidden") is None

    asyncio.run(verify())


def test_runtime_usage_records_trace_without_prompt(agent_home, monkeypatch):
    def run(turn, prompt, provider, model, *, images):
        from backend.core import telemetry

        telemetry.usage({"input_tokens": 12, "output_tokens": 5, "cached_input_tokens": 4})
        yield {"delta": "记录了运行指标"}
        yield {"finish": {"reply": "记录了运行指标", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with _client() as client:
            frames = _frames(await client.post("/api/chat/send", headers=SSE, json={"text": "运行追踪"}))
            rows = (await client.get("/api/runtime/usage")).json()
            assert rows[0]["input_tokens"] == 12
            assert rows[0]["cached_input_tokens"] == 4
            assert rows[0]["runs"] == 1
            assert "运行追踪" not in str(rows)
            with storage.database() as db:
                row = db.execute("SELECT turn_id,outcome FROM runtime_traces").fetchone()
                assert row["turn_id"] == frames[0]["id"]
                assert row["outcome"] == "ok"

    asyncio.run(verify())


@pytest.mark.parametrize("approval_expired", [False, True])
def test_main_chat_timeout_reports_the_cause(agent_home, monkeypatch, approval_expired):
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "codex")
    prefix = "已完成前置检查。"

    def run(turn, prompt, provider, model, *, images):
        yield {"delta": prefix, "live": True}
        if approval_expired:
            args = {"action": "create", "kind": "dreaming", "at": "04:30"}
            decision = get_policy_engine().evaluate("manage_schedule", args)
            grant = get_approval_broker().request_and_wait_sync(
                "manage_schedule", decision, ctx=SafetyContext(message_id=turn["id"]),
                ttl_override=0,
            )
            assert grant.status == "expired"
        raise RuntimeIdleTimeout("stderr may contain sensitive context")

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with _client() as client:
            frames = _frames(await client.post("/api/chat/send", headers=SSE, json={"text": "检查任务"}))
        answer = frames[-1]["turn"]["reply"]
        assert answer == "".join(e["delta"] for e in frames if "delta" in e)
        assert answer.startswith(prefix)
        assert ("安全审批已过期" if approval_expired else "静默超时") in answer
        assert "登录" not in answer
        assert "stderr" not in answer
        with storage.database() as db:
            assert db.execute("SELECT outcome FROM runtime_traces").fetchone()[0] == "RuntimeIdleTimeout"

    asyncio.run(verify())


def test_adaptive_context_compaction(agent_home, monkeypatch):
    from backend.agent import compaction

    monkeypatch.delenv("AUTO_COMPACT_TURNS", raising=False)
    monkeypatch.delenv("AUTO_COMPACT_CHARS", raising=False)
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "4096")
    with storage.database() as db:
        db.executemany("""INSERT INTO messages(domain,content,reply,created_at,archived)
            VALUES('work',?,'',datetime('now'),0)""", [("项目讨论" * 500,)] * 7)
    assert compaction.maybe_auto_compact(provider="codex", model="default") is None
    result = compaction.maybe_auto_compact(provider="ollama", model="test-vision")
    assert result["compaction"]["source_count"] == 3


def test_ollama_wire_payload_contains_exact_image_bytes(monkeypatch):
    from base64 import b64encode
    from contextlib import asynccontextmanager

    from backend.runtime.adapters import RuntimeTurn, openai_compat

    observed = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield json.dumps({"message": {"content": "看到了"}, "done": True,
                              "done_reason": "stop", "prompt_eval_count": 120, "eval_count": 8})

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        @asynccontextmanager
        async def stream(self, method, url, *, json):
            observed.append(json)
            yield Response()

    monkeypatch.setattr(openai_compat.httpx, "AsyncClient", Client)
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")

    async def verify():
        turn = RuntimeTurn(
            messages=[{"role": "system", "content": "规则"}, {"role": "user", "content": "看图"}],
            model="vision", images=[("image/png", PNG), ("image/jpeg", JPEG)],
        )
        events = [event async for event in openai_compat.OllamaAdapter().stream(turn)]
        assert any(e.kind == "delta" and e.value == "看到了" for e in events)
        assert next(e for e in events if e.kind == "usage").meta["context_tokens"] == 120
        assert observed[0]["messages"][-1] == {
            "role": "user", "content": "看图", "images": [b64encode(data).decode() for data in (PNG, JPEG)],
        }

    asyncio.run(verify())


def test_memory_review_tracks_source_and_staleness(agent_home):
    from datetime import date

    from backend.knowledge import memory_review

    content = "# 个人画像\n- 仅工作日提醒运动\n"
    with storage.database() as db:
        mid = db.execute("""INSERT INTO messages(domain,content,reply,created_at,archived)
            VALUES('daily','确认条目','',datetime('now'),0)""").lastrowid
    storage.write_profile(content)
    with storage.database() as db:
        memory_review.observe(
            db, "profile", content, date(2025, 12, 1),
            source=mid, confirmed_entry="仅工作日提醒运动",
        )
        findings = memory_review.stale(db, date(2026, 12, 16))
        assert len(findings) == 1
        assert findings[0]["source_message_id"] == mid


def test_mcp_streamable_http_connects_to_configured_server(agent_home, monkeypatch):
    from functools import partial

    from mcp.server.fastmcp import FastMCP

    from backend.runtime import mcp_tools
    from backend.runtime.local_tools import ToolRegistry

    server = FastMCP("test", stateless_http=True, json_response=True)
    received = []

    @server.tool()
    def echo(text: str) -> str:
        received.append(text)
        return text

    (config.ROOT / "config.toml").write_text(
        '[mcp.servers.fixture]\nurl="http://localhost:8765/mcp"\ntools=["echo"]\n',
        encoding="utf-8",
    )
    app = server.streamable_http_app()
    monkeypatch.setattr(
        mcp_tools.httpx, "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app)),
    )

    async def verify():
        async with server.session_manager.run():
            registry = ToolRegistry()
            assert await mcp_tools.mount(registry) == ["mcp_fixture_echo"]
            await registry.execute({
                "function": {"name": "mcp_fixture_echo", "arguments": {"text": "HTTP"}},
            })
            assert received == ["HTTP"]

    asyncio.run(verify())


def test_wiki_revision_keeps_prompt_cache_prefix(agent_home):
    from backend.agent import harness
    from backend.knowledge import wiki

    turn = {"id": 1, "domain": "work", "content": "项目计划"}
    with storage.database() as db:
        before = harness.assemble_prompt(db, domain="work", turn=turn, text_for_model="项目计划")
    wiki.compile_page(wiki.Compile(title="项目计划", content="项目计划含预算和交付", space_slug="work"))
    with storage.database() as db:
        after = harness.assemble_prompt(db, domain="work", turn=turn, text_for_model="项目计划")
    assert before.prefix_hash == after.prefix_hash
    assert before.dynamic_suffix != after.dynamic_suffix


def test_embeddings_handles_null_wiki_columns_and_worker_survives_errors(agent_home, monkeypatch):
    with storage.database() as db:
        db.execute(
            """INSERT INTO wiki_pages(space_slug, slug, title, summary, conclusions, discipline_rule)
               VALUES('work', 'null-cols', '含空列页面', NULL, NULL, NULL)"""
        )
    monkeypatch.setattr(
        embeddings,
        "embed",
        lambda model, texts, **kw: [array("f", [1.0, 0.0]) for _ in texts],
    )
    assert embeddings.refresh_batch("test-embed") == 1
    with storage.database() as db:
        row = db.execute(
            "SELECT vector FROM search_embeddings WHERE kind='wiki'"
        ).fetchone()
        assert row is not None and row["vector"] is not None

    # worker() must catch unexpected exceptions and keep running instead of dying silently.
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "test-embed")
    calls = {"n": 0}

    def flaky_refresh(model):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AttributeError("simulated unexpected failure")
        return 0

    async def fake_sleep(_delay):
        if calls["n"] >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(embeddings, "refresh_batch", flaky_refresh)
    monkeypatch.setattr(embeddings.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(embeddings.worker())
    assert calls["n"] == 2


def test_core_tools_and_unknown_tool_recovery_across_cli_and_ollama(agent_home, monkeypatch):
    from backend.agent import agent, cli_chat, runtime_chat, tool_schemas
    from backend.runtime.adapters.base import RuntimeEvent

    for expected in (
        "read_skill",
        "dispatch_subtask",
        "present_options",
    ):
        assert expected in tool_schemas.CORE_TOOLS
    for hint_only in (
        "assign_space", "manage_routing_rule", "cancel_subtask", "retry_subtask",
        "list_todos", "manage_profile", "manage_echo", "save_to_wiki",
        "attach_reply_image", "manage_todo",
    ):
        assert hint_only not in tool_schemas.CORE_TOOLS
        assert hint_only in tool_schemas.TOOL_HINTS

    tool_schema = [
        {"type": "function", "function": {"name": "list_todos", "parameters": {}}}
    ]

    # Codex & Claude CLI adapters return recoverable tool_errors instead of raising ValueError.
    for provider in ("codex", "claude"):
        class FakeCliAdapter:
            name = provider

            async def stream(self, turn, cancel_event=None):
                yield RuntimeEvent("session", "00000000-0000-0000-0000-000000000002")
                yield RuntimeEvent("delta", '{"calls":[{"name":"ghost_tool","arguments":{}}]}')
                yield RuntimeEvent("done")

        adapter = FakeCliAdapter()
        monkeypatch.setattr(cli_chat, "get_adapter", lambda p, a=adapter: a)
        events = list(
            cli_chat.stream(
                provider,
                "default",
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                tool_schema,
            )
        )
        round_end = events[-1]["round_end"]
        assert round_end["tool_calls"] == []
        assert len(round_end["tool_errors"]) == 1
        assert "ghost_tool" in round_end["tool_errors"][0]["error"]

    # Ollama via runtime_chat returns recoverable tool_errors instead of raising RuntimeFailure.
    class FakeOllamaAdapter:
        name = "ollama"

        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent(
                "tool_calls",
                [{"id": "o1", "type": "function", "function": {"name": "ghost_tool", "arguments": "{}"}}],
            )
            yield RuntimeEvent("done", meta={"finish_reason": "tool_calls"})

    monkeypatch.setattr(runtime_chat, "get_adapter", lambda p: FakeOllamaAdapter())
    ol_events = list(
        runtime_chat.stream_round(
            "ollama",
            "qwen",
            [{"role": "user", "content": "hi"}],
            tool_schema,
        )
    )
    assert ol_events[-1]["round_end"]["tool_calls"] == []
    assert len(ol_events[-1]["round_end"]["tool_errors"]) == 1

    # End-to-end agent.run_turn recovers on round 2 after unknown tool in round 1.
    round_num = {"i": 0}

    def fake_stream_round(provider, model, messages, tools, effort="", **kw):
        round_num["i"] += 1
        if round_num["i"] == 1:
            yield {
                "round_end": {
                    "content": "",
                    "tool_calls": [],
                    "tool_errors": [{"id": "c1", "name": "ghost_tool", "error": "工具「ghost_tool」不可用"}],
                }
            }
        else:
            assert any("ghost_tool" in str(m.get("content", "")) for m in messages)
            yield {"delta": "已纠错并完成答复。"}
            yield {"round_end": {"content": "已纠错并完成答复。", "tool_calls": [], "tool_errors": []}}

    monkeypatch.setattr(runtime_chat, "stream_round", fake_stream_round)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','测试','',datetime('now'),0)"
        ).lastrowid
        turn = storage.fetch_turn(db, mid)
    out = list(agent.run_turn(turn, "测试", "codex", "default"))
    finish = next(e["finish"] for e in out if "finish" in e)
    assert finish["reply"] == "已纠错并完成答复。"
    assert round_num["i"] == 2


@pytest.mark.parametrize("mode", ["direct", "mcp", "interrupted"])
def test_wiki_page_metadata_reaches_live_results_and_chat_history(agent_home, monkeypatch, tmp_path, mode):
    from backend.agent import agent
    from backend.runtime.app_mcp import execute_mcp_call

    request = "请写入并查阅 Wiki"
    title = "缓存核验手记"
    monkeypatch.setattr(agent.checks, "configured", lambda: [])
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily',?,'',datetime('now'),0)",
            (request,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)

    save_args = {"title": title, "content": "冷启动前核对缓存容量。"}
    events_path = tmp_path / "wiki-tool-events.jsonl"
    rounds = 0

    def fake_round(provider, model, messages, schemas, effort="", **kwargs):
        nonlocal rounds
        rounds += 1
        calls = []
        if mode == "mcp" and rounds == 1:
            ctx = {"turn": turn, "events_file": str(events_path)}
            saved = execute_mcp_call("save_to_wiki", save_args, ctx)
            execute_mcp_call("read_wiki", {"page_id": saved["result"]["id"]}, ctx)
            execute_mcp_call("read_wiki", {"query": title}, ctx)
            for line in events_path.read_text().splitlines():
                yield {"mcp_tool_event": json.loads(line)}
        elif rounds == 1:
            calls = [("save_to_wiki", save_args)]
        elif rounds == 2:
            if mode == "interrupted":
                raise RuntimeIdleTimeout("model disconnected")
            saved = json.loads(messages[-1]["content"])
            calls = [("read_wiki", {"page_id": saved["result"]["id"]}), ("read_wiki", {"query": title})]
        yield {"round_end": {
            "content": "" if calls else "已核验 Wiki。",
            "tool_calls": [
                {"id": f"{rounds}-{index}", "function": {"name": name, "arguments": json.dumps(args)}}
                for index, (name, args) in enumerate(calls)
            ],
        }}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", fake_round)
    turn["_model"] = "test"
    events = list(web.generate_events(turn, cloud=True, provider="deepseek"))
    results = [event["tool_result"] for event in events if "tool_result" in event]
    with storage.database() as db:
        history = storage.fetch_turn(db, mid)["tool_calls"]
        page_id = db.execute("SELECT id FROM wiki_pages WHERE title=?", (title,)).fetchone()[0]

    expected = [{"id": page_id, "title": title}]
    if mode != "interrupted":
        expected += [expected[0], None]
    assert [event.get("wiki_page") for event in results] == expected
    assert [trace.get("wiki_page") for trace in history] == expected
    assert all(event["ok"] for event in results)
    assert history[0]["name"] == "save_to_wiki"
    assert "wiki_page_id" not in history[0]["arguments"]


@pytest.mark.parametrize(("provider", "request_text", "tool", "args"), [
    ("deepseek", "查查我的待办清单", "list_todos", {}),
    ("deepseek", "看看以前的复盘", "manage_echo", {"action": "list"}),
    ("deepseek", "把结论保存到 Wiki", "save_to_wiki", {"title": "兼容测试", "content": "测试写入"}),
    ("codex", "查查我的待办清单", "list_todos", {}),
    ("codex", "看看以前的复盘", "manage_echo", {"action": "list"}),
    ("codex", "把结论保存到 Wiki", "save_to_wiki", {"title": "兼容测试", "content": "测试写入"}),
])
def test_cold_tools_route_through_api_hints_or_native_mcp(
    agent_home, monkeypatch, provider, request_text, tool, args,
):
    from backend.agent import agent
    from backend.runtime import app_mcp

    monkeypatch.setattr(agent.checks, "configured", lambda: [])
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily',?,'',datetime('now'),0)",
            (request_text,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)

    def stream_round(provider, model, messages, tools, effort="", *, mcp_turn_ctx=None, **kwargs):
        if provider == "codex":
            advertised = {item.name for item in app_mcp.list_mcp_tools(mcp_turn_ctx)}
            assert tool not in advertised
            found = app_mcp.execute_mcp_call("search_tools", {"query": request_text}, mcp_turn_ctx)
            assert tool in {item["name"] for item in found["tools"]}
            result = app_mcp.execute_mcp_call(
                "invoke_app_tool", {"name": tool, "arguments": args}, mcp_turn_ctx,
            )
            assert result["ok"], result
        elif messages[-1]["role"] != "tool":
            assert tool in {item["function"]["name"] for item in tools}
            yield {"round_end": {"content": "", "tool_calls": [{
                "id": "route", "function": {"name": tool, "arguments": json.dumps(args)},
            }]}}
            return
        else:
            result = json.loads(messages[-1]["content"])
            assert result["ok"], result
        yield {"round_end": {"content": "已处理。", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream_round)
    result = list(agent.run_turn(turn, request_text, provider, "test"))
    assert result[-1]["finish"]["reply"] == "已处理。"
    if tool == "save_to_wiki":
        with storage.database() as db:
            assert db.execute(
                "SELECT 1 FROM wiki_pages WHERE title=?", (args["title"],),
            ).fetchone()


def test_direct_native_cli_reply_streams_without_check_cli_receipt(agent_home, monkeypatch):
    from backend.agent import agent, cli_chat
    from backend.runtime.adapters import RuntimeEvent

    class FakeAdapter:
        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent("delta", "我先检查一下。", {"message_id": "before"})
            yield RuntimeEvent("step", {"kind": "command", "status": "done"})
            yield RuntimeEvent("delta", "本机端点返回 200。", {"message_id": "after"})

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: FakeAdapter())
    monkeypatch.setattr(agent.checks, "configured", lambda: {})
    request = "请主聊直接执行 curl 查询本机测试端点。"
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) "
            "VALUES('daily',?,'',datetime('now'),0)",
            (request,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)

    events = list(agent.run_turn(turn, request, "codex", "default"))
    # Intermediate commentary before native command is withheld; only the clean final answer is emitted.
    assert [event["delta"] for event in events if "delta" in event] == [
        "本机端点返回 200。",
    ]
    assert any("status" in event for event in events)


def test_is_waiting_for_auth_avoids_false_positives_on_reports_and_prose():
    from backend.runtime import subtasks

    # Subtask #4 regression: normal engineering report mentioning "AGY 创建会话需要登录"
    assert not subtasks.is_waiting_for_auth(
        "done",
        "审查结论：本地链路正常，仅需注意 AGY 创建会话需要登录。",
        None,
    )
    # Long done report (>900 chars) never false-positives even with auth wording
    assert not subtasks.is_waiting_for_auth(
        "done",
        "详细报告\n" + ("分析正文内容。" * 200) + "\n等待用户完成登录",
        None,
    )
    # Done with report_path never false-positives
    assert not subtasks.is_waiting_for_auth(
        "done",
        "等待用户完成授权",
        None,
        report_path="subtask_4.md",
    )
    # Code block content inside done reply is stripped before matching
    assert not subtasks.is_waiting_for_auth(
        "done",
        "示例提示如下：\n```\n等待用户完成授权\n```\n以上仅供参考。",
        None,
    )
    # Genuine short blocking auth request in done state IS detected
    assert subtasks.is_waiting_for_auth(
        "done",
        "请在浏览器中点击链接完成授权登录，完成后告诉我继续。",
        None,
    )
    # Failed state with CLI login error IS detected
    assert subtasks.is_waiting_for_auth(
        "failed",
        None,
        "codex CLI error: Not logged in, please run codex login",
    )
    # Non-terminal / cancelled states always return False
    for st in ("queued", "running", "cancelled"):
        assert not subtasks.is_waiting_for_auth(st, "等待用户授权", "请先登录")


def test_ollama_messages_does_not_mutate_caller_messages():
    from backend.runtime.adapters.openai_compat import _ollama_messages

    original = [{"role": "user", "content": "看图"}]
    native = _ollama_messages(original)
    native[0]["images"] = ["base64payload"]
    assert "images" not in original[0]


def test_mcp_call_avoids_parameter_name_collisions_and_mounts_concurrently(agent_home, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from backend.runtime import mcp_tools
    from backend.runtime.local_tools import ToolRegistry

    called_with = {}
    started = []
    release = asyncio.Event()

    class FakeSession:
        def __init__(self, srv):
            self.srv = srv

        async def list_tools(self, cursor=None):
            started.append(self.srv.name)
            if len(started) == 2:
                release.set()
            await asyncio.wait_for(release.wait(), timeout=2)
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="inspect",
                        description="inspect server",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "server": {"type": "string"},
                                "tool": {"type": "string"},
                                "cancel_event": {"type": "string"},
                            },
                        },
                    )
                ],
                nextCursor=None,
            )

        async def call_tool(self, tool, arguments):
            called_with["tool"] = tool
            called_with["arguments"] = arguments
            return SimpleNamespace(structuredContent={"ok": True, "echo": arguments}, content=[], isError=False)

    @asynccontextmanager
    async def fake_connect(srv):
        yield FakeSession(srv)

    servers = [
        mcp_tools.Server("s1", frozenset({"inspect"}), url="http://localhost:9001/mcp"),
        mcp_tools.Server("s2", frozenset({"inspect"}), url="http://localhost:9002/mcp"),
    ]
    monkeypatch.setattr(mcp_tools, "_servers", lambda: servers)
    monkeypatch.setattr(mcp_tools, "_connect", fake_connect)

    async def verify():
        registry = ToolRegistry()
        # If mount() were serial, waiting on both servers to start simultaneously would timeout!
        names = await mcp_tools.mount(registry)
        assert names == ["mcp_s1_inspect", "mcp_s2_inspect"]
        res = await registry.execute(
            {
                "function": {
                    "name": "mcp_s1_inspect",
                    "arguments": {"server": "prod", "tool": "status", "cancel_event": "manual"},
                }
            }
        )
        result = json.loads(res)
        assert result["_untrusted_external_data"] is True
        assert result["data"]["echo"]["server"] == "prod"
        assert called_with == {
            "tool": "inspect",
            "arguments": {"server": "prod", "tool": "status", "cancel_event": "manual"},
        }

    asyncio.run(verify())


def test_confirmed_entry_strips_bullet_prefix_and_claude_provider_allowed(agent_home):
    from datetime import date

    from backend import app as app_mod
    from backend.api.settings import SettingsPatch
    from backend.knowledge import memory_review

    patch = SettingsPatch(main_provider="claude", default_subtask_provider="claude")
    assert patch.main_provider == "claude"
    assert patch.default_subtask_provider == "claude"
    assert app_mod.Chat(provider="claude", text="hello").provider == "claude"

    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('daily','规则','',datetime('now'),0)"
        ).lastrowid
        memory_review.observe(
            db,
            "behavior",
            "# 交互规则\n- 回复尽量简洁\n",
            date(2026, 12, 17),
            source=mid,
            confirmed_entry="- 回复尽量简洁",
        )
        row = db.execute(
            "SELECT source_message_id, confirmed_on FROM memory_confirmations WHERE kind='behavior' AND text='回复尽量简洁'"
        ).fetchone()
        assert row["source_message_id"] == mid
        assert row["confirmed_on"] == "2026-12-17"


@pytest.mark.parametrize("provider", ["agy", "dsh"])
def test_tool_free_cli_turn(agent_home, monkeypatch, provider):
    from backend.agent import cli_chat
    from backend.runtime.adapters import agy, dsh
    from backend.runtime.adapters.base import RuntimeEvent

    turns = []

    async def capture(self, turn, cancel_event=None):
        turns.append(turn)
        yield RuntimeEvent("delta", "ok")
        yield RuntimeEvent("done")

    adapter = agy.AgyAdapter if provider == "agy" else dsh.DshAdapter
    monkeypatch.setattr(adapter, "stream", capture)
    list(cli_chat.stream(provider, "default", [{"role": "user", "content": "hi"}], None,
                         allow_tools=False, web_settings=object(), steer_hook=object()))
    turn, = turns
    assert not turn.main_session and turn.midloop_steer is None
    assert turn.auxiliary and not turn.allow_native_tools and turn.web_backend == "off"


AGY_WEB_DENY = {"read_url(*)", "execute_url(*)", "search_web(*)", "google_search(*)"}
AGY_DENY = AGY_WEB_DENY | {
    "read_file(*)", "write_file(*)", "command(*)", "mcp(*)", "download_url(*)",
}


@pytest.mark.parametrize("auxiliary,web,expected", [
    (True, "off", AGY_DENY),
    (False, "off", AGY_WEB_DENY),
    (False, "native", set()),
])
def test_agy_text_permissions(monkeypatch, auxiliary, web, expected):
    from backend.runtime.adapters import agy
    from backend.runtime.adapters.base import RuntimeTurn

    monkeypatch.setattr(agy.config, "AGY_BIN", "agy")
    commands = []

    class Captured(Exception):
        pass

    def capture(cmd, *args, **kwargs):
        commands.append(cmd)
        raise Captured

    monkeypatch.setattr(agy, "managed_process", capture)

    async def verify():
        turn = RuntimeTurn(messages=[{"role": "user", "content": "hi"}],
                           auxiliary=auxiliary, allow_native_tools=False, web_backend=web)
        with pytest.raises(Captured):
            async for _ in agy.AgyAdapter().stream(turn):
                pass

    asyncio.run(verify())
    cmd, = commands
    assert cmd.count("--settings") == int(bool(expected))
    if expected:
        assert set(json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]) == expected


@pytest.mark.parametrize("auxiliary", [False, True])
@pytest.mark.parametrize("text,usage_data,total,meta", [
    ("看图", {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}, 150,
     {"input_tokens": 120, "output_tokens": 30, "context_tokens": 120}),
    ("", {"inputTokens": 120}, None, {"input_tokens": 120, "context_tokens": 120}),
    ("", {"input_tokens": 120, "output_tokens": 0}, 120,
     {"input_tokens": 120, "output_tokens": 0, "context_tokens": 120}),
    ("", {}, None, {"context_tokens": 210}),
])
def test_agy_image_reply_emits_session_and_usage(monkeypatch, tmp_path, auxiliary, text, usage_data, total, meta):
    from base64 import b64encode
    from contextlib import asynccontextmanager

    from backend.runtime.adapters import agy
    from backend.runtime.adapters.base import RuntimeTurn

    monkeypatch.setattr(agy.config, "AGY_BIN", "/usr/bin/agy")

    @asynccontextmanager
    async def fake_proc(*args, **kwargs):
        cmd = args[0]
        if auxiliary:
            assert cmd[1] == "--settings"
            assert set(json.loads(cmd[2])["permissions"]["deny"]) == AGY_DENY
            assert cmd[3:] == [
                "acp", "--sandbox", "--disable-telemetry", "--include-default-customizations=false",
                "--log-file", str(tmp_path / "acp.log"),
            ]
        else:
            assert cmd[-2:] == ["acp", "--sandbox"]
            assert "--settings" not in cmd
        yield object()

    class FakeRpc:
        def __init__(self, proc, version=True):
            self.notifs = [
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "acp-sess-123",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "这是一张截图。"},
                        }
                    },
                }
            ]

        async def request(self, method, params, cancel_event=None):
            if method == "initialize":
                return {"agentCapabilities": {"promptCapabilities": {"image": True}}}
            if method == "session/new":
                assert params["mcpServers"] == []
                return {
                    "sessionId": "acp-sess-123",
                    "modes": {"currentModeId": "plan", "availableModes": [{"id": "plan"}]},
                }
            if method == "session/prompt":
                assert params["prompt"] == [
                    {"type": "text", "text": text},
                    {"type": "image", "mimeType": "image/png", "data": b64encode(PNG).decode()},
                    {"type": "image", "mimeType": "image/jpeg", "data": b64encode(JPEG).decode()},
                ]
                if not usage_data:
                    self.notifs.append({"method": "session/update", "params": {
                        "sessionId": "acp-sess-123",
                        "update": {"sessionUpdate": "usage_update", "used": 210},
                    }})
                return {"usage": usage_data}
            return {}

        def drain_notifications(self):
            return list(self.notifs)

    monkeypatch.setattr(agy, "managed_process", fake_proc)
    monkeypatch.setattr(agy, "JsonRpcChannel", FakeRpc)

    async def verify():
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": text}],
            auxiliary=auxiliary, isolated_auxiliary=auxiliary, allow_native_tools=False,
            workdir=str(tmp_path),
            images=[("image/png", PNG), ("image/jpeg", JPEG)],
        )
        events = [e async for e in agy.AgyAdapter().stream(turn)]
        kinds = [e.kind for e in events]
        assert "session" in kinds
        assert "usage" in kinds
        assert "delta" in kinds
        assert "done" in kinds
        sess = next(e for e in events if e.kind == "session")
        usage = next(e for e in events if e.kind == "usage")
        assert sess.value == "acp-sess-123"
        assert usage.value == total
        assert usage.meta == meta

    asyncio.run(verify())


def test_multipart_turn_stream_history_download_and_interrupted_followup(agent_home, monkeypatch):
    from pathlib import Path

    observed = []

    def run(turn, prompt, provider, model, *, images):
        observed.append(images)
        yield {"finish": {"reply": "看到了", "tool_calls": []}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def verify():
        async with _client() as client:
            parts = [
                ("file", ("note.txt", b"notes", "text/plain")),
                ("files", ("same", PNG, "application/octet-stream")),
                ("files", ("same", JPEG, "application/octet-stream")),
            ]
            frames = _frames(await client.post("/api/chat", files=parts, headers=SSE))
            first, final = frames[0], frames[-1]["turn"]
            mid = first["id"]
            attachments = first["attachments"]
            assert final["attachments"] == attachments
            assert first["attachment"] == "note.txt" and first["mime"] == "application/octet-stream"
            assert [(item["name"], item["mime"]) for item in attachments] == [
                ("note.txt", "application/octet-stream"), ("same", "image/png"), ("same", "image/jpeg"),
            ]
            assert (await client.get(f"/api/messages/{mid}/attachment")).content == b"notes"
            for item, data in zip(attachments, (b"notes", PNG, JPEG), strict=True):
                response = await client.get(f"/api/messages/{mid}/attachments/{item['id']}")
                assert response.content == data
                assert response.headers["content-type"] == item["mime"]
                assert (await client.get(f"/api/messages/{mid + 100}/attachments/{item['id']}")).status_code == 404
            history = (await client.get("/api/messages", params={"view": "history"})).json()["messages"]
            assert [turn["id"] for turn in history] == [mid]
            assert history[0]["attachments"] == attachments
            assert (await client.get(f"/api/messages/{mid}")).json()["attachments"] == attachments
            with storage.database() as db:
                paths = [Path(row["file_path"]) for row in db.execute(
                    "SELECT file_path FROM attachments WHERE message_id=? ORDER BY id", (mid,),
                )]
                assert len(set(paths)) == 3
                assert [path.read_bytes() for path in paths] == [b"notes", PNG, JPEG]
                assert db.execute("SELECT content FROM memory_entries WHERE id=?", (mid,)).fetchone()[0] == "附件 [note.txt], [same], [same]"
                assert db.execute("SELECT count(*) FROM memory_entries WHERE id=?", (mid,)).fetchone()[0] == 1
                db.execute("UPDATE messages SET reply='Interrupted',context_kind='interrupted' WHERE id=?", (mid,))
            assert (await client.post("/api/chat/send", json={"text": "继续看图"}, headers=SSE)).status_code == 200

    asyncio.run(verify())
    assert observed == [[("image/png", PNG), ("image/jpeg", JPEG)]] * 2


@pytest.mark.real_storage_init
@pytest.mark.parametrize("has_file_path", [False, True])
def test_legacy_attachments_migrate_in_place(agent_home, has_file_path):
    with storage.database() as db:
        db.execute("DROP VIEW memory_entries")
        db.execute("DROP TABLE attachments")
        db.execute(
            "CREATE TABLE attachments(message_id INTEGER PRIMARY KEY REFERENCES messages, name TEXT, mime TEXT, data BLOB"
            + (", file_path TEXT)" if has_file_path else ")"),
        )
        db.execute("CREATE VIEW memory_entries AS SELECT name FROM attachments")
        mid = db.execute(
            "INSERT INTO messages(created_at,content,reply,archived) VALUES('2026-12-18','','',0)"
        ).lastrowid
        db.execute(
            "INSERT INTO attachments(message_id,name,mime,data) VALUES(?,?,?,?)",
            (mid, "legacy.png", "image/png", PNG),
        )
        if has_file_path:
            db.execute("UPDATE attachments SET file_path='/old/upload.png'")
    storage.init()
    storage.init()
    with storage.database() as db:
        old = db.execute("SELECT * FROM attachments").fetchone()
        assert (old["id"], old["message_id"], old["data"]) == (mid, mid, PNG)
        assert old["file_path"] == ("/old/upload.png" if has_file_path else None)
        assert storage.fetch_turn(db, mid)["attachments"] == [{"id": mid, "name": "legacy.png", "mime": "image/png"}]
        storage.save_attachments(db, mid, [("next.png", "image/png", PNG)])
        assert [item["name"] for item in storage.fetch_turn(db, mid)["attachments"]] == ["legacy.png", "next.png"]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_attachment_limits_validate_entire_batch_before_saving(agent_home):
    from backend.api.chat import MAX_ATTACHMENT_BYTES

    payload = ("shot.png", PNG, "image/png")

    async def verify():
        async with _client() as client:
            path = "/api/chat/upload"
            for files in (
                [("file", payload), *(("files", payload) for _ in range(5))],
                [("files", payload), ("files", ("empty.png", b"", "image/png"))],
                [("files", payload), ("files", ("large.png", b"x" * (MAX_ATTACHMENT_BYTES + 1), "image/png"))],
            ):
                assert (await client.post(path, files=files)).status_code == 413
        with storage.database() as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM attachments").fetchone()[0] == 0

    asyncio.run(verify())


def test_attachment_files_are_removed_when_batch_rolls_back(agent_home, monkeypatch):
    original = storage.save_upload_file

    def save(mid, name, data, **options):
        if name == "broken":
            raise OSError("模拟附件保存失败")
        return original(mid, name, data, **options)

    monkeypatch.setattr(storage, "save_upload_file", save)
    with pytest.raises(OSError, match="模拟附件保存失败"), storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(created_at,content,reply,archived) VALUES('2026-12-18','','',0)"
        ).lastrowid
        storage.save_attachments(db, mid, [("first.png", "image/png", PNG), ("broken", "image/png", PNG)])
    assert not list((storage.ROOT / "uploads").glob("*/*"))
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM attachments").fetchone()[0] == 0


def test_codex_app_server_sends_two_images_in_the_same_turn(monkeypatch):
    from base64 import b64encode
    from contextlib import asynccontextmanager

    from backend.runtime.adapters import RuntimeTurn, codex

    @asynccontextmanager
    async def process(*args, **kwargs):
        yield object()

    class Rpc:
        async def request(self, method, params, **kwargs):
            if method == "thread/start":
                return {"thread": {"id": "thread-1"}}
            assert method == "turn/start"
            assert params["input"] == [
                {"type": "text", "text": "对比", "text_elements": []},
                {"type": "image", "url": f"data:image/png;base64,{b64encode(PNG).decode()}"},
                {"type": "image", "url": f"data:image/jpeg;base64,{b64encode(JPEG).decode()}"},
            ]
            return {"turn": {"id": "turn-1"}}

        async def next_notification(self, cancel):
            return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    async def initialize(*args):
        return Rpc(), False

    adapter = codex.CodexAppServerAdapter()
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    monkeypatch.setattr(adapter, "_env", lambda: {})
    monkeypatch.setattr(adapter, "_initialize", initialize)
    monkeypatch.setattr(codex, "managed_process", process)

    async def verify():
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "对比"}],
            images=[("image/png", PNG), ("image/jpeg", JPEG)],
        )
        assert [event.kind async for event in adapter.stream(turn)] == ["session", "progress", "done"]

    asyncio.run(verify())


def test_claude_keeps_both_image_blocks_after_resume_fallback(monkeypatch, tmp_path):
    from base64 import b64encode
    from contextlib import asynccontextmanager

    from backend.runtime.adapters import RuntimeFailure, RuntimeTurn, claude

    commands = []
    inputs = []

    @asynccontextmanager
    async def process(argv, *args, **kwargs):
        commands.append(argv)
        yield object()

    async def send(proc, packet):
        inputs.append(packet["message"]["content"])

    async def read(*args):
        if len(commands) == 1:
            raise RuntimeFailure("模拟会话不存在")
        return ({"type": "result", "subtype": "success", "result": "已看图"}, False)

    adapter = claude.ClaudeBareAdapter()
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "CLAUDE_BIN", "claude")
    monkeypatch.setattr(adapter, "_api_key", lambda: "test")
    monkeypatch.setattr(claude, "managed_process", process)
    monkeypatch.setattr(claude, "send_jsonl", send)
    monkeypatch.setattr(claude, "_read_frame_or_steer", read)

    async def verify():
        turn = RuntimeTurn(
            messages=[{"role": "user", "content": "看图"}],
            images=[("image/png", PNG), ("image/jpeg", JPEG)],
            session_id="33ef4bf3-fd4b-46ec-81a2-6990eb5d42b9",
        )
        assert [event.kind async for event in adapter.stream(turn)] == ["delta", "done"]

    asyncio.run(verify())
    assert "--resume" in commands[0] and "--resume" not in commands[1]
    assert inputs == [[
        {"type": "text", "text": "看图"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64encode(PNG).decode()}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64encode(JPEG).decode()}},
    ]] * 2


def test_quote_and_context_redact_credentials_in_place(agent_home, monkeypatch):
    secret = "Abc!9xK2mP7q"
    question = "应用密码是什么"
    reply = f"1. 应用密码：打开设置。密码是 {secret}。操作说明结束。"
    monkeypatch.setattr(storage, "read_profile", lambda: f"# 个人画像\n偏好普通话。密码是 {secret}。")
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,?,datetime('now'),0)",
            (question, reply),
        ).lastrowid
        db.execute(
            "INSERT INTO session_compactions(upto_message_id,source_count,summary,mode,created_at) "
            "VALUES(?,1,?,'manual',datetime('now'))",
            (mid, f"压缩摘要保留操作步骤。密码是 {secret}。"),
        )
        messages = storage.context_messages(db, "SYS", "下一步", None, include_profile=True)
    assert web.read_quote(mid, "user") == question
    assert web.read_quote(mid, "assistant") == reply.replace(secret, "[已脱敏]")
    assert {"role": "assistant", "content": reply.replace(secret, "[已脱敏]")} in messages
    assert "偏好普通话" in messages[0]["content"]
    assert "压缩摘要保留操作步骤" in messages[0]["content"]
    assert secret not in str(messages)


@pytest.mark.parametrize(("request_text", "dispatch"), [
    ("检查登录状态接口为什么返回 401", True),
    ("为什么主聊直接处理会卡住，帮我派个子任务排查一下", True),
    ("请主聊直接处理，帮我派个子任务核验结果", True),
    ("请主聊直接处理这个问题", False),
    ("请检查本机 CLI 登录状态", False),
    ("授权好了", True),
])
def test_agent_preserves_technical_reply_and_dispatch_intent(agent_home, monkeypatch, request_text, dispatch):
    from backend.agent import agent

    answer = "我先查看一下方案边界。登录中间件应校验会话，再返回 401。"
    rounds = []
    monkeypatch.setattr(agent.checks, "configured", lambda: [])

    def fake_round(provider, model, messages, tools, effort="", **kwargs):
        rounds.append({item["function"]["name"] for item in tools})
        yield {"round_end": {"content": answer, "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", fake_round)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'',datetime('now'),0)",
            (request_text,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)
    result = list(agent.run_turn(turn, request_text, "deepseek", "test"))[-1]["finish"]
    assert len(rounds) == 1
    assert ("dispatch_subtask" in rounds[0]) is dispatch
    assert result["reply"] == answer


@pytest.mark.parametrize("reply", [
    "这段逻辑会把结果已写入数据库缓存字段，你不需要手动处理。",
    "之前你已保存的早报时间是 08:30。",
    "重启后规则已生效。",
    "日志显示“我已保存配置”。",
    '日志显示 "我已保存配置"。',
    "`我已保存配置` 是示例输出。",
    "```text\n我已保存配置。\n```\n以上是程序示例。",
    "已保存了吗？",
    "好的，已写入规则吗？",
    "已更新行为规则了吗。",
    "好的，尚未保存。",
    "未写入规则。请检查权限。",
    "好的，我没有保存配置。",
    "已保存的规则会随项目同步。",
    "已保存规则的用户可以继续。",
    "数据库已保存配置。",
])
def test_guarded_stream_preserves_prose_and_quoted_write_claims(reply):
    calls = []

    def run(prompt):
        calls.append(prompt)
        yield {"finish": {"reply": reply, "tool_calls": []}}

    assert list(web.guarded_stream(run, "解释状态"))[-1]["finish"]["reply"] == reply
    assert calls == ["解释状态"]


@pytest.mark.parametrize("reply", [
    "已写入规则。",
    "好的，已保存。",
    "已记下。",
    "已记住你的偏好。",
    "已更新行为规则。",
    "已加入待办。",
    "已删除待办。",
    "好的，我已为你保存规则。",
    "没问题，我刚刚帮你更新了个人画像。",
    "- **已写入**：新规则。",
    "1. 已保存设置。",
])
def test_guarded_stream_retries_and_blocks_unverified_write_claims(reply):
    calls = []

    def run(prompt):
        calls.append(prompt)
        yield {"finish": {"reply": reply, "tool_calls": []}}

    assert list(web.guarded_stream(run, "保存请求"))[-1]["finish"]["reply"] == "未能确认写入成功。"
    assert len(calls) == 2
    assert "[Host correction] The previous reply claimed a write" in calls[-1]


@pytest.mark.parametrize(("name", "ok", "expected"), [
    ("manage_behavior", True, "已写入规则。"),
    ("log_record", True, "未能确认写入成功。"),
    ("manage_behavior", False, "未能确认写入成功。\n偏好操作中出现失败：偏好写入未成功"),
])
def test_guarded_stream_checks_corresponding_write_evidence(name, ok, expected):

    def run(prompt):
        yield {"finish": {"reply": "已写入规则。", "tool_calls": [
            {"name": name, "arguments": {"action": "append"}, "ok": ok},
        ]}}

    assert list(web.guarded_stream(run, "保存请求"))[-1]["finish"]["reply"] == expected


def test_guarded_stream_warns_after_live_unverified_write_claim():
    reply = "好的，已保存。"

    def run(prompt):
        yield {"delta": reply, "live": True}
        yield {"finish": {"reply": reply, "tool_calls": []}}

    events = list(web.guarded_stream(run, "保存请求"))
    assert events[0]["delta"] == reply
    assert "未检测到成功的写入工具调用" in events[-1]["finish"]["reply"]


@pytest.mark.parametrize("failure", [
    "AssertionError: 未登录用户访问 /api/me 应返回 401",
    "test_unauthenticated: expected 'not authorized'",
    "FAILED tests/test_login.py::test_logout - AssertionError: Not logged in",
    "not authorized",
])
def test_failed_business_tests_do_not_wait_for_cli_auth(failure):
    from backend.runtime import subtasks

    assert not subtasks.is_waiting_for_auth("failed", None, failure)
    assert not subtasks.is_waiting_for_auth("done", "如果用户遇到 401，提示 please log in。", None)


def test_agent_auth_followup_requires_a_real_waiting_task(agent_home, monkeypatch):
    from backend.agent import agent
    from backend.runtime import subtasks

    monkeypatch.setattr(subtasks, "resolve_route", lambda *args, **kwargs: ("codex", "default", None))
    request = "授权好了"
    with storage.database() as db:
        parent = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('检查工具登录状态','',datetime('now'),0)"
        ).lastrowid
    task = subtasks.enqueue_for_message(parent, None, "检查工具登录状态", target_provider="codex")
    with storage.database() as db:
        db.execute(
            "UPDATE subtasks SET status='failed', error='tool CLI error: Not logged in' WHERE id=?",
            (task["id"],),
        )
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'',datetime('now'),0)",
            (request,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)

    monkeypatch.setattr(agent.checks, "configured", lambda: [])

    def fake_round(provider, model, messages, tools, effort="", **kwargs):
        assert "dispatch_subtask" not in {item["function"]["name"] for item in tools}
        yield {"round_end": {"content": "可以用工具的登录状态命令复查。", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", fake_round)
    finish = list(agent.run_turn(turn, request, "deepseek", "test"))[-1]["finish"]
    assert finish["reply"] == "可以用工具的登录状态命令复查。"


def test_embeddings_revisit_previously_filtered_text_and_redact_before_indexing(agent_home, monkeypatch):
    captured = []
    with storage.database() as db:
        db.execute("DROP TRIGGER embeddings_message_UPDATE_v2")
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,?,datetime('now'),0)",
            ("应用密码是什么", "打开设置。密码是 Abc!9xK2mP7q。"),
        ).lastrowid
        db.execute("INSERT INTO search_embeddings VALUES('message',?,'test',NULL)", (mid,))
        embeddings.ensure_schema(db)

    def embed(model, texts, **kwargs):
        captured.extend(texts)
        return [array("f", [1.0, 0.0]) for _ in texts]

    monkeypatch.setattr(embeddings, "embed", embed)
    assert embeddings.refresh_batch("test") == 1
    assert captured == ["应用密码是什么\n打开设置。密码是 [已脱敏]。"]


@pytest.mark.parametrize("mode", ["handoff", "auto"])
def test_custom_route_compaction_clears_native_history(agent_home, monkeypatch, mode):
    from backend.agent import compaction
    from backend.plugins.sdk import ProviderCapabilities, ProviderDescriptor
    from backend.runtime.provider_registry import RegisteredProvider, registry

    descriptor = ProviderDescriptor("profile-gw", "Gateway", capabilities=ProviderCapabilities("codex_profile"))
    monkeypatch.setitem(registry._entries, "profile-gw", RegisteredProvider("example-plugin", descriptor, None, None))
    with storage.database() as db:
        db.executemany("INSERT INTO messages(domain,content,reply,created_at,archived) VALUES ('work',?,'reply',datetime('now'),0)", [("message",)] * 6)
    keys = ["codex_main_thread_id", "claude_main_thread_id", "dsh_main_thread_id", "provider_thread:profile-gw:id"]
    storage.set_settings(dict.fromkeys(keys, "old-session"))
    if mode == "auto":
        from backend.core import telemetry

        trace = telemetry.Trace()
        trace.add_usage({"context_tokens": 120000})
        with storage.database() as db:
            mid = db.execute("SELECT max(id) FROM messages").fetchone()[0]
            trace.save(db, "profile-gw", "sample", "ok", turn_id=mid, session_epoch=0)
        assert compaction.maybe_auto_compact(provider="profile-gw", model="sample")["compacted"]
    else:
        assert compaction.prepare_handoff("profile-gw", "sample", "codex", "default")
    assert all(storage.get_settings()[key] == "" for key in keys)


def test_profile_auxiliary_round_cannot_resume_or_use_native_tools(agent_home, monkeypatch):
    from backend.agent import cli_chat, runtime_chat
    from backend.runtime.adapters import RuntimeEvent

    turns = []

    class Profile:
        supports_mcp = True

        def web_capability_key(self):
            return "isolated"

        async def stream(self, turn, cancel_event=None):
            turns.append(turn)
            yield RuntimeEvent("delta", "ok")
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda _: Profile())
    monkeypatch.setattr(cli_chat.runtime_registry, "is_profile", lambda p: p == "example-profile")
    list(runtime_chat.stream_round(
        "example-profile", "sample", [{"role": "user", "content": "notice"}], None,
        allow_tools=False, native_prompt=object(), session_state={"session_id": "prior"},
        mcp_turn_ctx={"turn": {"id": 1}}, web_settings=object(), steer_hook=object(),
    ))
    assert len(turns) == 1
    for request in turns:
        assert request.auxiliary and not request.allow_native_tools
        assert not request.app_mcp_context and not request.session_id
        assert request.web_backend == "off" and not request.web_mcp
        assert request.midloop_steer is None

def test_embedding_search_skips_unconfigured_or_empty_index(agent_home, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("disabled or empty vector search should not process the query")

    monkeypatch.setattr(embeddings, "embed", unexpected)
    monkeypatch.setattr(embeddings, "redact_secrets", unexpected)
    monkeypatch.delenv("OLLAMA_EMBED_MODEL", raising=False)
    assert embeddings.search(None, "message", "问题", domain=None, limit=1) == []
    monkeypatch.setenv("OLLAMA_EMBED_MODEL", "test")
    with storage.database() as db:
        assert embeddings.search(db, "wiki", "问题", domain=None, limit=1) == []


def test_pending_inbox_reaches_old_cards_and_replays_one_reply(agent_home, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from backend.knowledge import dreaming

    monkeypatch.setattr(dreaming, "meta", lambda: {"pending_proposals": [{"id": "night"}]})
    card, _ = decisions.normalize_decision({"question": "先做哪项？", "options": ["复核", "留待明天"]})
    del card["card_id"], card["state_version"]
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(created_at, content, reply, archived, decision) VALUES(datetime('now', '-9 days'), '', '', 0, ?)",
            (json.dumps(card),),
        ).lastrowid
        db.executemany(
            "INSERT INTO messages(created_at, content, reply, archived) VALUES(datetime('now'), ?, '', 0)",
            [(f"更新 {i}",) for i in range(105)],
        )
        db.execute(
            "INSERT INTO messages(created_at, content, reply, archived, decision, filed) VALUES(datetime('now'), '', '', 0, ?, 1)",
            (json.dumps(card),),
        )
        plugin, _ = decisions.normalize_decision({"question": "插件需要确认", "options": ["继续", "暂停"]})
        plugin["attention_source"] = {"plugin_id": "calendar", "item_key": "gate", "revision": 2}
        plugin_mid = db.execute(
            "INSERT INTO messages(created_at, content, reply, archived, decision, system_record) VALUES(datetime('now'), '', '', 0, ?, 1)",
            (json.dumps(plugin),),
        ).lastrowid
        stamp = datetime.now(UTC)
        for aid, expires_at in (("active", stamp + timedelta(minutes=5)), ("expired", stamp - timedelta(minutes=5))):
            db.execute("""INSERT INTO approvals(id, scope_type, adapter, risk_level, category, tool_name,
                action_summary, rule_id, fingerprint, session_key, created_at, expires_at)
                VALUES(?, 'main_chat', 'test', 'L2', 'schedule_change', 'test',
                '测试操作', 'test', 'test', 'main', ?, ?)""", (aid, stamp.isoformat(), expires_at.isoformat()))

    async def verify():
        async with _client() as client:
            active = (await client.get("/api/messages")).json()["messages"]
            assert mid not in [turn["id"] for turn in active]
            inbox = (await client.get("/api/pending-decisions")).json()
            assert (inbox["count"], inbox["high_risk_count"], inbox["proposal_count"]) == (3, 1, 1)
            approval, plugin_item, old_item = inbox["items"]
            assert approval["item_uid"] == "approval:active"
            assert plugin_item["message_id"] == plugin_mid
            assert old_item["item_uid"] == f"decision:{mid}:legacy_{mid}"
            partial = (await client.get("/api/pending-decisions?limit=1&offset=2")).json()
            assert partial["items"] == [old_item]
            assert partial["count"] == 3

            body = {"provider": "local", "text": "选择复核", "decision_reply": {
                "message_id": mid, "mode": "option", "answers": [{"option_id": "o1"}],
                "item_uid": old_item["item_uid"], "expected_version": 2, "idempotency_key": "phone",
            }}
            wrong = await client.post("/api/chat/send", json=body)
            assert wrong.status_code == 409
            assert wrong.json()["detail"]["code"] == "DECISION_CHANGED"
            body["decision_reply"]["expected_version"] = 1
            responses = await asyncio.gather(*(
                client.post("/api/chat/send", json=body, headers={"X-Neko-Client-Id": "phone"})
                for _ in range(2)
            ))
            assert all(response.status_code == 200 for response in responses), [r.text for r in responses]
            first, retry = [response.json()["turn"] for response in responses]
            assert first["id"] == retry["id"]
            body["decision_reply"]["idempotency_key"] = "desktop"
            stale = await client.post("/api/chat/send", json=body)
            assert stale.status_code == 409
            detail = stale.json()["detail"]
            assert (detail["current_version"], detail["resolution_summary"], detail["client_id"]) == (2, "复核", "phone")
            assert detail["latest"]["decision"]["resolution"]["reply_message_id"] == first["id"]
            assert (await client.get("/api/pending-decisions")).json()["count"] == 2

    asyncio.run(verify())
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages WHERE content='选择复核'").fetchone()[0] == 1


def test_large_attachment_and_codex_frame(agent_home, monkeypatch):
    from backend.core import media
    from backend.runtime.adapters.codex import CODEX_LINE_LIMIT

    limit = 30 << 20
    assert media.MAX_IMAGE_BYTES == media.MAX_ATTACHMENT_BYTES == limit
    assert CODEX_LINE_LIMIT > 2 * (limit * 4 // 3)
    monkeypatch.setattr(web, 'respond', lambda *args, **kw: {'sizes': [len(item[2]) for item in args[5]]})

    async def verify():
        async with _client() as client:
            response = await client.post('/api/chat/upload', files={'file': ('image.png', PNG.ljust(limit, b'x'), 'image/png')})
            assert response.json() == {'sizes': [limit]}
    asyncio.run(verify())


@pytest.fixture
def quote_source(agent_home):
    reply = "开头。适合引用的一句。结尾。" + "长" * 510
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,?,datetime('now'),0)",
            ("请解释这段话", reply),
        ).lastrowid
    return mid, reply


def test_read_quote_excerpt_cleans_and_redacts_before_limiting(quote_source):
    from backend.core.reply_limits import QUOTE_EXCERPT_MAX_CHARS

    mid, reply = quote_source
    assert web.read_quote(mid, "assistant") == reply
    assert web.read_quote(mid, "assistant", " \u200b\t\n") == reply
    assert web.read_quote(mid, "assistant", " \t第一列\t第二列\r\n\u200b下一行\x03 ") == "第一列 第二列\n下一行"
    with pytest.raises(web.HTTPException) as error:
        web.read_quote(mid, "assistant", "坏\x00字符")
    assert error.value.status_code == 400

    start = "📝" * (QUOTE_EXCERPT_MAX_CHARS - 12) + " 密码是 "
    secret = "Abc!9xK2mP7q"
    redacted = start + "[已脱敏]"
    assert web.read_quote(mid, "assistant", start + secret) == redacted
    assert web.read_quote(mid, "assistant", start + secret + "。以后还有正文") == (
        (redacted + "。以后还有正文")[:QUOTE_EXCERPT_MAX_CHARS - 1] + "…"
    )


@pytest.mark.parametrize("multipart", [False, True], ids=["json", "multipart"])
def test_chat_quote_excerpt_round_trip(quote_source, multipart):
    mid, original = quote_source

    async def verify():
        async with _client() as client:
            for extra, expected in [({}, original), ({"quoted_text": "适合引用的一句。"}, "适合引用的一句。")]:
                body = {"provider": "local", "text": "你好", "reply_to": mid, "quoted_role": "assistant", **extra}
                response = (await client.post("/api/chat/upload", data=body, files={"file": ("image.png", PNG)})
                            if multipart else await client.post("/api/chat/send", json=body))
                assert response.status_code == 200, response.text
                turn = response.json()["turn"]
                assert (turn["reply_to"], turn["quoted_role"], turn["quoted_text"]) == (mid, "assistant", expected)
                assert expected in web._base_model_text(turn)
                with storage.database() as db:
                    assert db.execute("SELECT quoted_text FROM messages WHERE id=?", (turn["id"],)).fetchone()[0] == expected

    asyncio.run(verify())


def test_chat_quote_excerpt_requires_an_eligible_source(quote_source):
    mid, _ = quote_source
    with storage.database() as db:
        empty = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('问题','',datetime('now'),0)",
        ).lastrowid
        briefing = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived,morning_briefing) VALUES('','摘要',datetime('now'),0,'{}')",
        ).lastrowid

    async def verify():
        async with _client() as client:
            body = {"provider": "local", "text": "你好", "quoted_role": "assistant", "quoted_text": "摘要"}
            for source, status in [(None, 422), (0, 422), (9999, 404), (empty, 400), (briefing, 404)]:
                response = await client.post("/api/chat/send", json={**body, "reply_to": source})
                assert response.status_code == status, response.text
            bad_value = {"password": "Abc!9xK2mP7q"}
            response = await client.post("/api/chat/send", json={**body, "reply_to": mid, "quoted_text": bad_value})
            assert response.status_code == 422
            assert bad_value["password"] not in response.text

    asyncio.run(verify())
