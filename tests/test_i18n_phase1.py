import asyncio
import re
from string import Formatter

import pytest

from backend.agent import agent, cli_chat, compaction, harness, runtime_chat
from backend.core import i18n, storage
from backend.runtime import subtasks


def test_locale_settings_persist_independently(batch_a_client):
    async def check():
        async with batch_a_client() as client:
            path = "/api/settings"
            initial = (await client.get(path)).json()
            assert (initial["ui_locale"], initial["reply_language"]) == (
                "zh-CN",
                "zh-CN",
            )

            patched = await client.patch(path, json={"ui_locale": "en"})
            assert patched.status_code == 200
            assert patched.json()["reply_language"] == "zh-CN"
            assert patched.json()["handoff"] is None

            legacy = await client.put(path, json={"reply_language": "auto"})
            assert legacy.status_code == 200
            assert legacy.json()["ui_locale"] == "en"
            for field in ("ui_locale", "reply_language"):
                assert (
                    await client.patch(path, json={field: "en-US"})
                ).status_code == 422

        storage.init()
        async with batch_a_client() as client:
            saved = (await client.get(path)).json()
            assert (saved["ui_locale"], saved["reply_language"]) == ("en", "auto")

    asyncio.run(check())


@pytest.mark.real_storage_init
def test_fresh_database_uses_chinese_defaults(batch_a_home):
    storage.init()
    with storage.database() as db:
        assert dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key IN ('ui_locale','reply_language')"
            )
        ) == {"ui_locale": "zh-CN", "reply_language": "zh-CN"}
        with pytest.raises(ValueError):
            storage.write_settings(db, {"ui_locale": "en", "reply_language": "invalid"})
        db.execute("UPDATE settings SET value='bad' WHERE key='reply_language'")
        assert storage.get_settings(db)["reply_language"] == "zh-CN"
        assert storage.get_settings(db)["ui_locale"] == "zh-CN"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("zh-Hans;q=0.3,en-US;q=0.8", "en"),
        ("fr, zh_TW;q=0.7, en;q=0.5", "zh-CN"),
        ("en;q=0", "zh-CN"),
        ("en;q=oops, *", "zh-CN"),
        ("en-GB,zh", "en"),
    ],
)
def test_auto_language_negotiation(header, expected):
    assert i18n.resolve_ui_locale("auto", header) == expected
    assert i18n.resolve_ui_locale("zh-CN", header) == "zh-CN"
    assert i18n.resolve_ui_locale("en", header) == "en"


def test_host_message_placeholders_match():
    def params(template):
        return {name for _, name, _, _ in Formatter().parse(template) if name}

    for key, (zh, en) in i18n.MESSAGES.items():
        assert zh and en and params(zh) == params(en), key


def test_auto_ui_locale_is_per_request_and_receipts_are_structural(batch_a_client):
    storage.set_settings({"ui_locale": "auto"})

    async def check():
        async with batch_a_client() as client:
            for lang, expected in (
                ("en-US", "Added to your to-do list."),
                ("zh-CN", "已加入待办。"),
            ):
                result = await client.post(
                    "/api/tasks",
                    json={"title": f"Buy tea {lang}"},
                    headers={"Accept-Language": lang},
                )
                assert result.status_code == 200
                assert result.json()["reply"] == expected
            headers = {"Accept-Language": "en-US"}
            schedule = await client.delete("/api/schedules/777", headers=headers)
            assert (
                schedule.status_code == 404
                and schedule.json()["detail"] == "Schedule not found"
            )
            skill = await client.get("/api/skills/nonexistent", headers=headers)
            assert (
                skill.status_code == 404 and skill.json()["detail"] == "Skill not found"
            )
            assert (await client.get("/api/skills/nonexistent")).json()[
                "detail"
            ] == "Skill 不存在"

    asyncio.run(check())
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM messages WHERE context_kind='filing_receipt'"
            ).fetchone()[0]
            == 2
        )
        assert compaction._turn_counts(db)["total"] == 0
        assert storage.get_settings(db)["ui_locale"] == "auto"


