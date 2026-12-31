# ruff: noqa: F811
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_semantic_routing import MockRuntimeAdapter, client, env_home  # noqa: F401
from test_topics_and_dreaming import add_subtask, add_turn

from backend.agent import harness
from backend.core import storage
from backend.knowledge import dreaming, organizer, topics
from backend.runtime import aux_llm


def seed_topic(db, stamp, title, *, space="daily", **fields):
    tid = topics.write_topic(db, space, {"title": title}, stamp.isoformat())
    if fields:
        db.execute(
            "UPDATE space_topics SET "
            + ",".join(f"{key}=?" for key in fields)
            + " WHERE id=?",
            (*fields.values(), tid),
        )
    return tid, add_turn(db, stamp, title, space, topic_id=tid)


def current(db, tid):
    return dict(db.execute("SELECT * FROM space_topics WHERE id=?", (tid,)).fetchone())


def make_report(db, now, adapter=None):
    return dreaming.build_dream_report(
        db,
        now,
        review_data={"pending_proposals": []},
        reclassified=[],
        verified_lint=[],
        conflicts_text="",
        adapter=adapter,
    )


@pytest.mark.parametrize("status", ["done", "paused", "archived"])
def test_manual_state_lock_prevents_cluster_reactivation(client, status):
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, mid = seed_topic(db, now - timedelta(hours=1), "实施审计日志")
    patched = client.patch(f"/api/topics/{tid}", json={"status": status}).json()
    assert patched["status_locked"] and not patched["title_locked"]
    assert patched["status_source"] == "user"
    assert patched["closed_at"] and patched["closed_reason"] == "user_manual"
    adapter = MockRuntimeAdapter(
        lambda _: {
            "topics": [
                {
                    "id": tid,
                    "status": "active",
                    "message_ids": [mid],
                    "title": "尝试恢复主题",
                }
            ],
        }
    )
    topics.cluster_space_topics("daily", now=datetime.now(UTC), adapter=adapter)
    with storage.database() as db:
        assert current(db, tid)["status"] == status
    assert [
        t["id"]
        for t in client.get(f"/api/spaces/daily/topics?status={status}").json()[
            "topics"
        ]
    ] == [tid]
    reopened = client.patch(f"/api/topics/{tid}", json={"status": "active"}).json()
    assert (
        reopened["status"] == "active"
        and not reopened["status_locked"]
        and reopened["closed_at"] is None
    )


