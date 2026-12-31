import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from backend.core import config, events, storage
from backend.ops import restart_suggestion
from backend.runtime import aux_llm, subtask_review, subtasks

P0 = "新版缓存键包含租户 ID，已经修复分页数据串读。"
POLISHED = (
    "分页串读已解决，同一查询在不同租户下使用独立的缓存键。\n\n"
    "- **隔离规则**：租户 ID 和分页条件都进入缓存键。\n"
    "- **回归结果**：已用 12 个用例核验缓存隔离。"
)

ARCHIVED_BODY = "缓存隔离验证通过，分页顺序正确。\n" * 110


@pytest.fixture
def task(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    monkeypatch.setattr("backend.knowledge.organizer.submit", lambda _: None)
    monkeypatch.setattr("backend.knowledge.organizer.submit_subtask_wiki", lambda _: None)
    init_test_db()
    with storage.database() as db:
        parent = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('work',?,?,'2026-01-01',0)""",
            ("怎样修复租户串读？" + "问" * 420, "会核验缓存键和分页行为。" + "答" * 320),
        ).lastrowid
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode) VALUES(?,'排查缓存','调研','codex',
               'default','2026-01-01','running','callback')""",
            (parent,),
        ).lastrowid


def _fetch(tid):
    with storage.database() as db:
        mid = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        return storage.fetch_turn(db, mid)


def test_finish_delivers_then_polishes_same_message_with_options(task, monkeypatch):
    started = Event()
    allow_reply = Event()
    updates = []
    calls = []
    report = "# 缓存隔离报告\n\n" + "共 12 个用例通过。租户 ID 与分页条件均纳入缓存键。\n" * 100
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(events, "publish", lambda kind, subject: updates.append((kind, subject)))

    def complete(messages, **kwargs):
        calls.append((json.loads(messages[1]["content"]), kwargs))
        started.set()
        assert allow_reply.wait(5)
        return {
            "reply": POLISHED,
            "options_prompt": "还有两项验证可以继续做。",
            "options": [
                {"label": "确认是否需要发布"},
                {"label": "继续推进"},
                {"label": "查看完整报告"},
                {"label": "扩大跨租户压测", "description": "记录高并发命中率。", "recommended": True},
                {"label": "扩大跨租户压测"},
                {"label": "补测缓存过期路径", "recommended": True},
            ],
        }
    monkeypatch.setattr(aux_llm, "complete", complete)
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(subtask_review, "_pool", pool)
        submit = subtask_review.submit
        monkeypatch.setattr(subtask_review, "submit", lambda *a, **kw: submit(*a, **kw, force=True))
        try:
            subtasks.finish(task, 1, "done", result=(
                f"{report}\n<closeout>\nstatus: done\nanswer: {P0}\n"
                "verified: pytest 12 passed\n</closeout>"
            ))
            assert started.wait(5)
            initial = _fetch(task)
            assert initial["reply"] == P0
            assert initial["decision"] is None
            assert initial["callback_revision"] == 0
            assert updates.count(("message", initial["id"])) == 1
            event = subtasks.changes(after=0)[-1]
        finally:
            allow_reply.set()

    final = _fetch(task)
    assert final["id"] == initial["id"]
    assert final["reply"] == POLISHED
    assert final["callback_meta"] == initial["callback_meta"]
    assert final["callback_revision"] == 1
    [update] = subtasks.changes(after=event["event_id"])
    assert update["event_time"] == event["event_time"]
    assert update["result_turn"] == final
    assert subtasks.listing(before=None, limit=1, include_result_turn=True)["items"][0]["result_turn"] == final
    assert updates.count(("message", initial["id"])) == 2
    options = final["decision"]["questions"][0]["options"]
    assert [option["label"] for option in options] == ["扩大跨租户压测", "补测缓存过期路径"]
    assert [option["label"] for option in options if option.get("recommended")] == ["扩大跨租户压测"]
    [(payload, kwargs)] = calls
    assert kwargs == {"structured": True, "timeout": 25, "max_attempts": 1}
    assert payload["user_question"].startswith("怎样修复租户串读？")
    assert len(payload["user_question"]) == 400
    assert payload["dispatch_reply"].startswith("会核验缓存键和分页行为。")
    assert len(payload["dispatch_reply"]) == 300
    assert payload["closeout"]["answer"] == P0
    assert payload["result_preview"] == report[:1600]