def test_reclassification_updates_only_offline_receipts(batch_a_home):
    from backend import app as web
    from backend.api import messages

    storage.set_settings({"ui_locale": "en"})
    turn, _ = web.save("Project meeting", "local", [], None, None)
    assert turn["domain"] == "work"
    assert turn["reply"] == "Saved to Work."
    storage.set_settings({"ui_locale": "zh-CN"})
    moved = messages.change(turn["id"], messages.Change(domain="life"))
    assert moved["reply"] == "已收进生活记录。"
    with storage.database() as db:
        mid = db.execute("""INSERT INTO messages(domain, content, reply, archived, created_at)
                            VALUES('work','project','已收进工作笔记。',1,'2026-01-02')""").lastrowid
    assert (
        messages.change(mid, messages.Change(domain="life"))["reply"]
        == "已收进工作笔记。"
    )


def test_inline_subtask_receipt_becomes_real_context_on_delivery(
    batch_a_home, monkeypatch
):
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None)
    )
    storage.set_settings({"ui_locale": "en"})
    task = subtasks.enqueue(subtasks.Dispatch(prompt="Review this project"))
    with storage.database() as db:
        turn = storage.fetch_turn(db, task["message_id"])
        assert turn["reply"].startswith("Queued")
        assert compaction._turn_counts(db)["total"] == 0
        subtasks.publish(db, task, "Completed.")
        assert compaction._turn_counts(db)["total"] == 1
        assert (
            storage.context_messages(db, "system", "next", None)[-2]["content"]
            == "Completed."
        )


@pytest.mark.real_storage_init
def test_legacy_context_backfill_and_locale_defaults(batch_a_home):
    old_turns = [
        ("取消的旧请求", "已取消发送。", 0, "done"),
        ("旧待办", "已加入待办。", 1, None),
        ("旧记录", "已写入记录。", 1, None),
        ("旧派发", "已派发子任务 #42", 0, None),
        ("旧重试", "已重新派发子任务 #42", 0, None),
        ("旧重启", "服务重启，子任务已重新排队 #42", 0, None),
        ("/压缩", "压缩完成", 0, None),
        ("  /COMPACT", "Done.", 0, None),
        ("正常中文消息", "正常中文回复", 0, None),
        ("Normal English request", "Normal English reply", 1, None),
    ]
    with storage.database() as db:
        db.execute("ALTER TABLE messages DROP COLUMN context_kind")
        db.execute("PRAGMA user_version=2")
        db.execute("DELETE FROM settings WHERE key IN ('ui_locale','reply_language')")
        db.executemany(
            """INSERT INTO messages(content,reply,created_at,archived,filed,steer_status)
               VALUES(?,?,'2026-01-01',0,?,?)""",
            old_turns,
        )
    storage.init()

    with storage.database() as db:
        assert dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key IN ('ui_locale','reply_language')"
            )
        ) == {"ui_locale": "zh-CN", "reply_language": "zh-CN"}
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT content,reply,filed,steer_status FROM messages ORDER BY id"
            )
        ] == old_turns
        db.execute("""INSERT INTO messages(content,reply,created_at,archived,context_kind)
                      VALUES ('English job', 'Queued.', '2026-01-02', 0, 'subtask_receipt')""")
        db.execute("""INSERT INTO messages(content,reply,created_at,archived)
                      VALUES ('What does this phrase mean?', '已派发子任务是状态文案。', '2026-01-02', 0)""")
    storage.init()

    with storage.database() as db:
        kept = [
            row["content"]
            for row in db.execute(
                f"SELECT content FROM messages WHERE {storage.CONTEXT_TURN_FILTER} ORDER BY id"
            )
        ]
        assert kept == [
            "正常中文消息",
            "Normal English request",
            "What does this phrase mean?",
        ]
        assert compaction._turn_counts(db)["total"] == len(kept)
        history = storage.context_messages(db, "system", "new request", None)
        assert [msg["content"] for msg in history if msg["role"] == "user"][:-1] == kept


