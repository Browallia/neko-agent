import json

from backend.agent import cli_chat, harness
from backend.core import storage
from backend.knowledge import memory_refs, wiki


def test_matches_only_injected_captures_prioritizes_tool_and_excludes_greetings(
    memory_trust_home,
):
    note = wiki.compile_page(
        wiki.Compile(
            space_slug="work", title="Python 部署规范", conclusions="部署必须核对迁移"
        )
    )
    pid = note["id"]
    context = memory_refs.Context()
    with storage.database() as db:
        context.capture(
            db,
            behavior="- Python 部署先核对迁移\n- 另外说一声早安",
            profile="- 常用 Python 部署工具",
            wiki_hits=[(str(pid), f"- page_id={pid} · Python 部署教程")],
        )
        assert (
            memory_refs.serialize(
                db, context, "早安", "早安，Python 部署先核对迁移", []
            )
            is None
        )
        found = json.loads(
            memory_refs.serialize(db, context, "Python 部署", "先核对迁移", [])
        )
        assert [i["kind"] for i in found] == ["behavior"]
        context.injected_profile.add("常用 Python 部署工具")
        context.injected_wiki.add(str(pid))
        found = json.loads(
            memory_refs.serialize(db, context, "Python 部署", "先核对迁移", [])
        )
        assert [(r["kind"], r["via"]) for r in found] == [
            ("behavior", "matched"),
            ("profile", "matched"),
        ]
        calls = [
            {
                "name": "read_wiki",
                "ok": True,
                "wiki_page": {"id": pid, "title": note["title"]},
            }
        ] * 2
        found = json.loads(
            memory_refs.serialize(
                db,
                context,
                "Python 部署",
                "先核对迁移",
                calls,
                choice={"conflict": "原规则：Python 部署先核对迁移"},
            )
        )
        assert [(r["kind"], r["via"]) for r in found] == [
            ("wiki", "tool"),
            ("behavior", "conflict"),
            ("profile", "matched"),
        ]


def test_wiki_refs_require_successful_reads_and_keep_as_of(memory_trust_home):
    note = wiki.compile_page(
        wiki.Compile(
            space_slug="work", title="Python 部署规范", conclusions="部署必须核对迁移"
        )
    )
    pid = note["id"]
    summary = f"- page_id={pid} · Python 部署先核对迁移"
    as_of = "2026-10-01T00:00:00+00:00"
    page = {"id": pid, "as_of": as_of}
    context = memory_refs.Context()
    with storage.database() as db:
        context.capture(db, behavior="", profile="", wiki_hits=[(str(pid), summary)])
        context.injected_wiki.add(str(pid))
        query, reply = "Python 部署有哪些步骤？", "部署先核对迁移。"
        assert memory_refs.serialize(db, context, query, reply, []) is None

        calls = [
            {"name": "read_wiki", "ok": False, "wiki_page": page},
            {"name": "search_wiki", "ok": True, "wiki_page": page},
        ]
        assert memory_refs.serialize(db, context, query, reply, calls) is None

        calls.append({"name": "read_wiki", "ok": True, "wiki_page": page})
        refs = memory_refs.serialize(db, context, query, reply, calls)

    assert json.loads(refs) == [
        {
            "kind": "wiki",
            "page_id": pid,
            "title": note["title"],
            "space_slug": "work",
            "via": "tool",
            "as_of": as_of,
        }
    ]


def test_punctuation_only_entries_do_not_match_a_conflict(memory_trust_home):
    context = memory_refs.Context()
    with storage.database() as db:
        context.capture(
            db, behavior="- 。！.\n- 使用中文。\n", profile="- 。", wiki_hits=[]
        )
        context.injected_profile.add("。")
        refs = memory_refs.serialize(
            db, context, "", "", [], choice={"conflict": "原规则：使用中文"}
        )
    assert [(r["text"], r["via"]) for r in json.loads(refs)] == [
        ("使用中文。", "conflict")
    ]


