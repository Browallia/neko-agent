import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from test_semantic_routing import env_home  # noqa: F401
from test_topics_and_dreaming import add_turn

from backend.core import storage
from backend.knowledge import dreaming, routines, skills
from backend.knowledge import skill_discovery as discovery
from backend.plugins.manager import PluginSkillRecord
from backend.runtime import aux_llm

NOW = datetime(2026, 12, 22, 17, tzinfo=timezone(timedelta(hours=8)))
REQUEST = "请按变更自检清单逐项核对接口兼容性、数据迁移与回滚演练，并附上验证结果。"
DRAFT = {
    "slug": "release-preflight",
    "title": "发布前变更自检清单",
    "trigger": "准备合并分支或发布前需要核对变更风险时触发",
    "when_not_to_use": "只修改文档错字或整理个人草稿时无需使用",
    "goal": "在发布前确认接口兼容性、验证记录和回滚路径",
    "executor": "auto",
    "steps": [
        "逐项对比前后接口字段与状态码，记录每项兼容性偏差及影响对象。",
        "在包含旧版本数据的环境运行迁移和降级，记录耗时及回滚前置条件。",
        "按接口、迁移、回滚三栏输出验收表，逐项标明复现命令和结果。",
        "列出仍需人工核对的上线条件，指定复核所需的日志字段与阈值。",
    ],
    "pitfalls": ["迁移验证必须覆盖仍可读取的旧版本数据。"],
    "evidence_summary": "两次独立发布任务均以接口、迁移及回滚验收表完成核对。",
    "incremental_value": "提供包含旧数据降级测试和复核阈值的验收表模板。",
}