@pytest.mark.parametrize(
    ("ui", "reply", "header", "expected"),
    [
        ("en", "zh-CN", "en-US", "Reply in natural Simplified Chinese."),
        ("zh-CN", "en", "zh-CN", "Reply in natural English"),
        ("en", "auto", "zh-CN", "If unclear, use English."),
        ("zh-CN", "auto", "en-US", "If unclear, use Simplified Chinese."),
        ("auto", "auto", "zh-CN;q=0.4,en-US;q=0.9", "If unclear, use English."),
        ("auto", "auto", "", "If unclear, use Simplified Chinese."),
    ],
)
def test_prompt_locale_is_dynamic_and_reaches_native_resume(
    batch_a_home, ui, reply, header, expected
):
    with storage.database() as db:
        args = {"domain": None, "turn": {"id": 1}, "text_for_model": "Hello"}
        initial = harness.assemble_prompt(db, **args)
        storage.write_settings(db, {"ui_locale": ui, "reply_language": reply})
        envelope = harness.assemble_prompt(db, **args, accept_language=header)

    assert initial.static_prefix == envelope.static_prefix
    assert initial.prefix_hash == envelope.prefix_hash
    assert not re.search(
        r"[\u4e00-\u9fff]",
        harness.CORE_RULES + harness.MEMORY_RULES + harness.PERSONA_BLOCK,
    )
    assert "Honor explicit requests for another language" in envelope.directives
    assert envelope.dynamic_suffix.count("Reply language:") == 1
    assert expected in envelope.directives
    if reply == "auto":
        assert (
            "Reply in the language of the latest user-authored message"
            in envelope.directives
        )

    user = {"role": "user", "content": "Hello"}
    prompt = cli_chat.NativePrompt(envelope)
    messages = [{"role": "system", "content": envelope.static_prefix}, user]
    for resumed in (False, True):
        payload, *_ = cli_chat._native_payloads(
            messages, prompt, {}, "codex", [], "", resumed=resumed
        )
        assert payload.count("Reply language:") == 1
        assert expected in payload


def test_ollama_system_prompt_uses_saved_reply_language(batch_a_home, monkeypatch):
    def stream(provider, model, messages, tools, effort, **kwargs):
        system = messages[0]["content"]
        assert system.count("Reply language:") == 1
        assert "Reply in natural English" in system
        assert "Do not delegate" in system
        yield {"round_end": {"content": "Hello!", "tool_calls": []}}

    monkeypatch.setattr(runtime_chat, "stream_round", stream)
    with storage.database() as db:
        storage.write_settings(db, {"reply_language": "en"})
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('你好','','2026-01-01',0)"
        ).lastrowid
        turn = storage.fetch_turn(db, mid)
    reply = list(agent.run_turn(turn, turn["content"], "ollama", "test"))
    assert reply[-1]["finish"]["reply"] == "Hello!"


def test_chat_request_resolves_auto_reply_from_accept_language(
    batch_a_client, monkeypatch
):
    from backend import app as web

    def stream(provider, model, messages, tools, effort, **kwargs):
        system = messages[0]["content"]
        assert system.count("Reply language:") == 1
        assert "If unclear, use English." in system
        yield {"round_end": {"content": "How can I help?", "tool_calls": []}}

    monkeypatch.setattr(web, "offline", lambda provider: False)
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "ollama")
    monkeypatch.setattr(runtime_chat, "stream_round", stream)
    storage.set_settings({"ui_locale": "auto", "reply_language": "auto"})

    async def check():
        async with batch_a_client() as client:
            response = await client.post(
                "/api/chat/send",
                json={"text": "?"},
                headers={
                    "Accept": "text/event-stream",
                    "Accept-Language": "en-US,zh-CN;q=0.5",
                },
            )
            assert response.status_code == 200
            assert "How can I help?" in response.text

    asyncio.run(check())