def test_total_byte_bound_and_native_delta_contains_only_new_expanded_hits(
    memory_trust_home,
):
    refs = memory_refs._pack(
        [{"kind": "profile", "text": "甲" * 900}]
        + [
            {"kind": "wiki", "page_id": i, "title": "部署", "via": "tool"}
            for i in range(20)
        ]
    )
    assert len(refs.encode()) <= 2048 and len(json.loads(refs)) == 8
    big = memory_refs._pack(
        [
            {"kind": "wiki", "page_id": i, "title": "部署" * 100, "via": "tool"}
            for i in range(20)
        ]
    )
    assert len(big.encode()) <= 2048 and len(json.loads(big)) < 8
    envelope = harness.PromptEnvelope(
        "static",
        "dynamic",
        "prefix",
        wiki_hits=(
            ("7", "- page_id=7 · 旧部署记忆"),
            ("8", "- page_id=8 · 新部署说明"),
        ),
    )
    prompt = cli_chat.NativePrompt(
        envelope, profile="用户个人画像（仅作参考）：\n- 常用 Python 工具"
    )
    snapshots = []
    cli_chat._native_payloads(
        [{"role": "system", "content": ""}, {"role": "user", "content": "部署"}],
        prompt,
        {storage.native_thread_key("codex", "seen_wikis"): '["7"]'},
        "codex",
        [],
        "",
        resumed=True,
        ref_payloads=snapshots,
    )
    assert snapshots == [(set(), {"8"}), ({"常用 Python 工具"}, {"7", "8"})]


def test_final_message_persists_refs_and_hydrates_without_model_changes(
    memory_trust_home, monkeypatch
):
    from backend import app as app_module
    from backend.agent import agent

    storage.write_behavior("# 回复偏好\n- Python 部署先核对迁移\n")
    storage.write_profile("# 关于我\n- 我用 Python 部署脚本\n")
    query, seen = "Python 部署有哪些步骤", []
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES(?,'',CURRENT_TIMESTAMP,0)",
            (query,),
        ).lastrowid
        turn = storage.fetch_turn(db, mid)

    def stream(provider, model, messages, tools, *args, **kwargs):
        seen.append(messages[0]["content"])
        yield {
            "round_end": {
                "content": "先核对迁移，然后运行 Python 部署脚本。",
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    list(app_module.generate_events(turn, True, "deepseek"))
    with storage.database() as db:
        saved = storage.fetch_turn(db, mid)
        assert db.execute(
            "SELECT memory_refs FROM messages WHERE id=?", (mid,)
        ).fetchone()[0]
    assert [(r["kind"], r["text"]) for r in saved["memory_refs"]] == [
        ("behavior", "Python 部署先核对迁移")
    ]
    assert (
        len(seen) == 1
        and "我用 Python 部署脚本" not in seen[0]
        and "memory_refs" not in seen[0]
    )


def test_deferred_native_fallback_matches_eager_prompt_checkpoint_and_refs(monkeypatch):
    envelope = harness.PromptEnvelope("static", "", "prefix", wiki_hits=(("7", "- page_id=7 · 部署"),))
    prompt = cli_chat.NativePrompt(envelope, "旧摘要", profile="用户个人画像（仅作参考）：\n- Python")
    messages = [{"role": "system", "content": "static"}, {"role": "user", "content": "继续"}]
    args = (messages, prompt, {}, "codex", [], "[ctx: 1k/160k]")
    eager_refs, lazy_refs = [], []
    eager = cli_chat._native_payloads(*args, resumed=True, ref_payloads=eager_refs)
    build = cli_chat._native_bootstrap
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return build(*args, **kwargs)

    monkeypatch.setattr(cli_chat, "_native_bootstrap", counted)
    payload, fallback, incremental, full = cli_chat._native_payloads(
        *args, resumed=True, ref_payloads=lazy_refs, defer_full=True,
    )
    assert (payload, incremental, lazy_refs[0]) == (eager[0], eager[2], eager_refs[0])
    assert not calls
    assert (fallback(), full(), lazy_refs[1]()) == (eager[1], eager[3], eager_refs[1])
    assert len(calls) == 1