@pytest.mark.parametrize("reply", [
    "配置已完成。",
    "已完成调研，核清了缓存机制，输出了完整报告。\n\n- **交付**：已验收。",
    None,
])
def test_unsafe_or_weak_polish_preserves_receipt(task, monkeypatch, reply):
    subtasks.finish(task, 1, "done", result=f"<closeout>\nstatus: done\nanswer: {P0}\n</closeout>")
    initial = _fetch(task)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])

    def complete(*args, **kwargs):
        if reply is None:
            raise TimeoutError
        return {"reply": reply, "options_prompt": "接下来怎么做？", "options": [{"label": "扩大缓存压测"}]}

    monkeypatch.setattr(aux_llm, "complete", complete)
    assert subtask_review.review_subtask(task, initial["id"]) is None
    final = _fetch(task)
    assert final["reply"] == P0
    assert final["decision"] is None


def test_polished_fyi_has_no_decision(task, monkeypatch):
    subtasks.finish(task, 1, "done", result=f"{ARCHIVED_BODY}\n<closeout>\nstatus: done\nanswer: {P0}\n</closeout>")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: {
        "reply": POLISHED, "options_prompt": "", "options": [],
    })
    subtask_review.review_subtask(task, _fetch(task)["id"])
    final = _fetch(task)
    assert final["reply"] == POLISHED
    assert final["decision"] is None


def test_polish_keeps_material_risk_and_caps_choices(task, monkeypatch):
    risk = "尚未在集成环境确认旧缓存键的淘汰行为。"
    subtasks.finish(task, 1, "done", result=(
        f"{ARCHIVED_BODY}\n<closeout>\nstatus: partial\nanswer: {P0}\nrisk: {risk}\n</closeout>"
    ))
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: {
        "reply": POLISHED,
        "options_prompt": "可以继续做哪些验证？",
        "options": [{"label": label} for label in (
            "检查旧缓存键淘汰日志", "扩大跨租户压测", "补测缓存过期路径", "测量缓存命中率",
        )],
    })
    subtask_review.review_subtask(task, _fetch(task)["id"])
    final = _fetch(task)
    assert final["reply"] == f"{POLISHED}\n\n> **部分完成**：{risk}"
    assert len(final["decision"]["questions"][0]["options"]) == 3


def test_off_skips_background_polish(task, monkeypatch):
    storage.set_settings({"post_subtask_review": "off"})
    subtasks.finish(task, 1, "done", result=f"<closeout>\nstatus: done\nanswer: {P0}\n</closeout>")
    submissions = []
    monkeypatch.setattr(subtask_review._pool, "submit", lambda *args: submissions.append(args))
    initial = _fetch(task)
    subtask_review.submit(task, initial["id"], force=True)
    assert not submissions
    assert _fetch(task)["reply"] == P0


def test_timeout_keeps_failed_receipt_and_existing_failure_card(task, monkeypatch):
    subtasks.finish(task, 1, "failed", error="执行器超时", auto_fallback=False)
    initial = _fetch(task)
    assert initial["decision"]
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(aux_llm, "complete", timeout)
    assert subtask_review.review_subtask(task, initial["id"]) is None
    assert _fetch(task) == initial


@pytest.mark.parametrize("mode", ["auto", "off"])
def test_scheduled_wrapup_without_user_action_stays_quiet(task, monkeypatch, mode):
    terminal = []
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(events, "emit_domain_event", lambda name, data: terminal.append((name, data)))
    storage.set_settings({"post_subtask_review": mode})
    subtasks.finish(task, 1, "done", result=(
        f"<closeout>\nstatus: partial\nanswer: {P0}\n"
        "risk: 已安排独立进程，结项后重启并核验。\n</closeout>"
    ))
    initial = _fetch(task)
    assert initial["callback_meta"]["pending_wrapup"]
    [(_, notice)] = terminal
    assert notice["needs_attention"] is False
    assert subtask_review.review_subtask(task, initial["id"], use_llm=False) is None
    assert _fetch(task) == initial


def test_polish_keeps_prose_after_redacting_private_details(task, monkeypatch):
    subtasks.finish(task, 1, "done", result=f"{ARCHIVED_BODY}\n<closeout>\nstatus: done\nanswer: {P0}\n</closeout>")
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(aux_llm, "complete", lambda *a, **kw: {
        "reply": POLISHED + "\n\n报告 /home/example/repo/report.md，联系 qa@example.org。密码是 Abc!9xK2mP7q。",
        "options": [],
    })
    subtask_review.review_subtask(task, _fetch(task)["id"])
    reply = _fetch(task)["reply"]
    assert reply.startswith(POLISHED)
    assert "~/repo/report.md" in reply
    assert "联系 [已隐藏]" in reply
    assert "密码是 [已隐藏]" in reply