def test_decay_periods_and_live_work_guards(env_home):
    now = datetime.now(UTC).replace(microsecond=0)
    with storage.database() as db:
        normal, _ = seed_topic(db, now - timedelta(hours=72), "日报配置检查")
        recent, _ = seed_topic(
            db, now - timedelta(hours=72) + timedelta(seconds=1), "校验配置变更"
        )
        waiting, _ = seed_topic(
            db, now - timedelta(days=6), "供应商需求确认", wait_state="waiting_external"
        )
        expired, _ = seed_topic(
            db,
            now - timedelta(days=14),
            "等待供应商反馈",
            wait_state="waiting_external",
        )
        pinned, _ = seed_topic(
            db, now - timedelta(days=20), "置顶长期研究", pinned=1, locked=1
        )
        locked, _ = seed_topic(
            db, now - timedelta(days=20), "手动锁定状态", status_locked=1
        )
        todo, mid = seed_topic(db, now - timedelta(days=20), "待办保护主题")
        db.execute("INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (mid,))
        running, anchor = seed_topic(db, now - timedelta(days=20), "审批中子任务")
        task = add_subtask(db, now - timedelta(days=20), mid, anchor, None, "")
        db.execute(
            "UPDATE subtasks SET status='waiting_approval',finished_at=NULL WHERE id=?",
            (task,),
        )
        decision, did = seed_topic(db, now - timedelta(days=20), "待决策保留主题")
        db.execute(
            "UPDATE messages SET decision=? WHERE id=?",
            ('{"status":"pending","title":"确认接入策略"}', did),
        )
        fresh_work, anchor = seed_topic(db, now - timedelta(days=20), "新完成子任务")
        add_subtask(db, now - timedelta(days=1), anchor, anchor, None, "")
        assert topics.close_finished_topics(db, now.isoformat()) == 2
        for tid in (normal, expired):
            row = current(db, tid)
            assert row["status"] == "paused" and row["closed_reason"] == "stale_decay"
        assert all(
            current(db, tid)["status"] == "active"
            for tid in (
                recent,
                waiting,
                pinned,
                locked,
                todo,
                running,
                decision,
                fresh_work,
            )
        )
        assert (
            topics.close_finished_topics(db, (now + timedelta(days=8)).isoformat()) == 3
        )
        assert current(db, waiting)["status"] == "paused"


def reconciliation_reply(tid, mid, *, quote="实时纠偏改动已合并并上线验证", **fields):
    return {
        "updates": [
            {
                "topic_id": tid,
                "action": "mark_done",
                "evidence_message_id": mid,
                "evidence_quote": quote,
                "reason": quote,
                **fields,
            }
        ]
    }


def test_cross_topic_reconciliation_closes_design_from_later_merge_and_keeps_source(
    client,
):
    now = datetime.now(UTC)
    with storage.database() as db:
        design, _ = seed_topic(
            db, now - timedelta(days=1), "实时纠偏双轨方案设计", summary="待拍板后开发"
        )
        review, mid = seed_topic(
            db, now - timedelta(hours=2), "多任务交互与上线复盘", space="work"
        )
        db.execute(
            "UPDATE messages SET reply=? WHERE id=?",
            ("实时纠偏改动已合并并上线验证，版本通过回归检查。", mid),
        )
    renamed = client.patch(
        f"/api/topics/{design}", json={"title": "主会话实时纠偏双轨方案"}
    ).json()
    assert renamed["title_locked"] and not renamed["status_locked"]

    def respond(turn):
        payload = json.loads(turn.messages[-1]["content"])
        assert any(
            r["topic_id"] == review and r["id"] == mid for r in payload["recent_turns"]
        )
        return reconciliation_reply(design, mid)

    assert (
        topics.reconcile_open_topics(now=now, adapter=MockRuntimeAdapter(respond)) == 1
    )
    with storage.database() as db:
        row = current(db, design)
        assert row["status"] == "done" and row["closed_by_message_id"] == mid
        assert row["title"] == renamed["title"]
        assert row["closed_reason"] == "reconciled_by_evidence"
        assert (
            db.execute("SELECT topic_id FROM messages WHERE id=?", (mid,)).fetchone()[0]
            == review
        )
        report = make_report(db, now)
        assert all(item["topic_id"] != design for item in report["topics"])


@pytest.mark.parametrize(
    "guard",
    [
        "todo",
        "subtask",
        "decision",
        "pinned",
        "invalid_id",
        "invalid_quote",
        "race",
        "newer",
        "newer_filed",
        "edited_evidence",
    ],
)
def test_reconciliation_rejects_blocked_or_stale_closure(env_home, guard):
    now = datetime.now(UTC)
    quote = "实时纠偏改动已合并并上线验证"
    with storage.database() as db:
        tid, anchor = seed_topic(db, now - timedelta(days=2), "实时纠偏双轨方案设计")
        mid = add_turn(db, now - timedelta(hours=1), quote, domain="work")
        if guard == "todo":
            db.execute(
                "INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (anchor,)
            )
        elif guard == "subtask":
            sid = add_subtask(db, now, anchor, anchor, None, "")
            db.execute(
                "UPDATE subtasks SET status='running',finished_at=NULL WHERE id=?",
                (sid,),
            )
        elif guard == "decision":
            db.execute(
                "UPDATE messages SET decision=? WHERE id=?",
                ('{"status":"pending"}', anchor),
            )
        elif guard == "pinned":
            db.execute("UPDATE space_topics SET pinned=1 WHERE id=?", (tid,))
        elif guard in ("newer", "newer_filed"):
            add_turn(db, now, "复盘发现还需修复上线后回归", topic_id=tid, filed=guard == "newer_filed")

    def respond(_):
        if guard == "race":
            with storage.database() as db:
                db.execute(
                    "UPDATE space_topics SET wait_state='waiting_external' WHERE id=?",
                    (tid,),
                )
        elif guard == "edited_evidence":
            with storage.database() as db:
                db.execute("UPDATE messages SET content='部署仍待验证' WHERE id=?", (mid,))
        return reconciliation_reply(
            tid,
            mid + 500 if guard == "invalid_id" else mid,
            quote="不存在的闭环证据" if guard == "invalid_quote" else quote,
        )

    assert (
        topics.reconcile_open_topics(now=now, adapter=MockRuntimeAdapter(respond)) == 0
    )
    with storage.database() as db:
        assert current(db, tid)["status"] == "active"


@pytest.mark.parametrize("source", ["message", "subtask"])
def test_reconciliation_accepts_activity_refresh_and_evidence_topic_assignment(env_home, source):
    now = datetime.now(UTC)
    quote = "实时纠偏改动已合并并上线验证"
    with storage.database() as db:
        tid, _ = seed_topic(db, now - timedelta(days=2), "实时纠偏双轨方案设计")
        related, _ = seed_topic(db, now - timedelta(days=1), "上线复盘", space="work")
        at = now - timedelta(hours=1)
        mid = add_turn(db, at, quote, domain="work")
        sid = add_subtask(db, at, mid, mid, None, quote) if source == "subtask" else None

    def respond(_):
        with storage.database() as db:
            db.execute(
                "UPDATE space_topics SET updated_at=?,last_activity_at=? WHERE id=?",
                (now.isoformat(), now.isoformat(), tid),
            )
            db.execute("UPDATE messages SET topic_id=? WHERE id=?", (related, mid))
        return reconciliation_reply(
            tid, mid if sid is None else None, quote=quote, evidence_subtask_id=sid,
        )

    assert topics.reconcile_open_topics(now=now, adapter=MockRuntimeAdapter(respond)) == 1
    with storage.database() as db:
        row = current(db, tid)
        assert row["status"] == "done"
        assert row["closed_by_message_id"] == (mid if sid is None else None)
        assert row["closed_by_subtask_id"] == sid


def test_design_closeout_updates_progress_but_only_execute_can_close(env_home):
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, mid = seed_topic(db, now - timedelta(days=2), "部署缓存更新设计")
        sid = add_subtask(
            db, now - timedelta(hours=1), mid, mid, None, "部署缓存更新已完成"
        )
        db.execute(
            "UPDATE subtasks SET task_mode='design',runner_meta=? WHERE id=?",
            (
                json.dumps(
                    {
                        "closeout": {
                            "status": "done",
                            "did": "部署缓存更新已完成",
                            "next": "无",
                        }
                    }
                ),
                sid,
            ),
        )
        topics.sync_subtask_topic_and_domain(db, sid)
        row = current(db, tid)
        assert (
            row["progress"] == "部署缓存更新已完成"
            and row["closure_candidate_json"] == ""
        )
    response = reconciliation_reply(
        tid, None, quote="部署缓存更新已完成", evidence_subtask_id=sid
    )
    assert (
        topics.reconcile_open_topics(
            now=now, adapter=MockRuntimeAdapter(lambda _: response)
        )
        == 0
    )
    with storage.database() as db:
        db.execute(
            "UPDATE subtasks SET task_mode='execute',finished_at=? WHERE id=?",
            ((now - timedelta(minutes=10)).isoformat(), sid),
        )
        topics.sync_subtask_topic_and_domain(db, sid)
        assert (
            json.loads(current(db, tid)["closure_candidate_json"])["subtask_id"] == sid
        )
    assert (
        topics.reconcile_open_topics(
            now=now, adapter=MockRuntimeAdapter(lambda _: response)
        )
        == 1
    )
    with storage.database() as db:
        assert current(db, tid)["closed_by_subtask_id"] == sid


def test_organizer_updates_other_topic_wait_state_and_queues_closure(
    env_home, monkeypatch
):
    now = datetime.now(UTC)
    with storage.database() as db:
        old, _ = seed_topic(db, now - timedelta(days=2), "供应商接口设计")
        related, _ = seed_topic(db, now - timedelta(days=1), "供应商接入评审")
        locked, _ = seed_topic(
            db, now - timedelta(days=2), "已暂停部署", status="paused", status_locked=1
        )
        quote = "等待供应商提交修订后再复审"
        mid = add_turn(db, now, "同步接口评审的最新结果", reply=quote)
    monkeypatch.setattr(
        organizer.semantic_router, "classify_and_update_turn", lambda _: None
    )

    def summarize(*args, space_topics, **kwargs):
        assert {"progress", "last_activity_at"} <= space_topics[0].keys()
        return {
            "topic_id": related,
            "topic_updates": [
                {
                    "topic_id": old,
                    "progress": quote,
                    "closure_signal": "waiting_external",
                    "evidence": quote,
                },
                {
                    "topic_id": locked,
                    "progress": quote,
                    "closure_signal": "waiting_external",
                    "evidence": quote,
                },
                {
                    "topic_id": related,
                    "progress": "虚构进展",
                    "evidence": "不存在的证据",
                },
            ],
        }

    monkeypatch.setattr(organizer.deepseek, "summarize", summarize)
    organizer._organize(mid)
    with storage.database() as db:
        row = current(db, old)
        assert row["wait_state"] == "waiting_external" and row["wait_message_id"] == mid
        assert row["wait_note"] == quote
        assert current(db, locked)["wait_state"] == ""
        assert current(db, related)["progress"] != "虚构进展"
        assert (
            db.execute("SELECT topic_id FROM messages WHERE id=?", (mid,)).fetchone()[0]
            == related
        )
        finished = add_turn(db, now + timedelta(minutes=1), "供应商接口设计已合并")
        topics.apply_turn_updates(
            db,
            finished,
            "daily",
            [
                {
                    "topic_id": old,
                    "closure_signal": "likely_done",
                    "evidence": "供应商接口设计已合并",
                }
            ],
            {old},
        )
        row = current(db, old)
        assert row["status"] == "active" and row["wait_state"] == ""
        assert json.loads(row["closure_candidate_json"])["message_id"] == finished


def test_organizer_offers_first_classification_candidates_and_limits_writes(env_home, monkeypatch):
    now = datetime.now(UTC)
    quote = "等待供应商提交修订后再复审"
    with storage.database() as db:
        omitted, _ = seed_topic(db, now - timedelta(days=10), "更早的供应商接口设计", space="work")
        for number in range(12):
            seed_topic(db, now - timedelta(days=2), f"近期工作计划 {number}", space="work")
        target, _ = seed_topic(db, now - timedelta(days=1), "供应商接口设计", space="work")
        linked, _ = seed_topic(db, now - timedelta(days=1), "供应商接入评审", space="work")
        other, _ = seed_topic(db, now - timedelta(days=1), "个人订阅更新", space="daily")
        mid = add_turn(db, now, "同步供应商接入评审结果", domain=None, archived=0, reply=quote)
    original_apply = topics.apply_turn_updates

    def verify_candidates(db, mid, space, updates, candidates):
        assert space == "work"
        assert candidates == offered["work"]
        original_apply(db, mid, space, updates, candidates)

    offered = {}

    def summarize(*args, space_topics, **kwargs):
        for topic in space_topics:
            offered.setdefault(topic["space_slug"], set()).add(topic["id"])
        assert {target, linked} <= offered["work"]
        assert other in offered["daily"] and omitted not in offered["work"]
        return {
            "domain": "work", "archived": True, "domain_confidence": "high", "topic_id": linked,
            "topic_updates": [
                {"topic_id": tid, "progress": quote, "evidence": quote, "closure_signal": "waiting_external"}
                for tid in (target, other, omitted)
            ],
        }

    monkeypatch.setattr(topics, "apply_turn_updates", verify_candidates)
    monkeypatch.setattr(organizer.deepseek, "summarize", summarize)
    organizer._organize(mid)
    with storage.database() as db:
        assert tuple(db.execute("SELECT domain,topic_id FROM messages WHERE id=?", (mid,)).fetchone()) == ("work", linked)
        assert current(db, target)["wait_message_id"] == mid
        assert current(db, other)["wait_message_id"] is None
        assert current(db, omitted)["wait_message_id"] is None


@pytest.mark.parametrize("signal", ["waiting_external", "likely_done"])
def test_turn_updates_use_progress_evidence_and_keep_user_status(env_home, signal):
    now = datetime.now(UTC)
    quote = "已提交接口复审申请"
    with storage.database() as db:
        tid, _ = seed_topic(
            db, now - timedelta(days=1), "接口复审",
            status_source="user", closed_reason="保留的历史原因",
        )
        mid = add_turn(db, now, quote)
        add_subtask(db, now + timedelta(seconds=5), mid, mid, None, "")
        topics.assign_or_create_topic(db, mid, topic_id=tid)
        assert topics.activity_instant(current(db, tid)["last_activity_at"]) > now
        update = {"topic_id": tid, "closure_signal": signal, "evidence": quote}
        topics.apply_turn_updates(db, mid, "daily", [update], {tid})
        row = current(db, tid)
        assert row["status_source"] == "user"
        assert row["closed_reason"] == "保留的历史原因"
        assert topics.activity_instant(row["progress_evidence_at"]) == now
        if signal == "waiting_external":
            assert row["wait_message_id"] == mid
        else:
            assert json.loads(row["closure_candidate_json"])["message_id"] == mid
        older = add_turn(db, now - timedelta(seconds=1), quote)
        topics.apply_turn_updates(db, older, "daily", [{**update, "progress": "旧进展"}], {tid})
        assert current(db, tid) == row


def action(
    mid,
    *,
    text="确认接口范围后再启动实现",
    quote="等待确认接口范围后再启动实现",
    kind="recent_turn_commitment",
):
    return {
        "text": text,
        "evidence_kind": kind,
        "source_message_id": mid,
        "evidence_quote": quote,
    }


def test_report_gates_actions_by_fresh_source_and_later_completion(client, monkeypatch):
    monkeypatch.setattr(aux_llm, "routes", lambda: [])
    now = datetime.now(UTC)
    quote = "等待确认接口范围后再启动实现"
    with storage.database() as db:
        valid, v = seed_topic(
            db, now - timedelta(hours=1), "新接口实现", summary="旧摘要"
        )
        add_turn(db, now - timedelta(hours=2), "核对实施条件", topic_id=valid)
        db.execute("UPDATE messages SET reply=? WHERE id=?", (quote, v))
        stale, old = seed_topic(
            db, now - timedelta(days=4), "旧接口范围讨论", summary=quote
        )
        db.execute("UPDATE messages SET reply=? WHERE id=?", (quote, old))
        add_subtask(db, now - timedelta(hours=1), old, old, None, "旧接口已经合入")
        superseded, s = seed_topic(
            db, now - timedelta(hours=20), "缓存清理方案设计", summary=quote
        )
        db.execute("UPDATE messages SET reply=? WHERE id=?", (quote, s))
        sid = add_subtask(
            db, now - timedelta(hours=12), s, s, None, "缓存清理改动已合入"
        )
        info, i = seed_topic(db, now - timedelta(minutes=10), "发布进展同步")
        db.execute("UPDATE messages SET reply='适配改动已经上线' WHERE id=?", (i,))

    def respond(turn):
        by_id = {
            t["topic_id"]: t for t in json.loads(turn.messages[-1]["content"])["topics"]
        }
        assert by_id[stale]["recent_turns"] == []
        (completed,) = by_id[superseded]["recent_done_subtasks"]
        assert completed["id"] == sid and completed["finished_at"]
        return {
            "topics": [
                {"topic_id": stale, "next_actions": [action(old)]},
                {"topic_id": superseded, "next_actions": [action(s)]},
                {
                    "topic_id": info,
                    "next_actions": [action(i, quote="适配改动已经上线")],
                },
                {
                    "topic_id": valid,
                    "next_actions": [
                        "旧格式臆造",
                        action(old),
                        action(v, quote="编造原文"),
                        action(v),
                    ],
                },
            ]
        }

    with storage.database() as db:
        report = make_report(db, now, MockRuntimeAdapter(respond))
    by_id = {t["topic_id"]: t for t in report["topics"]}
    assert all(
        by_id[tid]["next_action_items"] == [] for tid in (stale, superseded)
    )
    assert info not in by_id  # A single informational turn is not daily progress.
    assert by_id[valid]["next_action_items"] == [action(v)]
    dreaming.write_report(report, dreaming.render_dream_markdown(report))
    original = (storage.MEM / "dreams" / f"{report['day']}.json").read_bytes()
    with storage.database() as db:
        add_turn(
            db, datetime.now(UTC), "接口确认无需跟进，改动已全部交付", topic_id=valid
        )
    entry = client.get("/api/dreams").json()[0]
    assert all(not item["next_actions"] for item in entry["report"]["topics"])
    assert (storage.MEM / "dreams" / f"{report['day']}.json").read_bytes() == original


def test_wait_followup_survives_six_days_then_dismisses_everywhere(client):
    now = datetime.now(UTC)
    wait = now - timedelta(days=6)
    quote = "等待作者提交修订后再复审"
    with storage.database() as db:
        topic, mid = seed_topic(
            db, wait, "第三方适配评审", wait_state="waiting_external"
        )
        db.execute("UPDATE messages SET reply=? WHERE id=?", (quote, mid))
        db.execute(
            "UPDATE space_topics SET wait_message_id=?,wait_evidence_at=? WHERE id=?",
            (mid, wait.isoformat(), topic),
        )
        assert topics.close_finished_topics(db, now.isoformat()) == 0
        proposal = action(mid, text=quote, quote=quote, kind="external_wait")
        adapter = MockRuntimeAdapter(
            lambda _: {"topics": [{"topic_id": topic, "next_actions": [proposal]}]}
        )
        assert make_report(db, now, adapter)["topics"] == []  # No six-day-old repeat.
        # A historic wait still has a source and can be dismissed from its historic snapshot.
        add_turn(db, wait-timedelta(minutes=1), "确认复审约束", topic_id=topic)
        report = make_report(db, wait, adapter)
        report.pop("daily_delta")
        assert report["topics"][0]["next_action_items"] == [proposal]
        dreaming.write_report(report, dreaming.render_dream_markdown(report))
        briefing = dreaming.morning_message(db, wait)
        bid = add_turn(db, wait, "", morning_briefing=json.dumps(briefing))
    detail_path = f"/api/topics/{topic}"
    assert client.get(detail_path).json()["next_action_items"] == [proposal]
    space_path = "/api/spaces/daily/topics"
    assert client.get(space_path).json()["topics"][0]["next_actions"] == [quote]
    assert client.get(space_path).json()["topics"][0]["wait_state"] == "waiting_external"
    assert client.get(f"/api/messages/{bid}").json()["morning_briefing"]["sections"][0][
        "items"
    ][0]["next_actions"] == [quote]
    assert (
        client.post(
            f"/api/topics/{topic}/dismiss-action", json={"text": quote + "。"}
        ).status_code
        == 200
    )
    assert (
        client.get("/api/dreams").json()[0]["report"]["topics"][0]["next_actions"] == []
    )
    assert client.get(detail_path).json()["next_action_items"] == []
    assert client.get(space_path).json()["topics"][0]["next_actions"] == []
    with storage.database() as db:
        assert make_report(db, now, adapter)["topics"] == []
    assert (
        client.patch(f"/api/topics/{topic}", json={"status": "done"}).status_code == 200
    )
    live = client.get(f"/api/messages/{bid}").json()["morning_briefing"]["sections"][0][
        "items"
    ][0]
    assert live["status"] == "done" and live["done"] and live["next_actions"] == []
    assert client.get("/api/dreams").json()[0]["report"]["topics"] == []
    with storage.database() as db:
        stored = json.loads(
            db.execute(
                "SELECT morning_briefing FROM messages WHERE id=?", (bid,)
            ).fetchone()[0]
        )
        assert stored["sections"][0]["items"][0]["next_actions"] == [quote]


def test_legacy_report_actions_render_and_can_be_dismissed(client):
    now = datetime.now(UTC)
    text = "安排后续方案复审"
    superseded = "联系供应商重新排期"
    with storage.database() as db:
        tid, _ = seed_topic(db, now - timedelta(minutes=5), "历史报告兼容主题")
        add_turn(db, now, "复核方案", topic_id=tid)
        report = make_report(db, now)
    report.pop("daily_delta")
    report["topics"][0].pop("next_action_items")
    report["topics"][0]["next_actions"] = [text, superseded]
    dreaming.write_report(report, dreaming.render_dream_markdown(report))
    entry = client.get("/api/dreams").json()[0]
    assert entry["report"]["topics"][0]["next_actions"] == [text, superseded]
    assert text in entry["memory"]
    space = "/api/spaces/daily/topics"
    assert client.get(space).json()["topics"][0]["next_actions"] == [text, superseded]
    with storage.database() as db:
        briefing, _ = dreaming.morning_sections(db, now)
        assert briefing["topics"][0]["next_actions"] == [text, superseded]
        briefing["topics"][0].pop("last_activity_at")
        snapshot = {"date": report["day"], "sections": [{"kind": "topics", "items": briefing["topics"]}]}
        bid = add_turn(db, now, "", morning_briefing=json.dumps(snapshot))
    briefing_path = f"/api/messages/{bid}"
    assert client.get(briefing_path).json()["morning_briefing"]["sections"][0]["items"][0]["next_actions"] == [text, superseded]
    assert (
        client.post(
            f"/api/topics/{tid}/dismiss-action", json={"text": text}
        ).status_code
        == 200
    )
    assert client.get("/api/dreams").json()[0]["report"]["topics"][0]["next_actions"] == [superseded]
    assert client.get(space).json()["topics"][0]["next_actions"] == [superseded]
    assert client.patch(f"/api/topics/{tid}", json={"progress": "复审已完成"}).status_code == 200
    assert client.get("/api/dreams").json()[0]["report"]["topics"][0]["next_actions"] == []
    assert client.get(space).json()["topics"][0]["next_actions"] == []
    assert client.get(briefing_path).json()["morning_briefing"]["sections"][0]["items"][0]["next_actions"] == []


def test_newest_empty_structured_followups_do_not_resurface_legacy_actions(env_home):
    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)
    with storage.database() as db:
        tid, _ = seed_topic(db, yesterday, "历史报告兼容主题")
        add_turn(db, yesterday, "后续进展", topic_id=tid)
        legacy = make_report(db, yesterday)
        legacy.pop("daily_delta")
        legacy["topics"][0].pop("next_action_items")
        legacy["topics"][0]["next_actions"] = ["安排后续方案复审"]
        newest = make_report(db, now)
        dreaming.write_report(legacy, "")
        dreaming.write_report(newest, "")
        item = {"topic_id": tid, "space_slug": "daily", "status": "active"}
        dreaming.attach_topic_followups(db, [item], now)
        assert item["next_actions"] == item["next_action_items"] == []


