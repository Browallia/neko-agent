"""Tests for reply purity sanitization, main-chat long-reply archiving, and subtask <closeout> loop."""

import json

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.agent import cli_chat, decisions, delivery, harness, reply_sanitizer
from backend.core import config, events, storage
from backend.knowledge import organizer
from backend.knowledge.router import SECRET
from backend.runtime import closeout, runners, step_summary, subtask_review, subtasks
from backend.runtime.adapters.base import RuntimeEvent, RuntimeFailure


def _init_env(monkeypatch, tmp_path, *, token="reply-purity-token"):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "TOKEN", token)
    storage.init()
    return root


@pytest.mark.parametrize("phrase", [
    "复用现有 Bearer Token 鉴权",
    "Use a Bearer token for authentication",
    "Authorization: Bearer <token>",
    "Authorization: Bearer abc123",
    "Authorization: Bearer Token",
    "Document Bearer authentication",
])
def test_bearer_concepts_survive_closeout_and_execution(phrase):
    assert not SECRET.search(phrase)
    assert subtasks.safe_detail(phrase) == phrase
    assert step_summary.redact_sensitive(phrase) == phrase
    closeout_data, _ = closeout.extract_closeout(f"<closeout>\nnext: {phrase}\n</closeout>")
    assert closeout_data["next"] == phrase


@pytest.mark.parametrize("phrase", [
    "Authorization: Bearer qJ8kTm2zPv9LsW3h",
    "Bearer dGhpcy1pcy1hLXJhbmRvbS10b2tlbg==",
    "Bearer eW91.HJ1_AbCd.A1b2C3d4",
])
def test_bearer_credentials_stay_redacted(phrase):
    assert SECRET.search(phrase)
    assert subtasks.safe_detail(phrase) == "[已隐藏]"
    assert "[已隐藏]" in step_summary.redact_sensitive(phrase)


@pytest.mark.parametrize("alias", ["actions", "next_actions", "action", "后续动作", "可执行动作"])
def test_closeout_aliases_actions_and_next_actions_to_next(alias):
    actions = "开发常驻适配器；补测缓存过期路径"
    data, _ = closeout.extract_closeout(f"<closeout>\n{alias}: {actions}\n</closeout>")
    assert data == {"next": actions}
    assert subtask_review._extract_actions(data) == ["开发常驻适配器", "补测缓存过期路径"]


@pytest.mark.parametrize(("mode", "guidance"), [
    ("execute", "阶段性验证/冒烟/PoC/试跑"),
    ("research", "纯知识检索或已完成问答"),
    ("review", "可合入或存在明确的 P0/P1 待修项"),
])
def test_worker_mode_contract_describes_stage_gate_next(mode, guidance):
    contract = runners.task_mode_contract(mode)
    assert guidance in contract and "省略 next" in contract
    if mode in ("research", "review"):
        assert "描述本任务报告是否交付完整" in contract
    assert "需用户拍板推进" in closeout.CLOSEOUT_PROMPT_CONTRACT
    assert "任务已完全闭环则省略" in closeout.CLOSEOUT_PROMPT_CONTRACT


@pytest.mark.parametrize("next_step", ["", "无", "[已隐藏]", "查看完整报告与改动细节", "继续推进"])
def test_successful_review_without_action_has_no_options(next_step):
    assert subtask_review._default_options({"status": "done"}, {"next": next_step}) is None


def test_review_options_contain_only_real_actions():
    result = subtask_review._default_options(
        {"status": "done"},
        {"status": "done", "next": ["[已隐藏]", "查看完整报告与改动细节", "实现 Bearer Token 鉴权"]},
    )
    assert result is not None
    assert result[0] == "子任务已交付，是否继续推进下一步？"
    assert result[1] == [
        {"label": "实现 Bearer Token 鉴权", "recommended": True},
    ]


def test_review_setting_enables_polish_unless_off():
    assert subtask_review.should_review("auto")
    assert subtask_review.should_review("always")
    assert not subtask_review.should_review(" OFF ")


@pytest.mark.parametrize("status", ["failed", "blocked"])
def test_review_offers_recovery_for_incomplete_closeouts(status):
    task = {"status": "done"}
    closeout_data = {"status": status, "next": "取消确认"}
    _, options = subtask_review._default_options(task, closeout_data)
    assert options[0]["label"] == "重试该子任务"
    assert all(opt["label"] != "取消确认" for opt in options)


def test_partial_closeout_only_offers_options_when_concrete_actions_exist():
    task = {"status": "done"}
    no_action_closeout = {"status": "partial", "next": "取消确认"}
    assert subtask_review._default_options(task, no_action_closeout) is None

    actionable_closeout = {
        "status": "partial",
        "next": "补测移动端弱网重试；核验线上日志无报错；保留第三项不超限",
    }
    prompt, options = subtask_review._default_options(task, actionable_closeout)
    assert "尚有收尾项待确认" in prompt
    assert options == [
        {"label": "补测移动端弱网重试", "recommended": True},
        {"label": "核验线上日志无报错", "recommended": False},
    ]


def test_callback_keeps_long_artifact_details_in_full_report(monkeypatch, tmp_path):
    root = _init_env(monkeypatch, tmp_path)
    tid = _seed_subtask(str(tmp_path), "检查交付", "列出交付文件")
    artifacts = "、".join(f"hub/generated/module_{i}/server.py" for i in range(100))
    result = (
        "<closeout>\nstatus: done\ndid: 已核对全部交付文件。\n"
        f"artifacts: {artifacts}\nverified: 测试已通过。\n</closeout>"
    )
    subtasks.finish(tid, 1, "done", result=result)
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        turn = storage.fetch_turn(db, task["result_message_id"])

    assert turn["reply"] == "**结论**：已核对全部交付文件。"
    assert artifacts in (root / "reports" / task["report_path"]).read_text()
    assert json.loads(task["runner_meta"])["closeout"]["artifacts"] == artifacts