def test_prompt_and_first_tool_batch_stay_small(batch_a_home, monkeypatch):
    import json

    from backend.agent import tool_schemas

    monkeypatch.setattr(subtasks, "routes", lambda: {})
    prefix = harness.build_static_prefix()
    assert not re.search(r"[\u4e00-\u9fff]", prefix)
    assert len(prefix.encode()) < 4300
    for setting in i18n.LANGUAGES:
        rule = i18n.reply_instruction({"reply_language": setting})
        assert len(rule.split()) <= 35
    core = [
        tool
        for tool in tool_schemas.TOOLS
        if tool["function"]["name"] in tool_schemas.CORE_TOOLS
    ]
    assert len(core) == len(tool_schemas.CORE_TOOLS) == 10
    moved_to_discovery = {"attach_reply_image", "manage_behavior", "manage_todo"}
    assert tool_schemas.CORE_TOOLS.isdisjoint(tool_schemas.MCP_DISCOVERY_TOOLS)
    assert moved_to_discovery <= tool_schemas.MCP_DISCOVERY_TOOLS
    assert tool_schemas.API_CORE_TOOLS == tool_schemas.CORE_TOOLS | moved_to_discovery
    schemas = json.dumps(core, ensure_ascii=False)
    assert len(schemas.encode()) < 11500
    assert not re.search(
        r"[\u4e00-\u9fff]", json.dumps(tool_schemas.TOOLS, ensure_ascii=False)
    )


@pytest.mark.parametrize(
    ("ui", "reply", "expected"),
    [
        ("zh-CN", "en", "en"),
        ("en", "zh-CN", "zh-CN"),
        ("en", "auto", "en"),
        ("auto", "auto", "zh-CN"),
    ],
)
def test_unattended_output_language_is_stable(batch_a_home, ui, reply, expected):
    from datetime import UTC, datetime

    from backend.knowledge import dreaming, routines, watches

    storage.set_settings({"ui_locale": ui, "reply_language": reply})
    now = datetime(2026, 12, 21, 10, tzinfo=UTC)
    with i18n.request_language("en-US"), storage.database() as db:
        assert i18n.output_language(db) == expected
        morning = dreaming.morning_briefing(db, now, "09:00", True, [])
        weekly = dreaming.save_weekly_briefing_snapshot(db, now)
        report = dreaming.build_dream_report(
            db,
            now,
            review_data={"pending_proposals": []},
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
        assert morning["title"] == i18n.t("morning.title", expected)
        assert morning["headline"] == i18n.t("morning.empty", expected)
        assert weekly["title"].startswith(i18n.t("weekly.title", expected))
        assert weekly["headline"] == i18n.t("weekly.empty", expected)
        assert i18n.t("morning.digest", expected) in routines.digest(db, now)
        assert report["headline"] == i18n.t("dream.empty", expected)
        assert i18n.t("dream.overview", expected) in dreaming.render_dream_markdown(
            report
        )
        env = harness.assemble_prompt(
            db, domain=None, turn={"id": 1}, text_for_model="Continue", user_turn=False
        )
        assert f"Reply in natural {i18n.language_name(expected)}" in env.directives

    sid = routines.create(
        routines.Schedule(
            kind="custom_watch",
            at="09:00",
            watch={
                "name": "中文监控",
                "instruction": "检查重要变化",
                "gate_config": {"url": "https://example.org/"},
            },
        )
    )["id"]
    spec, rid, _ = watches._claim(sid, True)
    messages = watches._prompt(
        spec, watches.Snapshot("hash", "English evidence"), "diff"
    )
    assert i18n.output_instruction(expected) in messages[0]["content"]
    assert "检查重要变化" in messages[1]["content"]
    watches._cancel_claim(sid, rid)


def test_dream_generation_preserves_evidence_and_snapshot_language(
    batch_a_home, monkeypatch
):
    from datetime import UTC, datetime

    from backend.knowledge import dreaming

    prompts = []

    def complete(messages, **kwargs):
        prompts.append(messages)
        return {}

    monkeypatch.setattr(dreaming.aux_llm, "complete", complete)
    with storage.database() as db:
        storage.write_settings(db, {"reply_language": "en"})
        mid = db.execute("""INSERT INTO messages(content,reply,created_at,domain,archived)
                            VALUES('中文原始记录','已记录','2026-12-21','daily',1)""").lastrowid
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))
        report = dreaming.build_dream_report(
            db,
            datetime(2026, 12, 21, tzinfo=UTC),
            review_data={"pending_proposals": []},
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
        storage.write_settings(db, {"reply_language": "zh-CN"})
    assert i18n.output_instruction("en") in prompts[-1][0]["content"]
    assert "中文原始记录" in prompts[-1][1]["content"]
    markdown = dreaming.render_dream_markdown(report)
    assert "## To-dos and reminders" in markdown and "中文原始记录" in markdown


def test_worker_language_on_api_cli_and_followup(batch_a_home, monkeypatch):
    from backend.runtime import runners

    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None)
    )
    task = dict(subtasks.enqueue(subtasks.Dispatch(prompt="整理昨天的笔记")))
    storage.set_settings({"reply_language": "en"})
    with storage.database() as db:
        messages = subtasks.task_messages(db, task)
    for text in (
        messages[0]["content"],
        runners.build_cli_prompt(task, messages),
        runners.build_followup_prompt(task, messages, "继续"),
    ):
        assert text.count("Reply in natural English.") == 1
        assert "用中文输出" not in text and "最终中文结果" not in text
    task.update(_followup_prompt="Continue", native_session_id="existing")
    user, fallback, system = runners._native_worker_prompt(task, messages)
    assert user == "Continue" and "Reply in natural English." in system
    assert "Reply language:" not in fallback