@pytest.mark.parametrize("waiting", [False, True])
def test_historical_report_uses_new_lifecycle_evidence_and_expires_at_cutoff(env_home, waiting):
    now = datetime.now(UTC)
    saved = now - timedelta(days=16)
    window = dreaming.EXTERNAL_WAIT_WINDOW if waiting else dreaming.TOPIC_ACTIVITY_WINDOW
    at = now - timedelta(days=6) if waiting else now - timedelta(hours=1)
    note = "等待供应商提交修订" if waiting else "已确认修订符合接口约定"
    with storage.database() as db:
        tid, _ = seed_topic(db, saved, "供应商接口复审")
        related, _ = seed_topic(db, saved, "供应商合同进展")
        for topic in (tid,related):
            add_turn(db, saved, "补充证据", topic_id=topic)
        report = make_report(db, saved)
        report.pop("daily_delta")
        for item in report["topics"]:
            item.pop("next_action_items")
            item["next_actions"] = ["安排旧方案复审"]
        # The progress turn belongs to a different topic. Its ordinary activity
        # must only extend the report card that receives a lifecycle update.
        mid = add_turn(db, at, note, topic_id=related)
        add_turn(db, now, "重新核对供应商验收范围", topic_id=related)
        topics.apply_turn_updates(db, mid, "daily", [{
            "topic_id": tid, "closure_signal": "waiting_external" if waiting else "none",
            "evidence": note, "progress": note,
        }], {tid})
        live = {(tid, "daily"): current(db, tid)}
        dreaming.write_report(report, dreaming.render_dream_markdown(report))
    folder = storage.MEM / "dreams"
    items = dreaming.recent_reports(folder, now)[0]["report"]["topics"]
    assert [item["topic_id"] for item in items] == [tid]
    assert items[0]["summary"] == note
    assert items[0]["wait_note"] == (note if waiting else "")
    assert topics.activity_instant(items[0]["last_activity_at"]) == at
    assert items[0]["next_actions"] == []
    boundary = dreaming.filter_report_topics(report, {(tid, "daily"): at}, at + window, live=live)
    assert [item["topic_id"] for item in boundary["topics"]] == [tid]
    expired = dreaming.recent_reports(folder, at + window + timedelta(seconds=1))
    assert expired[0]["report"]["topics"] == []