def test_readonly_pytest_skip_alone_does_not_raise_attention_or_create_review_card(task):
    with storage.database() as db:
        db.execute("UPDATE subtasks SET task_mode='review' WHERE id=?", (task,))
    subtasks.finish(task, 1, "done", result=(
        f"<closeout>\nstatus: done\nanswer: {P0}\n"
        "verified: 只读沙箱 /tmp 不可写，无法启动 pytest\n</closeout>"
    ), meta={"sandbox": "read-only"})
    initial = _fetch(task)
    assert initial["callback_meta"]["delivery_status"] == "done"
    assert initial["callback_meta"]["verification_summary"] == "有验证记录"
    assert initial["reply"].startswith(P0)
    assert "无法启动 pytest" in initial["reply"]
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (task,)).fetchone()
        data = subtasks._json_object(row["runner_meta"])["closeout"]
        assert subtask_review.callback_attention_reason(db, row, data, review_callback=False) == ""
    assert subtask_review.review_subtask(task, initial["id"], use_llm=False) is None
    assert _fetch(task)["decision"] is None


@pytest.mark.parametrize("hard_signal", [False, True])
@pytest.mark.parametrize("use_snapshot", [False, True])
def test_async_restart_does_not_surface_review_options(task, tmp_path, monkeypatch, hard_signal, use_snapshot):
    deliveries = []
    monkeypatch.setattr(subtask_review, "submit", lambda *_, delivery: deliveries.append(delivery))
    if hard_signal:
        runtime = tmp_path / "runtime"
        runtime.mkdir(exist_ok=True)
        (runtime / "restart_status.json").write_text(json.dumps({
            "status": "draining", "id": "accepted", "triggered_by_subtask_id": task,
        }))
    risk = "新进程健康校验尚未完成" if hard_signal else "平滑重启已受理：scheduled"
    subtasks.finish(task, 1, "done", result=(
        f"<closeout>\nstatus: partial\nblocker_kind: none\nanswer: {P0}\nrisk: {risk}\n</closeout>"
    ))
    initial = _fetch(task)
    assert initial["callback_meta"]["pending_wrapup"]
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (task,)).fetchone()
        data = subtasks._json_object(row["runner_meta"])["closeout"]
        assert subtask_review.callback_attention_reason(db, row, data, review_callback=True) == ""

    # Neither the immediate snapshot nor reloading the delivery lets suggested
    # options from the polish model turn a detached wrap-up into a decision card.
    monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])
    monkeypatch.setattr(aux_llm, "complete", lambda *_, **__: {
        "reply": POLISHED,
        "options": [{"label": "重跑后台任务"}, {"label": "调整继续方式"}],
    })
    [delivery] = deliveries
    result = subtask_review.review_subtask(task, initial["id"], delivery=delivery if use_snapshot else None)
    assert result is None
    final = _fetch(task)
    assert final["reply"] == initial["reply"]
    assert final["decision"] is None


@pytest.mark.parametrize("use_snapshot", [False, True])
@pytest.mark.parametrize(("status", "fields", "condition", "blocked"), [
    ("done", "blocker_kind: none\nverified: pytest 12 passed\n", None, False),
    ("partial", "blocker_kind: human_gate\nverified: pytest 12 passed\n", None, False),
    ("partial", "blocker_kind: human_gate\nverified: pytest 12 passed\nrisk: A QA account is required.\n", None, True),
    ("partial", "blocker_kind: human_gate\nverified: pytest 2 failed\n", None, True),
    ("partial", "blocker_kind: human_gate\n", None, True),
    ("partial", "blocker_kind: human_gate\nverified: pytest 12 passed\n", "different_attempt", True),
    ("partial", "blocker_kind: human_gate\nverified: pytest 12 passed\n", "approval_denied", True),
])
def test_restart_activation_keeps_only_real_review_options(
    task, tmp_path, monkeypatch, use_snapshot, status, fields, condition, blocked,
):
    deliveries = []
    monkeypatch.setattr(subtask_review, "submit", lambda *_, delivery: deliveries.append(delivery))
    restart_suggestion.record(tmp_path / "runtime", task, 1)
    with storage.database() as db:
        if condition == "different_attempt":
            db.execute("UPDATE subtasks SET attempt=2 WHERE id=?", (task,))
        elif condition == "approval_denied":
            db.execute(
                """INSERT INTO subtask_steps(subtask_id,attempt,created_at,detail,kind,status)
                   VALUES (?,1,'2026-01-01','Approval denied','approval','failed')""",
                (task,),
            )
    subtasks.finish(task, 2 if condition == "different_attempt" else 1, "done", result=(
        f"<closeout>\nstatus: {status}\nanswer: {P0}\nactivation: restart_suggested\n{fields}</closeout>"
    ))
    initial = _fetch(task)
    assert initial["callback_meta"]["delivery_status"] == ("partial" if blocked else "done")
    assert initial["callback_meta"]["blocker_kind"] == ("human_gate" if blocked else "none")
    [delivery] = deliveries
    subtask_review.review_subtask(task, initial["id"], delivery=delivery if use_snapshot else None, use_llm=False)
    final = _fetch(task)
    assert bool(final["decision"]) == blocked
    if blocked:
        assert "补充授权后继续" in _card_labels(final)
    else:
        monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])
        monkeypatch.setattr(aux_llm, "complete", lambda *_, **__: {
            "reply": POLISHED,
            "options_prompt": "现在重启吗？",
            "options": [{"label": "重启服务"}],
        })
        subtask_review.review_subtask(task, final["id"], delivery=delivery if use_snapshot else None)
        assert _fetch(task)["decision"] is None