def test_partial_child_notifies_once_and_next_attempt_does_not_inherit_it(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    monkeypatch.setattr(events, "has_domain_listeners", lambda: True)
    monkeypatch.setattr(subtasks.semantic_router, "classify_subtask_completion", lambda _: None)
    monkeypatch.setattr(organizer, "submit_subtask_wiki", lambda _: None)
    monkeypatch.setattr(subtask_review.aux_llm, "routes", lambda: [])
    delivered = []

    def capture(event, data):
        # The subscriber can read the terminal write as soon as the event is emitted.
        with storage.database() as db:
            assert db.execute("SELECT status FROM subtasks WHERE id=?", (data["subtask_id"],)).fetchone()[0] == "done"
        delivered.append((event, data))

    monkeypatch.setattr(events, "emit_domain_event", capture)
    tid = _seed_subtask(str(tmp_path), "检查交付", "核对测试结果")
    subtasks.finish(
        tid, 1, "done",
        result="<closeout>\nstatus: partial\nanswer: 配置已经更新。\nrisk: 尚待部署确认。\n</closeout>",
        meta={"duration_ms": 2000},
    )
    cb_mid = subtasks.detail(tid)["result_message_id"]
    assert subtask_review.review_subtask(tid, cb_mid, use_llm=False) is None
    with storage.database() as db:
        msg = db.execute("SELECT reply, decision FROM messages WHERE id=?", (cb_mid,)).fetchone()
    assert "配置已经更新。" in msg["reply"]
    assert "尚待部署确认。" in msg["reply"]
    assert msg["decision"] is None
    [(event, data)] = delivered
    assert event == "subtask.completed"
    assert data["closeout_status"] == "partial"
    assert data["needs_attention"] is True
    assert data["attention_reason"] == "尚待部署确认。"
    assert data["duration_sec"] == 2

    subtasks.send_message(tid, "已确认，请继续。", source="drawer")
    assert subtasks.claim()["id"] == tid
    assert subtasks._claim_next_pending_message(tid, 2) is not None
    subtasks.finish(tid, 2, "done", result="部署成功。", meta={"duration_ms": 1000})
    assert len(delivered) == 2
    event, data = delivered[-1]
    assert event == "subtask.completed"
    assert data["closeout_status"] == "done"
    assert data["needs_attention"] is False
    assert data["attention_reason"] == ""


def test_main_knock_notifies_once_after_decision_is_persisted(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    decision, _ = decisions.normalize_decision({
        "title": "部署时间",
        "question": "今天部署吗？",
        "options": [{"label": "今天"}, {"label": "明天"}],
    })

    def fake_run(turn, prompt):
        assert delivery.deliver(turn["id"], decision, "请选部署时间。")["ok"]
        yield {"decision": decision}
        yield {"finish": {"reply": "请选部署时间。", "tool_calls": [], "decision": decision}}

    delivered = []

    def capture(event, data):
        with storage.database() as db:
            assert storage.fetch_turn(db, data["message_id"])["decision"] == decision
        delivered.append((event, data))

    monkeypatch.setattr(web, "offline", lambda _: False)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(web.agent, "run_deepseek_turn", fake_run)
    monkeypatch.setattr(organizer, "submit", lambda _: None)
    monkeypatch.setattr(events, "emit_domain_event", capture)
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    response = client.post(
        "/api/chat/send",
        json={"text": "安排部署时间", "provider": "deepseek"},
        headers={"Authorization": "Bearer reply-purity-token", "Accept": "text/event-stream"},
    )
    assert response.status_code == 200
    [(event, data)] = delivered
    assert event == "decision.required"
    assert data["title"] == "部署时间"
    assert data["summary"] == "今天部署吗？"


# ---------------------------------------------------------------------------
# 1. Reply purity sanitizer & anti-false-positive guarantees
# ---------------------------------------------------------------------------


def test_sanitize_reply_strips_id30_and_id32_style_draft_handoff_leaks():
    leak_32 = (
        "非常清晰完整了！我们来把所有核验过的一手信息做个干净利落的整理，直接回复用户：\n\n"
        "1. **核心定位**：草稿要点一。\n"
        "2. **配队推荐**：草稿要点二。\n\n"
        "不需要调用其他应用工具，直接用清晰、利落的中文回复用户。"
        "佩洛伊斯定位是以太·强攻驻场主 C，推荐围绕「1 强攻 + 1 击破 + 1 支援」配队。"
    )
    cleaned_32 = reply_sanitizer.sanitize_reply(leak_32)
    assert cleaned_32 == "佩洛伊斯定位是以太·强攻驻场主 C，推荐围绕「1 强攻 + 1 击破 + 1 支援」配队。"

    leak_30 = (
        "先看一下归类：这次是元旦出行规划，不需要额外调用 assign_space。\n\n"
        "来组织回复内容，保持温暖轻柔又实用的陪伴感：\n"
        "1. 窑湖小镇\n"
        "2. 宜兴竹海\n\n"
        "检查格式规则：不要用 emoji 和 em dash。好了，直接输出。"
        "宜兴冬天很适合度短假，建议第一晚逛窑湖小镇，第二天去大觉寺和竹海。"
    )
    cleaned_30 = reply_sanitizer.sanitize_reply(leak_30)
    assert cleaned_30 == "宜兴冬天很适合度短假，建议第一晚逛窑湖小镇，第二天去大觉寺和竹海。"


@pytest.mark.parametrize(
    "pivot",
    ["现在简洁回复用户即可。", "这里只需简明回复用户就好。", "这里直接回复用户即可。"],
)
def test_sanitize_reply_strips_id37_build_self_talk(pivot):
    draft = (
        "前端 `tsc --noEmit && vite build` 顺利通过，因为是纯前端构建产物更新，"
        "后端服务无需重启，已经直接生效。"
    )
    answer = "已经修好并重新构建上线了…"
    assert reply_sanitizer.sanitize_reply(draft + pivot + answer) == answer


def test_sanitize_reply_strips_leading_cn_en_monologue_and_trailing_self_check():
    cn_lead = (
        "非常清晰完整了！我们来把核验过的信息整理一下，直接回复用户：\n\n"
        "明天上海多云转晴，气温 6–14°C，出门带件薄羽绒即可。"
    )
    assert reply_sanitizer.sanitize_reply(cn_lead) == "明天上海多云转晴，气温 6–14°C，出门带件薄羽绒即可。"

    en_lead = (
        "Everything is verified. Let me organize the findings and reply directly to the user:\n\n"
        "The migration finished cleanly with zero dropped rows."
    )
    assert reply_sanitizer.sanitize_reply(en_lead) == "The migration finished cleanly with zero dropped rows."

    trailing = (
        "已为你汇总本周 3 项核心待办。\n\n"
        "检查格式规则：未使用 emoji，结构清晰。"
    )
    assert reply_sanitizer.sanitize_reply(trailing) == "已为你汇总本周 3 项核心待办。"


def test_sanitize_reply_never_harms_normal_user_facing_prose_or_code_blocks():
    polite_to_user = (
        "非常清晰！我来帮你把这三件事整理成一份简短清单：\n\n"
        "- 第一项：确认部署窗口\n"
        "- 第二项：跑完回归测试"
    )
    assert reply_sanitizer.sanitize_reply(polite_to_user) == polite_to_user

    discussing_prompts = (
        "关于你在文档里提到的“直接回复用户”规则，建议按下面模板写：\n\n"
        "```text\n"
        "检查格式规则：无 emoji。好了，直接输出。\n"
        "直接回复用户：请给出结论。\n"
        "```\n\n"
        "这样写能明确约束模型行为。"
    )
    assert reply_sanitizer.sanitize_reply(discussing_prompts) == discussing_prompts

    quoted_build_pivot = (
        "保留示例「构建已通过。现在简洁回复用户即可。」供核对。\n\n"
        "```text\n这里只需简明回复用户就好。\n已经修好。\n```"
    )
    assert reply_sanitizer.sanitize_reply(quoted_build_pivot) == quoted_build_pivot

    short_reply = "已加入待办。"
    assert reply_sanitizer.sanitize_reply(short_reply) == short_reply

    meta_only = "检查格式规则：无 emoji。"
    # Safety invariant: never empty out a non-empty reply
    assert reply_sanitizer.sanitize_reply(meta_only) == meta_only


_RESEARCH_DRAFT = (
    "完全看明白了！非常简洁干净。\n\n"
    "- 草稿中重复列出了网页安装机制。\n\n"
    "信息已经 100% 核实清楚，直接简明利落地回复用户，并在末尾顺带提供下一步选项。"
    "按照系统规则，这里不需要弹 `present_options`（用户只是问实现机制），"
    "用自然简洁的中文总结即可，最后一句轻提一下可以随时安排。"
)
_RESEARCH_ANSWER = (
    "示例项目通过 Web App Manifest 提供网页安装入口。\n\n"
    "### HTML 声明\n\n"
    "- 页面通过 Manifest 链接提供安装配置。\n\n"
    "### `/manifest.webmanifest` 核心配置\n```json\n{\n"
    '  "display": "standalone"\n'
    "}\n```\n\n{\n[\n]\n}\n\n"
    "- 安装后以独立窗口打开。\n\n"
    "### HTML 示例\n~~~html\n<div>\n### 围栏中的伪标题\n</div>\n~~~\n"
)


def test_research_draft_is_removed_without_changing_technical_discussion():
    assert reply_sanitizer.sanitize_reply(_RESEARCH_DRAFT + _RESEARCH_ANSWER) == _RESEARCH_ANSWER.strip()
    assert reply_sanitizer.sanitize_reply(
        "完全看明白了！信息都已查清楚，现在直接回复用户。示例项目提供安装入口。"
    ) == "示例项目提供安装入口。"
    technical_answer = (
        "这是 `present_options` 和 `dispatch_subtask` 的区别。"
        "直接调用接口回复用户，需要先检查事件类型。\n"
        "按照系统规则，这里不需要弹 `present_options`。"
        "继续执行时要检查工具权限。\n"
        "回归测试示例「开头。信息已核实清楚，直接回复用户。」应保留原样。"
    )
    assert reply_sanitizer.sanitize_reply(technical_answer) == technical_answer


def test_summary_prefers_intro_and_omits_code_and_heading_only_sections():
    summary = reply_sanitizer.summarize_main_reply(_RESEARCH_ANSWER)
    assert summary == "示例项目通过 Web App Manifest 提供网页安装入口。\n\n其余内容见完整报告。"
    code_only = "### HTML 示例\n~~~html\n<div>\n### 围栏中的伪标题\n</div>\n~~~"
    assert reply_sanitizer.summarize_main_reply(code_only) == "其余内容见完整报告。"


def test_preview_prefers_explicit_summary_over_introduction():
    report = "Some background.\n\n# Executive summary\n\nThe release is ready.\n\n# Details\n" + "x" * 3000
    assert reply_sanitizer.summarize_main_reply(report, language="en") == (
        "The release is ready.\n\nSee the full report for more."
    )


@pytest.mark.parametrize("heading", ["# 水位判定", "## 水位判定", "**水位判定**", "1. **水位判定**", "水位判定：", "Watermark:"])
@pytest.mark.parametrize("sep", ["\n", "\n\n"])
def test_preview_rolls_back_heading_with_first_body_item(heading, sep):
    first = "## 当前状态\n运行正常。"
    item = "- 超出预算的完整正文，不应该被切成半句。" * 20
    body = f"{first}\n\n{heading}{sep}{item}"
    preview = reply_sanitizer.summarize_main_reply(body, limit=96)
    assert preview == f"{first}\n\n其余内容见完整报告。"
    assert reply_sanitizer.summarize_main_reply(f"{heading}{sep}{item}", limit=96) == "其余内容见完整报告。"
    assert reply_sanitizer.summarize_main_reply(f"{heading}{sep}- 运行正常。") == f"{heading}{sep}- 运行正常。"
    assert reply_sanitizer.summarize_main_reply(f"{first}\n\n{heading}") == preview


def test_preview_falls_back_to_complete_sentence_within_budget():
    lead = "压缩前会检查当前水位。"
    assert reply_sanitizer.summarize_main_reply(lead + "后续" * 150, limit=40) == (
        f"{lead}\n\n其余内容见完整报告。"
    )


@pytest.mark.parametrize("size", [1799, 1800, 1801, 2001])
def test_auto_archive_uses_strict_1800_character_threshold(size):
    headings = "## 一\n段落\n## 二\n段落\n## 三\n段落\n"
    body = headings + "字" * (size - len(headings))
    assert reply_sanitizer.should_archive_main_reply(body) == (size > 1800)


@pytest.mark.parametrize("has_final", [True, False])
def test_cli_chat_keeps_only_final_after_last_tool(monkeypatch, tmp_path, has_final):
    _init_env(monkeypatch, tmp_path)

    class FakeAdapter:
        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent("delta", "工具前的未标记草稿。", {"message_id": "draft"})
            yield RuntimeEvent("step", {"kind": "command", "title": "读取配置"})
            if has_final:
                yield RuntimeEvent("delta", "同一消息先发出过程评论。", {"message_id": "final", "phase": "commentary"})
                yield RuntimeEvent("delta", _RESEARCH_DRAFT, {"message_id": "final", "phase": "final_answer"})
            yield RuntimeEvent("delta", "工具之后的过程总结。", {"message_id": "progress"})
            yield RuntimeEvent("message_phase", "commentary", {"message_id": "progress"})
            if has_final:
                yield RuntimeEvent("delta", _RESEARCH_ANSWER, {"message_id": "final"})
                yield RuntimeEvent("message_phase", "final_answer", {"message_id": "final"})
                yield RuntimeEvent("delta", "另一段过程消息。", {"message_id": "late", "phase": "commentary"})
            yield RuntimeEvent("done")

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: FakeAdapter())
    events = cli_chat.stream("codex", "default", [{"role": "user", "content": "看看安装机制"}], [])
    if has_final:
        assert [ev["delta"] for ev in events if "delta" in ev] == [_RESEARCH_ANSWER.strip()]
    else:
        with pytest.raises(RuntimeFailure, match="未返回最终答复"):
            list(events)


def test_cli_chat_filters_analysis_phase_and_sanitizes_final_delta(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)

    class _FakeAdapter:
        async def stream(self, turn, cancel_event=None):
            yield RuntimeEvent("delta", "internal plan", {"message_id": "m1", "phase": "analysis"})
            yield RuntimeEvent(
                "delta",
                "非常清晰完整了！整理后直接回复用户：\n\n这是干净的对客结论。",
                {"message_id": "m2", "phase": "final_answer"},
            )
            yield RuntimeEvent("done", None, {})

    monkeypatch.setattr(cli_chat, "get_adapter", lambda provider: _FakeAdapter())
    events = list(
        cli_chat.stream(
            "codex",
            "default",
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            [],
        )
    )
    deltas = [ev["delta"] for ev in events if "delta" in ev]
    assert deltas == ["这是干净的对客结论。"]


# ---------------------------------------------------------------------------
# 2. Router/Worker prompt layering & main-chat long-reply auto-archive
# ---------------------------------------------------------------------------


def test_harness_prompt_enforces_router_worker_layering_and_purity(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    static = harness.build_static_prefix()
    routing = static.split("## Routing\n", 1)[1].split("\n## ", 1)[0]
    assert "150–250 chars for routine replies" in routing
    assert "linked Markdown report" in static
    assert "Native tools are read-only by default" in routing
    assert "immediately call `dispatch_subtask` for any code edit, repo write, build, test suite" in routing
    shared = harness.build_shared_rules(can_delegate=True)
    assert shared in static and "assigned isolated worktree" in shared

    replies = static.split("## Tools and replies\n", 1)[1].split("\n## ", 1)[0]
    assert "Never expose drafts, self-talk, or process narration" in replies
    assert "Lead with the answer" in replies
    assert "after research, mechanism checks, or feature inventories" in replies
    assert "use `present_options`, not text-only choices" in replies


@pytest.mark.parametrize("with_decision", [False, True])
def test_main_chat_long_reply_archives_to_memory_reports_and_preserves_markdown(
    monkeypatch, tmp_path, with_decision
):
    root = _init_env(monkeypatch, tmp_path, token="main-report-token")

    lead = _RESEARCH_ANSWER + "\n### 安装体验\n\n"
    tail = "\n\n|项目|结果|\n|---|---|\n|验证|通过|\n\n```txt\n完整代码\n```\n尾声"
    filler = ("安装入口随后可从菜单访问。" * 200)[:2001 - len(lead) - len(tail)]
    long_clean = lead + filler + tail
    leaked_long = _RESEARCH_DRAFT + long_clean
    assert len(long_clean) == 2001
    args = {
        "body": leaked_long, "question": "下一阶段怎么推进？",
        "options": [{"label": "先验证", "recommended": True}, {"label": "稍后处理"}],
    }
    card = None
    trace = []
    if with_decision:
        from backend.agent import decisions

        card, _ = decisions.normalize_decision(args)
        trace = [{"id": "card-call", "name": "present_options", "arguments": args, "ok": True}]

    def fake_run_turn(turn, prompt, provider, model, image=None):
        if card:
            assert delivery.deliver(turn["id"], card, long_clean)["ok"]
            yield {"decision": card}
        yield {"delta": leaked_long}
        yield {
            "finish": {
                "reply": leaked_long,
                "tool_calls": trace,
                "subtasks": [],
                "decision": card,
            }
        }

    monkeypatch.setattr(web, "offline", lambda provider: False)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "deepseek")
    monkeypatch.setattr(web.agent, "run_deepseek_turn", lambda turn, prompt: fake_run_turn(turn, prompt, "deepseek", "default"))
    monkeypatch.setattr(organizer, "submit", lambda turn: None)

    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    headers = {"Authorization": "Bearer main-report-token", "Origin": "http://localhost", "Accept": "text/event-stream"}
    res = client.post("/api/chat/send", json={"text": "帮我看看网页安装机制", "provider": "deepseek"}, headers=headers)
    assert res.status_code == 200

    done_event = None
    for line in res.text.splitlines():
        if line.startswith("data: "):
            payload = json.loads(line[6:])
            if payload.get("done"):
                done_event = payload
    assert done_event is not None
    turn = done_event["turn"]
    mid = turn["id"]

    expected_filename = f"message-{mid}-report.md"
    assert turn["report_path"] == expected_filename
    assert turn["report_chars"] == len(long_clean)
    report_file = root / "memory" / "reports" / expected_filename
    assert report_file.exists()
    assert report_file.read_text(encoding="utf8") == long_clean

    assert turn["reply"] == long_clean
    assert 0 < len(turn["reply_preview"]) <= 320
    frames = [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: ")]
    assert [frame["delta"] for frame in frames if "delta" in frame] == [turn["reply"]]
    assert turn["decision"] == card
    if card:
        assert [frame["decision"] for frame in frames if frame.get("decision") is not None] == [card]
        assert turn["tool_calls"][0]["arguments"] == {
            "question": args["question"], "options": args["options"],
        }

    # Authenticated report read API + path traversal / symlink protection
    url = f"/api/messages/{mid}/report"
    assert client.get(url).status_code == 401
    r_ok = client.get(url, headers=headers)
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["filename"] == expected_filename
    assert body["content"] == long_clean
    assert body["chars"] == len(long_clean)
    assert body["path"] == f"memory/reports/{expected_filename}"

    device_token = "neko_dev_" + "x" * 24
    report_file.write_text(f"报告：{report_file}，凭证：{device_token}\n", encoding="utf8")
    with storage.database() as db:
        db.execute("UPDATE messages SET content=? WHERE id=?", (device_token, mid))
    sanitized = client.get(url, headers=headers)
    assert sanitized.status_code == 200
    assert str(root) not in sanitized.text
    assert device_token not in sanitized.text
    assert sanitized.json()["title"] == "[已隐藏]"
    assert sanitized.json()["content"] == f"报告：memory/reports/{expected_filename}，凭证：[已隐藏]\n"

    report_file.write_bytes(b"a" * reply_sanitizer.MAX_MAIN_REPORT_BYTES)
    assert client.get(url, headers=headers).status_code == 200
    with report_file.open("ab") as report:
        report.write(b"a")
    assert client.get(url, headers=headers).status_code == 404

    for directory in (report_file.parent, report_file.parent.parent):
        moved = directory.with_name(directory.name + "-moved")
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
        assert client.get(url, headers=headers).status_code == 404
        directory.unlink()
        moved.rename(directory)

    with storage.database() as db:
        db.execute("UPDATE messages SET report_path='../secrets.json' WHERE id=?", (mid,))
    assert client.get(url, headers=headers).status_code == 404

    with storage.database() as db:
        db.execute("UPDATE messages SET report_path=? WHERE id=?", (expected_filename, mid))
    report_file.unlink()
    report_file.symlink_to(root / "memory" / "profile.md")
    assert client.get(url, headers=headers).status_code == 404


@pytest.mark.parametrize("size", [22, 1500, 1501, 1800])
def test_main_chat_reply_up_to_1800_is_sent_and_stored_without_report(monkeypatch, tmp_path, size):
    root = _init_env(monkeypatch, tmp_path, token="short-token")

    text = ("## 核对结果\n\n" + "无待办。" * size)[:size]

    def fake_short(turn, prompt):
        yield {"delta": text}
        yield {"finish": {"reply": text, "tool_calls": [], "subtasks": [], "decision": None}}

    monkeypatch.setattr(web, "offline", lambda provider: False)
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(web, "_effective_auto_provider", lambda: "deepseek")
    monkeypatch.setattr(web.agent, "run_deepseek_turn", fake_short)
    monkeypatch.setattr(organizer, "submit", lambda turn: None)

    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    res = client.post(
        "/api/chat/send",
        json={"text": "今天有什么待办", "provider": "deepseek"},
        headers={"Authorization": "Bearer short-token", "Origin": "http://localhost", "Accept": "text/event-stream"},
    )
    assert res.status_code == 200
    done_turn = [
        json.loads(ln[6:])["turn"]
        for ln in res.text.splitlines()
        if ln.startswith("data: ") and json.loads(ln[6:]).get("done")
    ][-1]
    assert done_turn["report_path"] is None
    assert "reply_preview" not in done_turn
    assert done_turn["reply"] == text
    assert [frame["delta"] for line in res.text.splitlines() if line.startswith("data: ")
            if "delta" in (frame := json.loads(line[6:]))] == [text]
    with storage.database() as db:
        stored = storage.fetch_turn(db, done_turn["id"])
    assert stored["reply"] == text and not stored["report_path"] and "reply_preview" not in stored
    assert not (root / "memory" / "reports").exists()


@pytest.mark.parametrize("with_preview", [False, True])
def test_historical_short_report_keeps_its_preview_and_download(monkeypatch, tmp_path, with_preview):
    _init_env(monkeypatch, tmp_path, token="history-token")
    reply = "结论已经确认。\n\n## 完整分析\n\n" + "后续分析内容。" * 80
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work',?,?,?,0)",
            ("历史问题", reply, "2026-12-17"),
        ).lastrowid
        path = reply_sanitizer.save_main_report(mid, reply)
        db.execute("UPDATE messages SET report_path=?, report_chars=? WHERE id=?", (path, len(reply), mid))
        if with_preview:
            row = dict(db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())
            row["reply_preview"] = "已有的预览。"
            turn = storage.hydrate_turns(db, [row])[0]
        else:
            turn = storage.fetch_turn(db, mid)
    assert turn["report_path"] == path
    assert turn["reply"] == reply
    assert turn["reply_preview"] == ("已有的预览。" if with_preview else reply_sanitizer.summarize_main_reply(reply))
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    response = client.get(f"/api/messages/{mid}/report", headers={"Authorization": "Bearer history-token"})
    assert response.status_code == 200
    assert response.json()["content"] == reply


# ---------------------------------------------------------------------------
# 3. Subtask <closeout> parsing, receipt formatting & cross-task recall
# ---------------------------------------------------------------------------


def _seed_subtask(workdir: str, title: str, prompt: str, *, status: str = "running") -> int:
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work',?,'','2026-12-17',0)",
            (prompt,),
        ).lastrowid
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode,workdir)
               VALUES(?,?,?,'codex','default','2026-12-17',?,'callback',?)""",
            (mid, title, prompt, status, workdir),
        ).lastrowid


@pytest.mark.parametrize("mode", ["callback", "inline"])
@pytest.mark.parametrize("size", [480, 1800, 1801])
def test_subtask_report_threshold_preserves_visible_markdown(monkeypatch, tmp_path, size, mode):
    root = _init_env(monkeypatch, tmp_path)
    tid = _seed_subtask(str(tmp_path), "核验结果", "列出全部结果")
    lead = "## 结论\n\n核验通过。\n\n## 结果\n\n"
    tail = "\n\n## 末尾\n\n保留全文结尾。"
    body = lead + "字" * (size - len(lead) - len(tail)) + tail
    close = "\n\n<closeout>\nstatus: done\nanswer: 核验结论已确认。\n</closeout>"
    with storage.database() as db:
        db.execute("UPDATE subtasks SET delivery_mode=? WHERE id=?", (mode, tid))
    subtasks.finish(tid, 1, "done", result=body + close)
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        reply = storage.fetch_turn(db, task["result_message_id"] if mode == "callback" else task["message_id"])
    assert task["result"] == body
    if size <= 1800:
        assert reply["reply"] == body
        assert not reply["subtask_report_path"] and not reply["report_path"] and not task["report_path"]
        assert not (root / "reports").exists()
    else:
        report = task["report_path"]
        assert report and task["report_chars"] == size
        assert reply["reply"] == "核验结论已确认。"
        if mode == "callback":
            assert reply["subtask_report_path"] == report
        assert (root / "reports" / report).read_text() == body


def test_metadata_only_closeout_retains_long_answer_under_report_threshold(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    tid = _seed_subtask(str(tmp_path), "核验结果", "列出全部结果")
    answer = "核验通过。" * 280 + "全文结尾。"
    subtasks.finish(tid, 1, "done", result=f"<closeout>\nstatus: done\nanswer: {answer}\n</closeout>")
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        turn = storage.fetch_turn(db, task["result_message_id"])
    assert turn["reply"] == answer
    assert not turn["subtask_report_path"]


def test_historical_subtask_report_under_new_limit_is_still_readable(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path, token="legacy-report-token")
    tid = _seed_subtask(str(tmp_path), "旧报告", "核验结果")
    original = "历史报告。" * 120
    subtasks.finish(tid, 1, "done", result=original)
    filename = subtasks._save_report(tid, 1, original)
    with storage.database() as db:
        mid = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (tid,)).fetchone()[0]
        db.execute("UPDATE subtasks SET report_path=?, report_chars=? WHERE id=?", (filename, len(original), tid))
        db.execute("UPDATE messages SET report_path=NULL WHERE id=?", (mid,))  # legacy fallback
        assert storage.fetch_turn(db, mid)["subtask_report_path"] == filename
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    response = client.get(f"/api/subtasks/{tid}/report", headers={"Authorization": "Bearer legacy-report-token"})
    assert response.status_code == 200
    assert response.json()["content"] == original


def test_closeout_parse_finish_persistence_receipt_and_graceful_fallback(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path, token="closeout-token")
    repo_dir = str(tmp_path / "repo-a")

    # Case A: Subtask returns a structured <closeout> block
    tid = _seed_subtask(repo_dir, "修复分页缓存", "排查并修复分页查询缓存失效问题")
    raw_output = (
        "已完成缓存键修复并补充了单元测试。\n\n"
        "<closeout>\n"
        "status: done\n"
        "did: 修复了分页查询缓存键缺少过滤条件导致串页的问题\n"
        "artifacts: backend/api/items.py, tests/test_pagination.py\n"
        "verified: pytest tests/test_pagination.py -q (12 passed)\n"
        "pitfalls: SQLite WAL 下并发写入需先 BEGIN IMMEDIATE 避免锁冲突\n"
        "next: 可在灰度环境观察 24 小时缓存命中率\n"
        "</closeout>"
    )
    subtasks.finish(tid, 1, "done", result=raw_output, meta={"duration_ms": 4200, "num_turns": 2})

    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        callback = storage.fetch_turn(db, task["result_message_id"])

    meta = json.loads(task["runner_meta"])
    assert meta["duration_ms"] == 4200
    assert meta["closeout"]["status"] == "done"
    assert "串页" in meta["closeout"]["did"]
    assert "test_pagination.py" in meta["closeout"]["verified"]
    assert "BEGIN IMMEDIATE" in meta["closeout"]["pitfalls"]
    # Visible result strips raw <closeout> XML tags
    assert "<closeout>" not in task["result"]
    assert "已完成缓存键修复" in task["result"]
    # The short callback keeps the visible body; metadata still powers the execution drawer.
    assert callback["reply"] == raw_output.split("\n\n<closeout>")[0]
    assert callback["subtask_report_path"] is None
    assert "**产物**" not in callback["reply"]
    assert "**验证**" not in callback["reply"]
    assert callback["callback_status"] == "done"
    assert callback["callback_meta"] == {
        "subtask_id": tid,
        "delivery_status": "done",
        "blocker_kind": "none",
        "closeout": {"status": "done", "risk": None},
        "task_mode": "execute",
        "sandbox": None,
        "title": "修复分页缓存",
        "executor": "codex",
        "elapsed_ms": 4200,
        "artifact_count": 2,
        "artifacts": ["backend/api/items.py", "tests/test_pagination.py"],
        "verified": ["pytest tests/test_pagination.py -q (12 passed)"],
        "verification_summary": "验证通过",
        "pending_wrapup": False,
    }
    assert "SQLite WAL" not in callback["reply"]

    # Execution API exposes closeout cleanly
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    exec_res = client.get(
        f"/api/subtasks/{tid}/execution",
        headers={"Authorization": "Bearer closeout-token"},
    )
    assert exec_res.status_code == 200
    assert exec_res.json()["closeout"]["did"] == meta["closeout"]["did"]
    assert exec_res.json()["blocker_kind"] == "none"

    # Case B: Subtask WITHOUT <closeout> degrades smoothly without error
    tid_plain = _seed_subtask(repo_dir, "普通检查", "检查配置文件")
    subtasks.finish(tid_plain, 1, "done", result="配置项核对无误。")
    with storage.database() as db:
        plain_task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid_plain,)).fetchone()
        plain_cb = db.execute("SELECT reply FROM messages WHERE id=?", (plain_task["result_message_id"],)).fetchone()[0]
    assert plain_cb == "配置项核对无误。"
    assert "closeout" not in json.loads(plain_task["runner_meta"])


def test_cross_task_experience_silent_recall_matches_workdir_and_keywords(monkeypatch, tmp_path):
    _init_env(monkeypatch, tmp_path)
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()

    def seed(workdir, title, prompt, *, sources=(), mode="execute", legacy=False):
        tid = _seed_subtask(str(workdir), title, prompt)
        if not legacy:
            with storage.database() as db:
                db.execute("UPDATE subtasks SET task_mode=?, runner_meta=? WHERE id=?", (
                    mode, json.dumps({"taint_sources": list(sources)}), tid,
                ))
        return tid

    # Seed observed local tasks in both repositories.
    t1 = seed(str(repo_a), "优化 SQLite 分页", "修复 SQLite 分页锁超时")
    subtasks.finish(
        t1,
        1,
        "done",
        result=(
            "修复完成。\n<closeout>\n"
            "status: done\n"
            "did: 为分页查询补充复合索引\n"
            "verified: pytest tests/test_db.py -q 通过\n"
            "pitfalls: SQLite 写事务必须使用 BEGIN IMMEDIATE 防止 database is locked\n"
            "</closeout>"
        ),
        provenance_observed=True,
    )

    t2 = seed(str(repo_a), "前端列表构建", "修复 Vite 打包分页组件告警")
    subtasks.finish(
        t2,
        1,
        "done",
        result=(
            "构建通过。\n<closeout>\n"
            "status: done\n"
            "did: 清理分页列表组件冗余依赖\n"
            "verified: npm run build 通过\n"
            "pitfalls: 打包前需同步更新 chat-types.ts 类型定义\n"
            "</closeout>"
        ),
        provenance_observed=True,
    )

    t_other = seed(str(repo_b), "园艺浇水计划", "整理阳台多肉植物养护日程")
    subtasks.finish(
        t_other,
        1,
        "done",
        result=(
            "整理完成。\n<closeout>\n"
            "status: done\n"
            "did: 生成冬季多肉浇水日程\n"
            "verified: 核对气温预报\n"
            "pitfalls: 低温低于 5 度需断水\n"
            "</closeout>"
        ),
        provenance_observed=True,
    )

    # Matching workdir and keywords must not recall external or unverified experience.
    for opts in ({"sources": ("native:web",)}, {"mode": "research"}, {"legacy": True}):
        tid = seed(repo_a, "SQLite 分页外部笔记", "SQLite 分页查询写事务", **opts)
        subtasks.finish(tid, 1, "done", result=(
            "<closeout>\nstatus: done\nverified: SQLite 分页查询核对完毕\n"
            "pitfalls: UNVERIFIED-EXTERNAL-NOTE\n</closeout>"
        ), provenance_observed=not opts.get("legacy"))

    # Recall for a new SQLite pagination task in repo_a
    with storage.database() as db:
        digest = closeout.recall_experience_digest(
            db,
            workdir=str(repo_a),
            query="继续优化 SQLite 分页查询并发写入",
        )
    assert "近期相关子任务经验参考" in digest
    assert "BEGIN IMMEDIATE" in digest
    assert "test_db.py" in digest
    assert "多肉" not in digest
    assert "UNVERIFIED-EXTERNAL-NOTE" not in digest
    assert len(digest) <= 520

    # Verify silent injection in create_for_message() & build_cli_prompt()
    monkeypatch.setattr(subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None))
    with storage.database() as db:
        anchor_mid = db.execute(
            "INSERT INTO messages(domain,content,reply,created_at,archived) VALUES('work','派活','','2026-12-17',0)"
        ).lastrowid
    created = subtasks.enqueue_for_message(
        message_id=anchor_mid,
        domain="work",
        title="排查 SQLite 分页锁冲突",
        prompt="检查 SQLite 分页并发写事务",
        workdir=str(repo_a),
    )
    # User-facing prompt stays clean (silent injection)
    assert "近期相关子任务经验参考" not in created["prompt"]
    # Context snapshot carries recalled experience for API runners
    with storage.database() as db:
        ctx = json.loads(
            db.execute("SELECT messages FROM subtask_context WHERE subtask_id=?", (created["id"],)).fetchone()[0]
        )
    assert "BEGIN IMMEDIATE" in ctx[0]["content"]
    assert "UNVERIFIED-EXTERNAL-NOTE" not in ctx[0]["content"]

    # CLI prompt includes both <closeout> contract and silent experience digest
    cli_prompt = runners.build_cli_prompt(
        {
            "title": created["title"],
            "prompt": created["prompt"],
            "_experience_digest": digest,
        },
        ctx,
    )
    assert "<closeout>" in cli_prompt
    assert "BEGIN IMMEDIATE" in cli_prompt


def test_available_routes_decouples_hardcoded_internal_agy_models(monkeypatch):
    monkeypatch.setattr(config, "AGY_BIN", "/usr/bin/agy")
    monkeypatch.setattr(runners.agy_catalog, "_discovery", lambda binary: ((), None))
    monkeypatch.setattr(config, "AGY_DEFAULT_MODEL", "default")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.delenv("AGY_MODELS", raising=False)
    monkeypatch.setattr(config, "read_toml_config", lambda: {})

    routes = runners.available_routes()
    assert routes["agy"] == ["default"]

    monkeypatch.setenv("AGY_MODELS", "custom-a, custom-b")
    routes_env = runners.available_routes()
    assert routes_env["agy"] == ["default", "custom-a", "custom-b"]


@pytest.mark.parametrize("fields", ["", "risk: 后续分析记录\n", "pitfalls: 建议改进缓存\n"])
def test_failed_callback_keeps_runtime_error_alongside_result(monkeypatch, tmp_path, fields):
    _init_env(monkeypatch, tmp_path)
    monkeypatch.setattr(subtask_review, "submit", lambda *args, **kwargs: None)
    tid = _seed_subtask(str(tmp_path), "生成索引", "写入索引")
    output = "已生成索引草稿。"
    error = "写入索引时磁盘空间不足"
    text = (f"{output}\n<closeout>\nstatus: failed\nanswer: {output}\n{fields}</closeout>"
            if fields else output)
    subtasks.finish(tid, 1, "failed", result=text, error=error, auto_fallback=False)
    task = subtasks.detail(tid)
    assert task["error"] == error and task["result"] == output
    with storage.database() as db:
        turn = storage.fetch_turn(db, task["result_message_id"])
    assert turn["callback_status"] == "failed"
    assert output in turn["reply"]
    assert f"> **失败**：{error}" in turn["reply"]
    assert "建议改进缓存" not in turn["reply"] and "后续分析记录" not in turn["reply"]


def test_failure_notice_uses_only_a_blocker_not_pitfalls_when_error_is_missing():
    data = {"status": "failed", "pitfalls": "建议改进缓存"}
    assert closeout.delivery_risk(data, task_status="failed") == ""
    assert closeout.delivery_notice(data, "", task_status="failed") == "> **失败**"
    data["risk"] = "写入索引需要授权"
    assert closeout.delivery_notice(data, "", task_status="failed") == "> **失败**：写入索引需要授权"


@pytest.mark.parametrize("field, note", [
    ("pitfalls", "部署权限不足时无法发布，应先检查角色"),
    ("next", "如果全量测试失败，回查历史数据"),
    ("risk", "结项后由独立进程重启并核验"),
    ("risk", "后续若无法部署，请核查权限"),
    ("risk", "基线 pytest 4 failed，修复后全量通过"),
    ("risk", "测试失败时可查看日志"),
])
def test_done_callback_does_not_turn_advisory_notes_into_blockers(monkeypatch, tmp_path, field, note):
    _init_env(monkeypatch, tmp_path)
    monkeypatch.setattr(subtask_review, "submit", lambda *args, **kwargs: None)
    tid = _seed_subtask(str(tmp_path), "生成索引", "写入索引")
    subtasks.finish(tid, 1, "done", result=(
        "索引已写入。\n<closeout>\nstatus: done\nblocker_kind: none\n"
        f"verified: pytest 12 passed\n{field}: {note}\n</closeout>"
    ), meta={"exit_code": 0})
    task = subtasks.detail(tid)
    assert subtasks.delivery_status(task) == "done"
    with storage.database() as db:
        turn = storage.fetch_turn(db, task["result_message_id"])
    assert turn["callback_status"] == "done" and turn["reply"] == "索引已写入。"
    assert not turn.get("decision")


@pytest.mark.parametrize("note", [
    "只读沙箱 /tmp 不可写，无法启动 pytest",
    "pytest 因只读沙箱 /tmp 不可写受限未执行",
    "pytest failed to start: EROFS",
    "pytest: FileNotFoundError: No usable temporary directory found",
])
def test_readonly_pytest_skip_is_not_a_verification_failure_or_delivery_risk(note):
    assert not closeout.verification_failed({"verified": note}, sandbox="read-only")
    for field in ("risk", "verified", "pitfalls"):
        assert closeout.delivery_risk({field: note}, sandbox="read-only") == ""
    assert closeout.delivery_risk({"risk": note}, sandbox="workspace-write") == note


@pytest.mark.parametrize("failure", [
    "pytest 9 failed", "AssertionError", "ruff 检查失败", "ruff I001", "；构建失败", "；AssertionError", "；ruff I001",
])
def test_readonly_pytest_skip_does_not_mask_real_failure(failure):
    note = f"只读沙箱 /tmp 不可写，无法启动 pytest，另有{failure}"
    assert closeout.verification_failed({"verified": note}, sandbox="read-only")
    assert failure.strip("；") in closeout.delivery_risk({"verified": note}, sandbox="read-only")


@pytest.mark.parametrize("fields", [
    {"verified": "基线双文件复现 4 failed；修复后定向检查通过；全量 pytest -q 2408 passed、3 skipped、0 failed"},
    {"verified": "baseline repro: 4 failed; full pytest: 2408 passed, 0 failed"},
    {"verified": "baseline pytest: 4 failed. Retest: 12 passed"},
    {"verified": "单测先失败后通过；pytest failed -> passed"},
    {"verified": "验证失败门禁通过；测试报错回滚断言通过；ruff 通过"},
    {"verified": "verification failed gate passed; build failed rollback path passed"},
    {"pitfalls": "WebKit 缺少系统库，未能启动"},
])
def test_terminal_verification_does_not_report_historical_or_incidental_failure(fields):
    data = {"status": "done", **fields}
    assert not closeout.verification_failed(data)
    assert closeout.delivery_risk(data) == ""


@pytest.mark.parametrize("fields, risk", [
    ({"verified": "ruff 通过；pytest 2403 passed、4 failed"}, "pytest 2403 passed、4 failed"),
    ({"verified": "pytest failed"}, "pytest failed"),
    ({"verified": "基线 4 failed；全量 0 failed；ruff failed"}, "ruff failed"),
    ({"verified": "pytest failed；ruff passed"}, "pytest failed"),
    ({"verified": "pytest failed; full pytest not passed"}, "pytest failed"),
    ({"verified": "pytest failed, 4 failed；integration 0 failed；build failed"}, "build failed"),
    ({"risk": "验证未通过：索引结果不一致", "verified": "单测通过"}, "验证未通过：索引结果不一致"),
    ({"risk": "pytest: 4 failed"}, "pytest: 4 failed"),
])
def test_terminal_verification_keeps_unresolved_and_explicit_failures(fields, risk):
    data = {"status": "done", **fields}
    assert closeout.verification_failed(data)
    assert closeout.delivery_risk(data) == risk


def test_repaired_closeout_resets_risk_without_losing_chronological_evidence():
    failure = {"status": "blocked", "blocker_kind": "code", "risk": "单测失败", "verified": "pytest failed"}
    repair = {"status": "done", "blocker_kind": "none", "verified": "pytest 2408 passed, 0 failed"}
    turns = [closeout.format_closeout_block(data) for data in (failure, repair)]
    merged, _ = closeout.extract_closeout(runners._aggregate_turn_outputs(turns))
    assert "risk" not in merged
    assert merged["verified"] == "pytest failed；pytest 2408 passed, 0 failed"
    assert subtasks.delivery_status({"status": "done", "task_mode": "execute"}, data=merged) == "done"
    assert not closeout.verification_failed(merged)
    assert closeout.verification_failed(closeout.merge_closeouts([failure, repair, failure]))