def test_pointers_and_wiki_expansion_use_different_activity_windows(
    env_home, monkeypatch
):
    now = datetime.now(UTC)
    with storage.database() as db:
        seed_topic(db, now - timedelta(hours=2), "最新发布进展")
        seed_topic(db, now - timedelta(hours=3), "近期复盘结果")
        seed_topic(db, now - timedelta(hours=4), "第三近期主题")
        seed_topic(db, now - timedelta(hours=71), "三天内普通主题")
        seed_topic(db, now - timedelta(hours=73), "已过期普通主题")
        seed_topic(
            db, now - timedelta(days=13), "等待作者修改", wait_state="waiting_external"
        )
        seed_topic(
            db, now - timedelta(days=15), "过期外部等待", wait_state="waiting_external"
        )
        seed_topic(db, now - timedelta(days=30), "长期置顶主题", pinned=1)
        _, open_mid = seed_topic(db, now - timedelta(days=30), "仍有待办主题")
        db.execute(
            "INSERT INTO tasks(source_msg_id,status) VALUES(?,'todo')", (open_mid,)
        )
        seed_topic(db, now, "已归档空间主题", space="stock", pinned=1)
        db.execute("UPDATE spaces SET archived=1 WHERE slug='stock'")
        pointers, titles = harness.active_space_topic_pointers(db, now=now)
        assert titles == ["最新发布进展", "近期复盘结果"]
        for title in (
            "三天内普通主题",
            "等待作者修改 (waiting external)",
            "长期置顶主题",
            "仍有待办主题",
        ):
            assert title in pointers
        for title in ("过期外部等待", "已过期普通主题", "已归档空间主题"):
            assert title not in pointers
        seen = []
        monkeypatch.setattr(
            harness.wiki_engine,
            "search_wiki",
            lambda db, query, **kwargs: seen.append(query) or [],
        )
        harness._relevant_wiki_context(db, "进展呢", None, active_topic_titles=titles)
        assert seen == ["进展呢 最新发布进展 近期复盘结果"]