def _finish_in_mode(tid, mode, answer=P0, fields="", *, closeout_status="done"):
    with storage.database() as db:
        db.execute("UPDATE subtasks SET task_mode=? WHERE id=?", (mode, tid))
    subtasks.finish(tid, 1, "done", result=(
        f"<closeout>\nstatus: {closeout_status}\nanswer: {answer}\n{fields}\n</closeout>"
    ))
    return _fetch(tid)


def _stub_review(monkeypatch, reply, *labels):
    calls = []

    def complete(messages, **kwargs):
        calls.append((messages[0]["content"], json.loads(messages[1]["content"])))
        return {
            "reply": reply, "options_prompt": "接下来如何处理？" if labels else "",
            "options": [{"label": label} for label in labels],
        }

    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(aux_llm, "complete", complete)
    return calls


def _card_labels(turn):
    card = turn["decision"]
    return [option["label"] for option in card["questions"][0]["options"]] if card else []


@pytest.mark.parametrize(("mode", "status", "fields", "first_label", "summary", "has_next"), [
    ("design", "done", "", "按推荐方案派发实现", "", False),
    ("execute", "done", "next: 扩大跨租户压测", "扩大跨租户压测", "", True),
    ("execute", "done", "verified: pytest 2 failed", "核查验证失败并修复", "验证未通过", False),
    ("execute", "blocked", "blocker_kind: human_gate", "补充授权后继续", "", False),
])
def test_empty_model_options_preserves_deterministic_default_card(
    task, monkeypatch, mode, status, fields, first_label, summary, has_next,
):
    initial = _finish_in_mode(task, mode, fields=fields, closeout_status=status)
    calls = _stub_review(monkeypatch, POLISHED)
    subtask_review.review_subtask(task, initial["id"])
    final = _fetch(task)
    assert final["reply"] == initial["reply"]
    assert _card_labels(final)[0] == first_label
    [(_, payload)] = calls
    assert payload["verification_summary"] == initial["callback_meta"]["verification_summary"] == summary
    assert payload["has_explicit_next"] is has_next


@pytest.mark.parametrize(("mode", "fields", "expected"), [
    ("design", "", ["按推荐方案派发实现", "调整方案范围", "暂不改动"]),
    ("execute", "next: 补测缓存过期路径", ["补测缓存过期路径"]),
])
def test_weak_polish_discards_model_options_but_keeps_default_card(task, monkeypatch, mode, fields, expected):
    initial = _finish_in_mode(task, mode, fields=fields)
    calls = _stub_review(monkeypatch, "配置已完成。", "扩大缓存压测")
    subtask_review.review_subtask(task, initial["id"])
    assert len(calls) == 1
    final = _fetch(task)
    assert final["reply"] == initial["reply"]
    assert _card_labels(final) == expected


def test_execute_stage_gate_smoke_test_surfaces_executable_options(task, monkeypatch):
    initial = _finish_in_mode(task, "execute", "冒烟测试已通过，可以开始开发 AGY 常驻适配器。", "verified: pytest 12 passed")
    calls = _stub_review(
        monkeypatch, "AGY 冒烟测试全部通过，已验证适配器所需的会话建立与工具调用。可以开始开发常驻适配器。",
        "开发 AGY 常驻适配器", "确认是否启动开发", "合入目标分支或先补测",
    )
    subtask_review.review_subtask(task, initial["id"])
    [(system, payload)] = calls
    assert "task_mode=execute" in system and "阶段性验证/冒烟/PoC/试跑" in system
    assert payload["verification_summary"] == initial["callback_meta"]["verification_summary"] == "验证通过"
    assert payload["has_explicit_next"] is False
    assert _card_labels(_fetch(task)) == ["开发 AGY 常驻适配器"]