@pytest.mark.parametrize(
    ("claim", "scope"),
    [
        ("I've updated your profile.", "profile"),
        ("Saved your preference.", "preference"),
        ("Added to your to-do list.", "todo"),
        ("I saved this rule.", "behavior"),
        ("I haven't saved your preference.", None),
        ("Updated rules are listed below.", None),
        ('The example says: "I saved this rule."', None),
    ],
)
def test_english_write_claim_requires_corresponding_tool(claim, scope):
    from backend import app as web

    def run(prompt):
        yield {"finish": {"reply": claim, "tool_calls": []}}

    assert list(web._write_claims(claim)) == ([scope] if scope else [])
    result = list(web.guarded_stream(run, "Please help", language="en"))[-1]["finish"][
        "reply"
    ]
    assert result == (i18n.t("write.unconfirmed", "en") if scope else claim)


def test_probe_status_uses_exit_code_not_display_text():
    from backend.agent import checks

    receipt = checks._receipt("auth_status", 0, "Authenticated")
    receipt["exit"] = "localized text"
    answer = checks.final_answer(
        "", {("example", "auth_status"): receipt}, True, language="en"
    )
    assert "Login confirmed" in answer and "exit 0" in answer
    assert not checks._receipt("auth_status", 1, "Authenticated")["ok"]
    assert not checks._receipt("auth_status", None, "Authenticated")["ok"]


def test_english_chat_host_receipts_and_approval_status(batch_a_client, monkeypatch):
    from backend import app as web
    from backend.core import events

    monkeypatch.setattr(web, "offline", lambda provider: False)
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "ollama")
    storage.set_settings({"ui_locale": "auto", "reply_language": "en"})

    def run(turn, *args, **kwargs):
        yield {"approval_required": {"action_summary": "确认 {0}"}}
        yield {"approval_resolved": {"status": "approved"}}
        if turn["content"] == "fail":
            raise RuntimeError("private error")
        calls = [
            {"name": "search_memory", "ok": True, "summary": s} for s in ("One", "二")
        ]
        yield {"finish": {"reply": "", "tool_calls": calls}}

    monkeypatch.setattr(web.agent, "run_turn", run)

    async def check():
        async with batch_a_client() as client:
            subscriber = events.subscribe()
            try:
                for text, expected in (
                    ("go", "Results: One; 二"),
                    ("fail", i18n.t("chat.error", "en")),
                ):
                    response = await client.post(
                        "/api/chat/send",
                        json={"text": text},
                        headers={"Accept": "text/event-stream", "Accept-Language": "en"},
                    )
                    assert expected in response.text
                    assert "private error" not in response.text
                queue = subscriber[1]
                frames = [queue.get_nowait() for _ in range(queue.qsize())]
                statuses = [f["status"] for f in frames if f["type"] == "chat_status"]
                assert statuses == [
                    "Waiting for approval: 确认 {0}", "Approved. Continuing…"
                ] * 2
            finally:
                events.unsubscribe(subscriber)

    asyncio.run(check())


def test_english_preference_failure_and_readback(batch_a_home):
    from backend import app as web

    def run(prompt):
        yield {
            "finish": {
                "reply": "",
                "tool_calls": [{"name": "manage_profile", "ok": False}],
            }
        }

    result = list(
        web.guarded_stream(
            run,
            "Remember this",
            language="en",
            memory_requests=lambda: (("profile", "unsaved fact"),),
        )
    )[-1]["finish"]["reply"]
    assert "Preference errors: Could not save the preference" in result
    assert "saved to long-term memory" in result
    assert not re.search(r"[\u4e00-\u9fff；：]", result)