@pytest.mark.real_storage_init
def test_migration_preserves_unattributed_legacy_completion_and_title_lock(env_home):
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, _ = seed_topic(db, now, "旧数据手动改名", status="done", locked=1)
        for column in ("status_locked", "closed_at", "closed_reason"):
            db.execute(f"ALTER TABLE space_topics DROP COLUMN {column}")
    storage.init()
    storage.init()
    with storage.database() as db:
        row = current(db, tid)
        assert row["locked"] and row["status_locked"]
        assert row["status"] == "done" and row["closed_reason"] == "legacy_completion"
        assert row["closed_at"] == now.isoformat()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_dismissed_actions_are_deduplicated_and_bounded(client):
    now = datetime.now(UTC)
    with storage.database() as db:
        tid, _ = seed_topic(db, now, "检查历史接口")
    path = f"/api/topics/{tid}/dismiss-action"
    actions = [char * 5 for char in "abcdefghijklmnopqrstu"]
    for text in actions:
        result = client.post(path, json={"text": text})
        assert result.status_code == 200
    repeated = client.post(path, json={"text": actions[-1].upper() + "!"})
    assert repeated.json()["dismissed_actions"] == actions[-20:]


def test_report_revalidates_open_decision_and_subtask(client):
    now = datetime.now(UTC)
    stamp = now - timedelta(minutes=10)
    with storage.database() as db:
        tid, mid = seed_topic(db, stamp, "接口发布与验证")
        db.execute(
            "UPDATE messages SET decision=? WHERE id=?",
            ('{"status":"pending","title":"确认新接口发布范围"}', mid),
        )
        sid = add_subtask(db, stamp, mid, mid, None, "")
        db.execute(
            "UPDATE subtasks SET status='queued',finished_at=NULL WHERE id=?", (sid,)
        )
    decision = action(
        mid, text="确认发布范围", quote="确认新接口发布范围", kind="pending_decision"
    )
    work = action(
        mid, text="跟进接入方式验证", quote="调研接入方式", kind="open_subtask"
    )
    work["source_subtask_id"] = sid
    adapter = MockRuntimeAdapter(
        lambda _: {"topics": [{"topic_id": tid, "next_actions": [decision, work]}]}
    )
    with storage.database() as db:
        report = make_report(db, now, adapter)
        assert report["topics"][0]["next_action_items"] == [decision, work]
        dreaming.write_report(report, dreaming.render_dream_markdown(report))
        db.execute(
            "UPDATE messages SET decision=? WHERE id=?", ('{"status":"resolved"}', mid)
        )
        db.execute(
            "UPDATE subtasks SET status='done',finished_at=? WHERE id=?",
            (now.isoformat(), sid),
        )
    assert (
        client.get("/api/dreams").json()[0]["report"]["topics"][0]["next_actions"] == []
    )