@pytest.mark.parametrize("answer", [
    "CI 检查全绿，PR 已合入 main，目标分支已包含这次修复。",
    "评审意见已发到目标 PR，包含两项需要修复的问题及对应证据。",
])
def test_terminal_closed_execute_task_stays_quiet(task, monkeypatch, answer):
    initial = _finish_in_mode(task, "execute", answer)
    calls = _stub_review(monkeypatch, answer)
    subtask_review.review_subtask(task, initial["id"])
    [(system, _)] = calls
    assert "PR 已合入、评论已发出" in system
    assert _fetch(task)["decision"] is None
    with storage.database() as db:
        row = db.execute("SELECT * FROM subtasks WHERE id=?", (task,)).fetchone()
        data = json.loads(row["runner_meta"])["closeout"]
        assert subtask_review.callback_attention_reason(db, row, data, review_callback=True) == ""


@pytest.mark.parametrize(("mode", "answer", "guidance", "options", "expected"), [
    ("research", "缓存默认会保留三十分钟，读取不会延长有效期。", "纯知识检索", [], []),
    ("review", "评审发现两项 P1：租户键冲突，且缓存清理会遗漏旧键。", "P0/P1/P2 待修项",
     ["修复 2 项 P1 后复审", "确认是否合入"], ["修复 2 项 P1 后复审"]),
])
def test_research_and_review_mode_addenda_and_fyi_silence(
    task, monkeypatch, mode, answer, guidance, options, expected,
):
    initial = _finish_in_mode(task, mode, answer, "verified: 静态通读缓存实现")
    calls = _stub_review(monkeypatch, answer, *options)
    subtask_review.review_subtask(task, initial["id"])
    [(system, payload)] = calls
    assert f"task_mode={mode}" in system and guidance in system
    assert payload["verification_summary"] == initial["callback_meta"]["verification_summary"] == "有验证记录"
    assert _card_labels(_fetch(task)) == expected


def test_done_with_three_explicit_next_actions_emits_up_to_three_while_partial_caps_two():
    actions = ["扩大跨租户压测", "补测缓存过期路径", "测量缓存命中率", "验证旧缓存键淘汰"]
    task = {"status": "done", "task_mode": "execute"}
    for status, cap in [("done", 3), ("partial", 2)]:
        _, options = subtask_review._default_options(task, {"status": status, "next": "；".join(actions)})
        assert [option["label"] for option in options] == actions[:cap]


def test_sandbox_diagnosis_cannot_be_polished_into_a_permission_request(task, monkeypatch):
    monkeypatch.setattr(subtask_review, 'submit', lambda *a, **kw: None)
    subtasks.finish(task, 1, 'done', result='<closeout>\nstatus: blocked\nblocker_kind: env_sandbox\n'
                    'risk: 无法读取其余文件\nnext: 放开沙箱后重跑\n</closeout>')
    monkeypatch.setattr(aux_llm, 'routes', lambda: pytest.fail('diagnosis should not ask a model to propose actions'))
    subtask_review.review_subtask(task, _fetch(task)['id'])
    card = _fetch(task)['decision']
    assert card and not card['allow_delegate'] and '只读核验' in str(card) and '放开沙箱' not in str(card)


@pytest.mark.parametrize("prefix", ["待", "等待"])
def test_review_callback_keeps_conditional_merge_action(task, monkeypatch, prefix):
    with storage.database() as db:
        db.execute("UPDATE subtasks SET task_mode='review' WHERE id=?", (task,))
    subtasks.finish(task, 1, "done", f"{P0}\n<closeout>\nstatus: done\nanswer: {P0}\n"
                    f"next: {prefix} CI 检查通过后合入目标分支\n</closeout>")
    callback = _fetch(task)
    monkeypatch.setattr(aux_llm, "routes", lambda: [("configured", "fast")])
    monkeypatch.setattr(aux_llm, "complete", lambda *a, **kw: {
        "reply": POLISHED, "options_prompt": "需要继续吗？", "options": [{"label": "立即合入目标分支"}],
    })
    result = subtask_review.review_subtask(task, callback["id"])
    assert result and result["decision"]["questions"][0]["options"][0]["label"] == "待CI 检查通过后合入目标分支"


@pytest.mark.parametrize("text", ["待检查结果", "等待检查结果", "待用户确认后合入", "等待 CI 通过后合入或回退"])
def test_no_review_action_for_passive_or_ambiguous_wait(text):
    assert not subtask_review._extract_actions({"next": text}, task_mode="review")