def add_topic(db, title):
    return db.execute(
        """INSERT INTO space_topics(space_slug,slug,title,created_at,updated_at,last_activity_at)
           VALUES ('daily',?,?,?,?,?)""",
        (title, title, NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
    ).lastrowid


def add_task(
    db,
    stamp,
    mid,
    *,
    anchor=None,
    provider="codex",
    prompt="核对旧数据的迁移和回滚结果。",
    status="done",
):
    return db.execute(
        """INSERT INTO subtasks(message_id,anchor_message_id,title,prompt,task_mode,target_provider,
                                 target_model,status,created_at,result)
           VALUES (?,?,'发布验证',?,'review',?,'default',?,?,'完成迁移演练并记录耗时。')""",
        (mid, anchor, prompt, provider, status, stamp.isoformat()),
    ).lastrowid


def workflow_pair(
    db, *, first=NOW - timedelta(days=5), second=NOW, different_topics=False
):
    one = add_topic(db, "发布准备")
    two = add_topic(db, "另一发布准备") if different_topics else one
    ids = []
    for stamp, topic, provider in ((first, one, "codex"), (second, two, "claude")):
        mid = add_turn(db, stamp, REQUEST, topic_id=topic)
        add_task(db, stamp, mid, provider=provider)
        ids.append(mid)
    return ids


def test_collect_fourteen_days_with_context_and_privacy_filters(env_home):  # noqa: F811
    boundary = NOW - timedelta(days=14)
    with storage.database() as db:
        topic = add_topic(db, "发布检查")
        source = add_turn(db, boundary - timedelta(days=1), REQUEST)
        add_task(db, boundary, source, status="failed")
        edge = add_turn(
            db,
            boundary.astimezone(UTC),
            REQUEST,
            topic_id=topic,
            tool_calls=json.dumps(
                [
                    {"name": "get_status"},
                    {"name": "dispatch_subtask"},
                    {"name": "dispatch_subtask"},
                    {"name": "save_to_wiki"},
                ]
            ),
        )
        tid = add_task(
            db,
            boundary,
            source,
            anchor=edge,
            prompt=(
                "<environment_context>设备信息</environment_context>核对旧数据迁移，读取 /Users/example/work，"
                + "核对数据。" * 120
            ),
        )
        recent = add_turn(db, NOW, REQUEST + "写明验收条件。", topic_id=topic)
        add_task(
            db,
            NOW,
            recent,
            prompt="Authorization: Bearer sk-synthetic-abcdef0123456789ABC",
        )
        reuse = add_turn(
            db,
            NOW,
            REQUEST,
            tool_calls=json.dumps(
                [
                    {"name": "read_skill", "arguments": {"slug": "review-existing"}},
                ]
            ),
        )
        add_task(db, NOW, reuse)
        for stamp, fields in (
            (boundary - timedelta(seconds=1), {}),
            (NOW + timedelta(seconds=1), {}),
            (NOW, {"system_record": 1}),
            (NOW, {"morning_briefing": "{}"}),
            (NOW, {"callback_subtask_id": tid}),
            (
                NOW,
                {
                    "tool_calls": '[{"name":"manage_profile","arguments":{"scope":"profile"}}]'
                },
            ),
        ):
            mid = add_turn(db, stamp, REQUEST, **fields)
            add_task(db, stamp, mid)
        add_turn(db, NOW, "你好")
        episodes = {ep["id"]: ep for ep in discovery.collect_episodes(db, NOW)}

    assert set(episodes) == {edge, recent, reuse}
    assert episodes[reuse]["used_skills"] == ["review-existing"]
    assert reuse not in {
        ep["id"] for ep in discovery._prompt_episodes(list(episodes.values()), 0)
    }
    episode = episodes[edge]
    assert (
        episode["created_at"],
        episode["day"],
        episode["topic_id"],
        episode["domain"],
    ) == (
        boundary.isoformat(),
        boundary.date().isoformat(),
        topic,
        "daily",
    )
    assert episode["tools"] == ["dispatch_subtask", "save_to_wiki"]
    assert episodes[recent]["subtasks"] == []
    assert len(episode["subtasks"]) == 1
    detail = episode["subtasks"][0]
    assert (detail["id"], detail["mode"], detail["provider"]) == (
        tid,
        "review",
        "codex",
    )
    assert detail["prompt_excerpt"].startswith("核对旧数据迁移，读取 [本地路径]")
    assert len(detail["prompt_excerpt"]) == 450
    assert detail["result_excerpt"] == "完成迁移演练并记录耗时。"


def test_collect_skips_bad_rows_and_treats_missing_reply_as_empty(env_home):  # noqa: F811
    with storage.database() as db:
        # Model a legacy import with nullable text fields.
        db.execute("CREATE TEMP TABLE messages AS SELECT * FROM main.messages WHERE 0")
        bad_fields = [
            {"content": None},
            {"content": b"invalid"},
            {"created_at": None},
            {"created_at": NOW.date().isoformat() + " invalid"},
            {"tool_calls": "["},
            {"tool_calls": "null"},
            {"tool_calls": "{}"},
            {"tool_calls": '[42, {"name":"update_profile"}]'},
            {"tool_calls": "[" * 2000 + "]" * 2000},
        ]
        for mid, fields in enumerate(bad_fields, start=1):
            row = dict(
                id=mid,
                content=REQUEST + "请记录所有验收条件。",
                reply="正常回复",
                created_at=NOW.isoformat(),
                tool_calls=None,
            )
            row.update(fields)
            db.execute(
                "INSERT INTO messages(id,content,reply,created_at,tool_calls) VALUES (?,?,?,?,?)",
                tuple(row.values()),
            )
        db.execute(
            "INSERT INTO messages(id,content,reply,created_at) VALUES (?,?,?,?)",
            (99, REQUEST + "请记录所有验收条件。", None, NOW.isoformat()),
        )
        (ep,) = discovery.collect_episodes(db, NOW)
    assert ep["id"] == 99
    assert ep["assistant_summary"] == "" and ep["tools"] == []


@pytest.mark.parametrize("raw", [None, "[", "null", "{}", "42", b"\xff"])
def test_tool_context_degrades_for_malformed_or_unexpected_payload(raw):
    assert discovery._tool_context(raw) == ([], [])


def test_tool_context_skips_non_objects_and_marks_reads_without_arguments():
    assert discovery._tool_context(
        '[42, {"name": "read_skill", "arguments": []}, {"name": "verify"}]'
    ) == (["read_skill", "verify"], ["(未记录)"])


def test_low_signal_rows_do_not_use_candidate_quota_and_query_uses_time_index(env_home):  # noqa: F811
    with storage.database() as db:
        earlier = NOW - timedelta(days=13)
        anchor = add_turn(
            db, earlier, "复核", created_at=earlier.replace(tzinfo=None).isoformat(" ")
        )
        source = add_turn(db, NOW - timedelta(days=15), "发起发布验证")
        task = add_task(db, earlier, source, anchor=anchor)
        for _ in range(discovery.MAX_MESSAGES + 1):
            add_turn(db, NOW, "收到")
        recent = add_turn(db, NOW, REQUEST + "请记录所有验收条件。")
        sql = []
        db.set_trace_callback(sql.append)
        episodes = discovery.collect_episodes(db, NOW)
        db.set_trace_callback(None)
        plan = db.execute("EXPLAIN QUERY PLAN " + sql[0]).fetchall()

    assert [ep["id"] for ep in episodes] == [recent, anchor]
    assert episodes[1]["subtasks"][0]["id"] == task
    assert any(
        "SEARCH messages USING INDEX idx_messages_created_at" in row["detail"]
        for row in plan
    )


def test_same_day_pr_followups_and_choice_clicks_skip_inference(env_home, monkeypatch):  # noqa: F811
    with storage.database() as db:
        topic = add_topic(db, "同一次合并评审")
        for i in range(10):
            stamp = NOW - timedelta(minutes=i)
            mid = add_turn(
                db, stamp, f"继续复审同一个 PR 的第 {i} 项约束", topic_id=topic
            )
            if i < 6:
                add_task(db, stamp, mid)
        for text in ("选择：补一条澄清评论", "确认以下选择：\n- 继续复审"):
            mid = add_turn(db, NOW, text, topic_id=add_topic(db, text))
            add_task(db, NOW, mid)
        samples = {ep["id"]: ep for ep in discovery.collect_episodes(db, NOW)}
    assert len(samples) == 6
    assert not discovery.independent_evidence(list(samples), samples)
    assert (
        discovery.validate_draft(
            dict(DRAFT, evidence_ids=list(samples)[:2]),
            samples,
            [],
            [],
            set(),
        )
        is None
    )
    monkeypatch.setattr(
        aux_llm, "complete", lambda *a, **kw: pytest.fail("inference should be skipped")
    )
    assert dreaming.discover_skills(now=NOW) == ("", [], [])


@pytest.mark.parametrize(
    ("first", "second", "different_topics", "passes"),
    [
        (NOW.replace(hour=23) - timedelta(days=1), NOW.replace(hour=0), False, False),
        (NOW.replace(hour=19) - timedelta(days=1), NOW.replace(hour=7), False, True),
        (NOW - timedelta(hours=1), NOW, True, True),
        (NOW.replace(hour=0), NOW, False, False),
    ],
)
def test_independence_boundaries(env_home, first, second, different_topics, passes):  # noqa: F811
    with storage.database() as db:
        ids = workflow_pair(
            db, first=first, second=second, different_topics=different_topics
        )
        episodes = {ep["id"]: ep for ep in discovery.collect_episodes(db, NOW)}
    assert discovery.independent_evidence(ids, episodes) is passes
    assert bool(discovery._prompt_episodes(list(episodes.values()), ids[0])) is passes
    assert not discovery.independent_evidence([ids[0], 999], episodes)
    assert not discovery.independent_evidence([ids[0], ids[0]], episodes)
    episodes[ids[0]]["used_skills"] = ["existing"]
    assert not discovery.independent_evidence(ids, episodes)


def test_shared_subtask_and_unassigned_topic_do_not_establish_independence(env_home):  # noqa: F811
    with storage.database() as db:
        mids = [
            add_turn(db, NOW, REQUEST, topic_id=add_topic(db, title))
            for title in ("甲", "乙")
        ]
        add_task(db, NOW, mids[0], anchor=mids[1])
        episodes = {ep["id"]: ep for ep in discovery.collect_episodes(db, NOW)}
    assert not discovery.independent_evidence(mids, episodes)
    episodes[mids[0]]["subtasks"] = []
    episodes[mids[0]]["topic_id"] = None
    assert not discovery.independent_evidence(mids, episodes)


@pytest.fixture
def draft_context(env_home):  # noqa: F811
    with storage.database() as db:
        ids = workflow_pair(db)
        episodes = {ep["id"]: ep for ep in discovery.collect_episodes(db, NOW)}
    return dict(DRAFT, evidence_ids=ids), episodes


@pytest.mark.parametrize(
    "invalid",
    [
        {"steps": DRAFT["steps"][:2]},
        {"steps": ["结合上下文进一步核查影响范围后总结结果"] * 3},
        {
            "steps": [
                "根据实际情况派发一个只读模式的后台子任务",
                "等待后台子任务回传并结合上下文分析结果",
                "准备交互选项卡请用户确认后按需处理下一步",
            ]
        },
        {"unexpected_field": True},
        {"executor": "unknown"},
        {"evidence_ids": [1, 999]},
        {"goal": "保留对 PR #82 的发布后复核结果"},
        {"when_not_to_use": "需要使用 /home/example/work 时跳过"},
        {
            "incremental_value": "保留完整 Authorization: Bearer sk-synthetic-abcdef0123456789ABC"
        },
    ],
)
def test_schema_independence_privacy_and_boilerplate_gates(draft_context, invalid):
    draft, episodes = draft_context
    assert (
        discovery.validate_draft({**draft, **invalid}, episodes, [], [], set()) is None
    )


def test_quality_dedup_and_final_storage_gates(draft_context):
    draft, episodes = draft_context
    out = discovery.validate_draft(
        {**draft, "executor": "codex"}, episodes, [], [], set()
    )
    assert out["executor"] == "auto"
    assert (
        discovery.validate_draft(draft, episodes, [draft["steps"][0]], [], set())
        is None
    )
    near = {
        "slug": "preflight-checklist",
        "title": "发布变更前自检清单",
        "trigger": "准备合并分支或发布前要求核对变更风险时触发",
    }
    assert discovery.validate_draft(draft, episodes, [], [near], set()) is None
    assert (
        discovery.validate_draft(
            draft, episodes, [], [], set(discovery.skill_keys(draft))
        )
        is None
    )
    # Real storage validation rejects unsafe filesystem layouts.
    folder = storage.MEM / "skills"
    if folder.exists():
        folder.rmdir()
    folder.symlink_to(storage.MEM, target_is_directory=True)
    assert discovery.validate_draft(draft, episodes, [], [], set()) is None


def test_successful_discovery_report_round_trip_and_create_only(
    draft_context, monkeypatch
):
    draft, _ = draft_context
    calls = []

    def complete(prompt, **options):
        if options.get("effort") != "medium":
            return {}
        calls.append(prompt)
        assert options == {"structured": True, "timeout": 60, "effort": "medium"}
        assert "14 天" in prompt[0]["content"]
        payload = json.loads(prompt[1]["content"])
        assert payload["episodes"][0]["subtasks"][0]["prompt_excerpt"]
        # A writer can proceed during inference.
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
        return {"skills": [draft, {**draft, "slug": "other-workflow"}]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    day = NOW.date().isoformat()
    assert dreaming.review_shared_memory() == ("", [])
    assert len(dreaming.discover_skills(day, now=NOW)[2]) == 1
    assert dreaming.discover_skills(day, now=NOW + timedelta(hours=1))[2] == []
    assert dreaming.discover_skills(day, now=NOW + timedelta(days=1))[2] == []
    assert len(calls) == 1
    state = dreaming.meta()
    (p,) = state["pending_proposals"]
    assert p["schema_version"] == 2 and p["briefing_day"] == day
    assert p["text"].count("\n") == 0
    assert p["evidence_ids"] == draft["evidence_ids"]
    assert len(p["content_preview"]) > 140
    assert "4. " + draft["steps"][3] in p["content_preview"]
    with storage.database() as db:
        report = dreaming.build_dream_report(
            db,
            NOW,
            review_data=state,
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
    rendered = dreaming.render_dream_markdown(report)
    assert "  - 执行步骤：4 步" in rendered
    dreaming.write_report(report, rendered)
    path = storage.MEM / "dreams" / f"{day}.md"
    on_disk = json.loads(path.with_suffix(".json").read_text())["proposals"][0]
    assert on_disk["skill"] == discovery.skill_preview(p)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(dreaming, "datetime", FrozenDateTime)
    assert (
        dreaming.read_report(path, state, {}, NOW)["report"]["proposals"][0]["status"]
        == "pending"
    )
    skills.save_skill(
        p["slug"],
        "手工清单",
        "手工维护的触发条件",
        "main",
        "手工步骤",
        create_only=True,
    )
    with pytest.raises(dreaming.HTTPException) as conflict:
        dreaming.resolve(p["id"], dreaming.Resolve(action="accept"))
    assert conflict.value.status_code == 409
    assert skills.read_skill(p["slug"])["content"] == "手工步骤"
    skills.delete_skill(p["slug"])
    dreaming.resolve(p["id"], dreaming.Resolve(action="accept"))
    assert skills.read_skill(p["slug"])["content"] == p["content_preview"]
    assert f"- {p['slug']} / {p['title']}: {p['trigger']}" in skills.prompt_index()
    snapshot = dreaming.read_report(path, dreaming.meta(), {}, NOW)["report"][
        "proposals"
    ][0]
    assert snapshot["status"] == "accepted" and snapshot["skill"] == on_disk["skill"]


def test_legacy_proposal_and_report_backfill(draft_context):
    draft, _ = draft_context
    p = {k: draft[k] for k in ("title", "slug", "trigger", "executor")}
    p.update(
        kind="skill", id="legacy", text="原有提案\n1. 保留编号", steps=["保留编号"]
    )
    state = dreaming.meta()
    state["pending_proposals"].append(p)
    dreaming.save(state)
    with storage.database() as db:
        report = dreaming.build_dream_report(
            db,
            NOW,
            review_data=state,
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
    report["proposals"][0].pop("skill")
    report["proposals"][0]["text"] = "旧版已截断摘要"
    path = storage.MEM / "dreams" / f"{report['day']}.md"
    dreaming.write_report(report, "旧报告")
    (item,) = dreaming.read_report(path, state, {}, NOW)["report"]["proposals"]
    assert item["skill"]["content_preview"] == "1. 保留编号"
    assert item["text"] == p["text"]
    dreaming.resolve("legacy", dreaming.Resolve(action="accept"))
    assert skills.read_skill(p["slug"])["content"] == "1. 保留编号"
    (item,) = dreaming.read_report(path, dreaming.meta(), {}, NOW)["report"][
        "proposals"
    ]
    assert item["text"] == "旧版已截断摘要"
    assert item["status"] == "accepted"
    assert "skill" not in item


def test_memory_review_runs_without_candidates_and_caches_by_digest(
    env_home,  # noqa: F811
    monkeypatch,
):
    storage.write_behavior("- 发布时必须运行核对程序\n- 发布时禁止运行核对程序\n")
    calls = []

    def complete(prompt, **options):
        calls.append(json.loads(prompt[1]["content"]))
        assert options == {"structured": True, "timeout": 40}
        return {"conflicts": [{"lines": [1, 2]}]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert dreaming.discover_skills(now=NOW)[2] == []
    text, conflict_data = dreaming.review_shared_memory()
    assert "禁止运行" in text and conflict_data[1] == [[1, 2]]
    assert dreaming.review_shared_memory() == (text, conflict_data)
    assert list(calls[0]) == ["memory"]
    assert len(calls) == 1
    storage.write_behavior("- 发布时必须运行核对程序\n- 发布时先备份旧数据\n")
    dreaming.review_shared_memory()
    assert len(calls) == 2


@pytest.mark.parametrize("broken", ["review_shared_memory", "discover_skills"])
def test_scheduler_runs_other_pipeline_when_one_fails(env_home, monkeypatch, broken):  # noqa: F811
    calls = []

    def fail(*args, **kwargs):
        calls.append(broken)
        raise RuntimeError("temporary failure")

    monkeypatch.setattr(
        dreaming, "review_shared_memory", lambda: ("记忆冲突", ["digest", [[1, 2]]])
    )
    monkeypatch.setattr(
        dreaming, "discover_skills", lambda *a, **kw: ("", [], ["skill-id"])
    )
    monkeypatch.setattr(dreaming, broken, fail)
    monkeypatch.setattr(dreaming, "reclassify_unassigned_turns", lambda **kw: [])
    monkeypatch.setattr(dreaming, "cluster_all_spaces", lambda **kw: {})
    monkeypatch.setattr(dreaming, "discover_spaces", lambda *a, **kw: None)
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    _, _, _, conflicts, added = routines._dream(NOW, "03:00", True)
    assert calls == [broken]
    if broken == "review_shared_memory":
        assert conflicts == [] and added == ["skill-id"]
    else:
        assert conflicts == ["digest", [[1, 2]]] and added == []


def test_pending_expiry_and_bounded_recent_rejections(draft_context, monkeypatch):
    draft, _ = draft_context
    state = dreaming.meta()
    expired = {"kind": "skill", "id": "old", "expires_at": NOW.isoformat()}
    state["pending_proposals"] = [
        expired,
        {"kind": "skill", "id": "legacy"},
        {"kind": "skill", "id": "current"},
        {"kind": "memory", "id": "merge"},
    ]
    state["rejected_skill_fingerprints"] = [
        {"slug": "old", "rejected_at": (NOW - timedelta(days=91)).isoformat()},
        *({"slug": f"skill-{i}", "rejected_at": NOW.isoformat()} for i in range(100)),
    ]
    discovery.record_rejection(state, dict(draft, id="rejected"), NOW)
    dreaming.save(state)
    monkeypatch.setattr(
        aux_llm, "complete", lambda *a, **kw: pytest.fail("proposal queue is full")
    )
    assert dreaming.discover_skills(now=NOW)[2] == []
    state = dreaming.meta()
    assert [p["id"] for p in state["pending_proposals"]] == [
        "legacy",
        "current",
        "merge",
    ]
    recent = state["rejected_skill_fingerprints"]
    assert len(recent) == 100 and recent[0]["slug"] == "skill-1"
    assert recent[-1]["id"] == "rejected"
    assert discovery._duplicates(draft, recent, set())


def test_report_filters_expiry_and_resolve_persists_prune_on_404(env_home, monkeypatch):  # noqa: F811
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(dreaming, "datetime", FrozenDateTime)
    state = dreaming.meta()
    state["pending_proposals"] = [
        {"kind": "skill", "id": "old", "expires_at": NOW.isoformat(), "text": "已过期"},
        {"kind": "skill", "id": "legacy", "text": "旧版提案"},
        {
            "kind": "skill",
            "id": "current",
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "text": "待处理",
        },
        {"kind": "route", "id": "route", "text": "偏好建议"},
    ]
    state["rejected_skill_fingerprints"] = [
        {"slug": "expired", "rejected_at": (NOW - timedelta(days=91)).isoformat()},
    ]
    dreaming.save(state)
    with storage.database() as db:
        report = dreaming.build_dream_report(
            db,
            NOW,
            review_data=state,
            reclassified=[],
            verified_lint=[],
            conflicts_text="",
        )
    expected = ["legacy", "current", "route"]
    assert [p["id"] for p in report["proposals"]] == expected
    assert report["stats"]["proposals"] == len(expected)
    assert dreaming.meta()["pending_proposals"][0]["id"] == "old"
    with pytest.raises(dreaming.HTTPException) as error:
        dreaming.resolve("old", dreaming.Resolve(action="accept"))
    assert error.value.status_code == 404
    persisted = dreaming.meta()
    assert [p["id"] for p in persisted["pending_proposals"]] == expected
    assert persisted["rejected_skill_fingerprints"] == []


@pytest.mark.parametrize(
    "plugin_state", ["enabled", "enabled_during_inference", "disabled"]
)
def test_discovery_deduplicates_enabled_plugin_local_slugs(
    draft_context, monkeypatch, plugin_state
):
    draft, _ = draft_context
    slug = draft["slug"]
    canonical_slug = f"example-plugin:{slug}"
    plugin = PluginSkillRecord(
        canonical_slug=canonical_slug,
        slug=slug,
        plugin_id="example-plugin",
        plugin_name="Example",
        path="SKILL.md",
        priority=0,
        title="另一名称",
        trigger="使用插件专用命令时触发",
        executor="auto",
        content="插件说明",
        updated_at=NOW.isoformat(),
    )
    monkeypatch.setattr(
        skills, "_plugin_skill_records", lambda: {canonical_slug: plugin}
    )
    disabled = set() if plugin_state == "enabled" else {canonical_slug}
    monkeypatch.setattr(skills, "disabled_plugin_skills", lambda: disabled)

    def complete(prompt, **options):
        index = json.loads(prompt[1]["content"])["existing_skills"]
        assert (canonical_slug in {item["slug"] for item in index}) is (
            plugin_state == "enabled"
        )
        if plugin_state == "enabled_during_inference":
            disabled.clear()
        return {"skills": [draft]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    added = dreaming.discover_skills(now=NOW)[2]
    assert bool(added) is (plugin_state == "disabled")
    if added:
        disabled.clear()
        with pytest.raises(dreaming.HTTPException) as error:
            dreaming.resolve(added[0], dreaming.Resolve(action="accept"))
        assert error.value.status_code == 409
        assert not skills.path_for(slug).exists()


def test_concurrent_discovery_only_commits_one_proposal(draft_context, monkeypatch):
    draft, _ = draft_context
    called = False

    def complete(*args, **kwargs):
        nonlocal called
        if not called:
            called = True
            assert len(dreaming.discover_skills(now=NOW)[2]) == 1
        return {"skills": [draft]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert dreaming.discover_skills(now=NOW)[2] == []
    assert len(dreaming.meta()["pending_proposals"]) == 1


def test_discovery_resumes_after_one_new_execution_on_a_later_day(
    draft_context, monkeypatch
):
    draft, _ = draft_context
    calls = []

    def complete(prompt, **kwargs):
        calls.append([ep["id"] for ep in json.loads(prompt[1]["content"])["episodes"]])
        return (
            {"skills": [dict(draft, evidence_ids=calls[-1][:2])]}
            if len(calls) == 2
            else {"skills": []}
        )

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert dreaming.discover_skills(now=NOW)[2] == []
    assert len(calls) == 1
    later = NOW + timedelta(days=2)
    with storage.database() as db:
        fresh = add_turn(db, later, REQUEST)
        add_task(db, later, fresh)
    assert len(dreaming.discover_skills(now=later)[2]) == 1
    assert len(calls) == 2
    assert calls[-1][:2] == [fresh, max(draft["evidence_ids"])]
    assert dreaming.meta()["skill_discovery_state"]["last_max_message_id"] == fresh