def test_automatic_wiki_distillation_and_merge_language(batch_a_home, monkeypatch):
    from backend.knowledge import wiki_pipeline
    from backend.runtime import aux_llm

    prompts = []

    def complete(messages, **kwargs):
        if kwargs["structured"]:
            return {"should_save": True}
        prompts.append(messages)
        return {
            "title": "Design",
            "summary": "Overview",
            "conclusions": "### Details\n\nDesign notes",
        }

    monkeypatch.setattr(aux_llm, "complete", complete)
    storage.set_settings({"reply_language": "en"})
    with i18n.request_language("zh-CN"), storage.database() as db:
        page = wiki_pipeline.ingest_to_wiki(
            db,
            wiki_pipeline.WikiIngestRequest(
                kind="turn", space_slug="work", content="架构设计原文"
            ),
        )
        assert page["timeline"][0]["delta"].startswith("Created from")
        assert wiki_pipeline.structured_merge(
            page, page, language=i18n.output_language(db)
        )
    assert len(prompts) == 2
    assert all(i18n.output_instruction("en") in m[0]["content"] for m in prompts)
    assert "架构设计原文" in prompts[0][1]["content"]


def test_compaction_language_and_reuse_across_switches(batch_a_home, monkeypatch):
    from backend.agent import deepseek

    prompts = []

    def complete(messages, **kwargs):
        prompts.append(messages[0]["content"])
        return "### Confirmed facts\n- Keep this fact"

    monkeypatch.setattr(deepseek.aux_llm, "complete", complete)
    storage.set_settings({"reply_language": "en"})
    summary = deepseek.summarize_context("", "中文原文")
    assert (
        i18n.output_instruction("en") in prompts[0]
        and "### Confirmed facts" in prompts[0]
    )
    with storage.database() as db:
        local = compaction._deterministic_summary(db, summary, [])
        assert "### Confirmed facts\n- Keep this fact" in local
        storage.write_settings(db, {"reply_language": "zh-CN"})
        assert (
            "### 关键事实与已确认信息\n- Keep this fact"
            in compaction._deterministic_summary(db, local, [])
        )
    deepseek.summarize_context(summary, "English evidence")
    assert i18n.output_instruction("zh-CN") in prompts[-1]


def test_english_dream_punctuation_and_verbatim_evidence():
    from backend.knowledge import dreaming

    report = dict(
        language="en",
        day="2026-12-27",
        headline="Review",
        conflicts_text="",
        brief_note="",
        todos=[
            dict(space_name="Work", topic_title="Plan", status="todo", content="Check")
        ],
        topics=[
            dict(
                space_name="Work",
                title="Plan",
                status="active",
                turn_count=1,
                subtask_count=0,
                summary="",
                key_conclusions=[],
            )
        ],
        insights=[],
        proposals=[dict(kind="rule", text="Rule", status="accepted")],
        plugin_signals=[
            dict(plugin_id="a", plugin_name="A", facts=[dict(fact_id="f", text="Fact")])
        ],
        cross_domain_notes=[
            dict(
                text="Note",
                evidence=[
                    dict(
                        source="plugin_fact",
                        plugin_id="a",
                        fact_id="f",
                        quote="原话：甲、乙",
                    )
                ],
            )
        ],
        plugin_signal_meta=dict(
            cloud_skipped=[dict(plugin_name="B"), dict(plugin_name="C")]
        ),
        stats=dict(active_topics=1, open_todos=1, reclassified_turns=0),
    )
    md = dreaming.render_dream_markdown(report)
    assert "Check (Work · Plan)" in md and "Rule (Accepted)" in md
    assert "`f`: “原话：甲、乙”" in md and "`f`: Fact" in md and "B, C." in md
    assert not re.search("[（）：、。]", md.replace("原话：甲、乙", ""))
    report.pop("language")
    report["topics"] = []
    md = dreaming.render_dream_markdown(report)
    assert "Check（Work · Plan）" in md and "B、C。" in md
