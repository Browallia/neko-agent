import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import config, storage
from backend.runtime import aux_llm, closeout, runners, subtask_review, subtasks
from backend.runtime.adapters.base import RuntimeTurn
from backend.runtime.adapters.claude import ClaudeBareAdapter
from backend.runtime.adapters.codex import CodexAppServerAdapter


def test_codex_sandbox_default_and_explicit_overrides():
    script = "from backend.core.config import CODEX_SANDBOX; print(CODEX_SANDBOX)"
    for value, expected in (
        (None, "danger-full-access"),
        ("read-only", "read-only"),
        ("workspace-write", "workspace-write"),
        ("danger-full-access", "danger-full-access"),
    ):
        env = os.environ.copy()
        if value is None:
            env.pop("CODEX_SANDBOX", None)
        else:
            env["CODEX_SANDBOX"] = value
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True,
            text=True, check=True,
        )
        assert result.stdout.strip() == expected


def test_native_tool_permissions_keep_main_chat_separate(monkeypatch):
    adapter = ClaudeBareAdapter()
    def args(native, sandbox, *, auxiliary=False):
        return adapter._permission_args(
            RuntimeTurn(
                messages=[],
                allow_native_tools=native,
                sandbox=sandbox,
                auxiliary=auxiliary,
            )
        )

    main_claude = args(False, "danger-full-access")
    assert "--tools" in main_claude
    tools_val = main_claude[main_claude.index("--tools") + 1]
    assert "WebSearch" in tools_val and "WebFetch" in tools_val
    assert "--disallowedTools" in main_claude
    disallowed = main_claude[main_claude.index("--disallowedTools") + 1]
    for dangerous in ("Bash", "Edit", "Write"):
        assert dangerous in disallowed
    assert args(False, "danger-full-access", auxiliary=True) == ["--tools", ""]
    assert args(True, "danger-full-access") == ["--permission-mode", "bypassPermissions"]
    assert args(True, "read-only") == ["--tools", "Read,Glob,Grep", "--permission-mode", "dontAsk"]
    assert args(True, "workspace-write") == ["--permission-mode", "acceptEdits"]

    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    codex = CodexAppServerAdapter()
    subtask_cmd = codex._command(allow_native_tools=True)
    assert "shell_tool" not in subtask_cmd
    assert 'web_search="disabled"' not in subtask_cmd
    main_cmd = codex._command(allow_native_tools=False)
    assert "shell_tool" in main_cmd
    assert 'web_search="disabled"' not in main_cmd
    aux_cmd = codex._command(allow_native_tools=False, auxiliary=True)
    assert "shell_tool" in aux_cmd
    assert 'web_search="disabled"' in aux_cmd


def _task():
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(domain,content,reply,created_at,archived)
               VALUES('daily','调研','','2026-01-01',0)"""
        ).lastrowid
        return db.execute(
            """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,
               created_at,status,delivery_mode) VALUES(?, '测试调研', '调研', 'codex',
               'default', '2026-01-01', 'running', 'callback')""",
            (mid,),
        ).lastrowid


def test_long_report_summary_authenticated_read_and_safe_path(monkeypatch, tmp_path):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    monkeypatch.setattr(web, "TOKEN", "report-test-token")
    storage.init()
    storage.init()
    tid = _task()
    full = "## 核心结论摘要\n\n- 第一条明确结论\n- 第二条明确结论\n\n## 详细正文\n\n" + "研究依据与讨论。" * 240
    subtasks.finish(tid, 1, "done", result=full)
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        callback = db.execute("SELECT * FROM messages WHERE id=?", (task["result_message_id"],)).fetchone()
        turn = storage.fetch_turn(db, callback["id"])
    assert task["result"] == full
    assert task["report_chars"] == len(full)
    assert task["report_path"].startswith(f"subtask-{tid}-attempt-1-")
    assert (root / "reports" / task["report_path"]).read_text() == full
    assert "第一条明确结论" in callback["reply"]
    assert "研究依据与讨论" not in callback["reply"]
    assert len(callback["reply"]) < 500
    assert turn["subtask_report_path"] == task["report_path"]
    client = TestClient(web.app, base_url="http://localhost", client=("127.0.0.1", 12345))
    url = f"/api/subtasks/{tid}/report"
    assert client.get(url).status_code == 401
    response = client.get(url, headers={"Authorization": "Bearer report-test-token"})
    assert response.status_code == 200
    assert response.json()["content"] == full
    assert response.json()["chars"] == len(full)
    with storage.database() as db:
        db.execute("UPDATE subtasks SET report_path='../secrets.json' WHERE id=?", (tid,))
    assert client.get(url, headers={"Authorization": "Bearer report-test-token"}).status_code == 404
    with storage.database() as db:
        db.execute("UPDATE subtasks SET report_path=? WHERE id=?", (task["report_path"], tid))
    (root / "reports" / task["report_path"]).unlink()
    (root / "reports" / task["report_path"]).symlink_to(root / "secrets.json")
    assert client.get(url, headers={"Authorization": "Bearer report-test-token"}).status_code == 404


def test_short_reply_keeps_inline_result(monkeypatch, tmp_path):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    storage.init()
    tid = _task()
    subtasks.finish(tid, 1, "done", result="简短结论。")
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        reply = db.execute("SELECT reply FROM messages WHERE id=?", (task["result_message_id"],)).fetchone()[0]
    assert task["report_path"] is None
    assert reply == "简短结论。"
    assert not (root / "reports").exists()


def test_medium_result_keeps_full_details_in_callback(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    storage.init()
    tid = _task()
    answer = "推荐按批次迁移，抽样核对 42 条记录。"
    report = f"## 结论\n\n{answer}\n\n## 核验明细\n\n" + "每个阶段都记录结果和证据。\n" * 40
    subtasks.finish(tid, 1, "done", result=report)
    with storage.database() as db:
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        reply = storage.fetch_turn(db, task["result_message_id"])["reply"]
    assert reply == report.strip()
    assert not task["report_path"]
    assert not (tmp_path / "reports").exists()


@pytest.fixture
def delivery_root(monkeypatch, tmp_path, init_test_db):
    root = tmp_path / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    init_test_db()
    return root


@pytest.mark.parametrize("review_result", [None, "已完成调研。", "临时目录尚未删除。"])
def test_research_report_delivers_real_conclusions_with_or_without_review(
    delivery_root, monkeypatch, review_result,
):
    tid = _task()
    findings = (
        "1. 源码 100% 实锤：插件系统不是 Skill 形式，仅支持 `service`/`provider`/`bridge` 三类插件。\n"
        "2. Plugin 与 Skill 完全隔离。\n"
        "3. 加载链路为声明式清单 + 宿主机调度。"
    )
    report = (
        "## 调研背景\n\n" + "以下为调研范围及方式。" * 20
        + "\n\n```md\n## 摘要\n伪造的代码示例结论。\n```"
        + f"\n\n## 一、核心结论\n\n{findings}\n\n## 详细正文\n\n"
        + "路径、依据与讨论。" * 165
    )
    subtasks.finish(
        tid, 1, "done",
        result=report + (
            "\n\n<closeout>\nstatus: done\nanswer: 已完成调研，核清了机制。\n"
            "did: 克隆源码完成了核验，实锤了插件与 Skill 的关系。\n"
            "pitfalls: 临时克隆目录 `/tmp/plugin-src` 未删\n</closeout>"
        ),
    )
    task = subtasks.detail(tid)
    assert (delivery_root / "reports" / task["report_path"]).read_text() == report
    cb_mid = task["result_message_id"]
    with storage.database() as db:
        reply = storage.fetch_turn(db, cb_mid)["reply"]
    assert reply == findings
    assert "待核实" not in reply
    assert "/tmp/plugin-src" not in reply

    monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])

    def review(messages, **kwargs):
        assert "service`/`provider`/`bridge" in messages[1]["content"]
        if review_result is None:
            raise TimeoutError
        return {"reply": review_result}

    monkeypatch.setattr(aux_llm, "complete", review)
    subtask_review.review_subtask(tid, cb_mid)
    with storage.database() as db:
        assert storage.fetch_turn(db, cb_mid)["reply"] == findings


@pytest.mark.parametrize("status, has_report, risk, warning", [
    ("done", False, "", ""),
    ("done", True, "", ""),
    ("done", True, "pytest 未通过，缓存隔离尚未得到验证。", "交付风险"),
    ("partial", True, "缺少集成环境，缓存隔离尚未得到验证。", "部分完成"),
    ("blocked", True, "缺少集成环境，缓存隔离尚未得到验证。", "受阻"),
])
def test_code_delivery_prefers_takeaways_and_shows_only_material_risks(
    delivery_root, status, has_report, risk, warning,
):
    tid = _task()
    report = "## 结论\n\n缓存键已更新。"
    if has_report:
        report += "\n\n## 详细正文\n\n" + "修改说明与测试过程。" * 200
    subtasks.finish(
        tid, 1, "done", result=report + (
            f"\n\n<closeout>\nstatus: {status}\n"
            "takeaways:\n- 缓存键包含租户 ID，隔离各租户的分页数据。\n"
            "- 分页过滤条件也纳入缓存键。\n"
            "did: 完成修复\n"
            "verified: ruff check 通过\n"
            "pitfalls: 临时目录保留；pytest 弃用提示；未在真机实测\n"
            f"risk: {risk}\n"
            "</closeout>"
        ),
    )
    with storage.database() as db:
        task = subtasks.detail(tid)
        turn = storage.fetch_turn(db, task["result_message_id"])
        reply = turn["reply"]
    assert bool(task["report_path"]) is has_report
    if has_report:
        assert "缓存键包含租户 ID，隔离各租户的分页数据。" in reply
        assert "\n- 分页过滤条件也纳入缓存键。" in reply
        assert "缓存键已更新" not in reply
    else:
        assert reply == report
    assert all(note not in reply for note in ("待核实", "临时目录", "弃用提示", "真机"))
    assert "ruff check 通过" not in reply
    assert turn["callback_meta"]["verified"] == ["ruff check 通过"]
    if warning:
        assert f"**{warning}**：{risk.rstrip('。')}" in reply
    else:
        assert "交付风险" not in reply
    assert turn["callback_status"] == ("partial" if status == "done" and warning else status)
    assert not turn["callback_meta"]["pending_wrapup"]


def test_summary_preserves_nested_subheadings_and_answer_bullets():
    report = (
        "## 核心结论\n\n"
        "### 1. 插件形态\n"
        "插件不是 Skill 形式，仅支持 `service`/`provider`/`bridge` 三类。\n\n"
        "### 2. 隔离边界\n"
        "Plugin 与 Skill 完全隔离，互不共享注册表。\n\n"
        "## 详细分析\n\n" + "长篇源码走查内容。" * 120
    )
    summary = closeout.summarize_report(report)
    assert "service`/`provider`/`bridge" in summary
    assert "Plugin 与 Skill 完全隔离" in summary
    assert "长篇源码走查内容" not in summary

    parsed, _ = closeout.extract_closeout(
        "<closeout>\nstatus: done\nanswer:\n"
        "- 结论：插件不是 Skill，仅支持三类接口。\n"
        "- 验证：已通过源码全链路核对。\n"
        "did: 完成源码调研\n</closeout>"
    )
    assert parsed is not None
    assert "- 结论：插件不是 Skill，仅支持三类接口。" in parsed["answer"]
    assert "- 验证：已通过源码全链路核对。" in parsed["answer"]
    assert parsed["did"] == "完成源码调研"


def test_process_only_detection_distinguishes_shells_from_real_findings():
    for shell in (
        "已完成调研",
        "已完成调研，核清了机制。",
        "克隆源码完成了核验，实锤了插件与 Skill 的关系。",
        "通过阅读源码完成了架构分析并输出完整报告。",
        "已完成排查，定位了根因，详见完整报告。",
        "完成修复",
        "已验收。",
        "Completed the investigation and wrote the report.",
    ):
        assert closeout.is_process_only(shell), f"expected process-only: {shell}"

    for substantive in (
        "修复了分页查询缓存键缺少过滤条件导致串页的问题",
        "确认了分页缓存键缺少租户 ID 导致跨租户串页的问题",
        "1. 插件不是 Skill 形式，仅支持 `service`/`provider`/`bridge`。",
        "缓存键包含租户 ID，隔离各租户的分页数据。",
        "已核对全部交付文件。",
    ):
        assert not closeout.is_process_only(substantive), f"expected substantive: {substantive}"


def test_review_upgrades_generic_report_fallback_only_with_substantive_summary(
    delivery_root, monkeypatch,
):
    tid = _task()
    code_only_report = "```python\n" + "x = 1\n" * 320 + "```"
    subtasks.finish(
        tid, 1, "done",
        result=code_only_report + "\n\n<closeout>\nstatus: done\ndid: 完成代码梳理\n</closeout>",
    )
    task = subtasks.detail(tid)
    cb_mid = task["result_message_id"]
    with storage.database() as db:
        assert storage.fetch_turn(db, cb_mid)["reply"] == "子任务已结项，详细结果见完整报告。"

    storage.set_settings({"post_subtask_review": "always"})
    monkeypatch.setattr(aux_llm, "routes", lambda: ["test"])
    monkeypatch.setattr(
        aux_llm, "complete",
        lambda *a, **kw: {"reply": "脚本将重试上限从 3 次改为 5 次，并在超时后释放文件锁。"},
    )
    subtask_review.review_subtask(tid, cb_mid)
    with storage.database() as db:
        assert storage.fetch_turn(db, cb_mid)["reply"] == "脚本将重试上限从 3 次改为 5 次，并在超时后释放文件锁。"


def test_overlong_explicit_summary_trims_at_complete_item_boundary_without_ellipsis():
    items = [
        f"- 第 {i} 条超长核心结论：" + ("针对系统吞吐、延迟分布、缓存命中与降级策略进行了完整压测与归因分析，确认边界条件下表现稳定。" * 2)
        for i in range(1, 20)
    ]
    summary_body = "\n".join(items)
    assert len(summary_body) > 550
    full = f"## 执行摘要\n\n{summary_body}\n\n## 详细正文\n\n正文补充。"
    result = closeout.summarize_report(full)
    assert 250 <= len(result) <= 550
    assert "…" not in result
    assert result.endswith("。")
    assert 3 <= len(result.splitlines()) <= 5
    for line in result.splitlines():
        assert line in items


def test_fallback_summary_trims_at_complete_sentence_and_item_boundaries():
    # Sentence boundary fallback (no explicit summary heading, single long paragraph)
    sentences = [
        f"第 {i} 句分析结论说明了当前调度队列在并发高峰期的资源占用情况与优化空间。"
        for i in range(1, 35)
    ]
    prose = "## 调研记录\n\n" + "".join(sentences)
    prose_summary = closeout.summarize_report(prose)
    assert len(prose_summary) <= 550
    assert prose_summary.endswith("。")
    assert "…" not in prose_summary
    assert prose_summary in "".join(sentences)

    # List item boundary fallback (no explicit summary heading, bullet list)
    bullets = [
        f"- 要点 {i}：检查了接口鉴权、文件权限、重试退避以及异常恢复路径，确认全部符合预期标准。"
        for i in range(1, 25)
    ]
    bullet_report = "## 排查清单\n\n" + "\n".join(bullets)
    bullet_summary = closeout.summarize_report(bullet_report)
    assert len(bullet_summary) <= 550
    assert "…" not in bullet_summary
    for line in bullet_summary.splitlines():
        assert line in bullets


def test_build_cli_prompt_guides_harness_summary_format():
    prompt = runners.build_cli_prompt({"title": "架构审查", "prompt": "请审查调度器"}, [])
    assert "## Executive summary" in prompt
    assert "300–600 characters" in prompt
    assert "## Details" in prompt and "Localize headings" in prompt
    assert "Reply in natural Simplified Chinese" in prompt


def test_closeout_round_trips_multiline_markdown_and_hides_receipt_details():
    answer = (
        "缓存错读已修复。\n\n"
        "- **隔离**：缓存键纳入租户 ID。\n"
        "  - 旧键会在过期后释放。\n"
        "- **查询**：分页条件参与缓存计算。\n\n"
        "```text\nstatus: cache-hit\n```"
    )
    data = {
        "status": "done", "answer": answer, "artifacts": "cache.py；tests/test_cache.py",
        "verified": "pytest 12 passed",
    }
    merged = closeout.merge_closeouts([data])
    parsed, visible = closeout.extract_closeout("详细正文\n\n" + closeout.format_closeout_block(merged))
    assert parsed == merged
    assert parsed["blocker_kind"] == "none"
    assert visible == "详细正文"
    assert closeout.format_closeout_receipt(parsed) == answer
    full = closeout.format_closeout_receipt(parsed, has_report=True, full=True)
    assert answer in full
    assert "**产物**：cache.py；tests/test_cache.py" in full
    assert "**验证**：pytest 12 passed" in full


def test_legacy_long_answer_splits_only_between_complete_sentences():
    sentences = [f"第 {i} 项结果显示缓存键按租户与分页拆分，读写路径已用回归测试核验通过。" for i in range(10)]
    answer = "".join(sentences)
    reply = closeout.format_closeout_receipt({"status": "done", "answer": answer})
    assert "\n\n" in reply
    assert reply.replace("\n", "") == answer


@pytest.mark.parametrize("answer", [
    "代码已交付。\n\n- **待办**：任务退出后由独立进程完成重启与核验。",
    "代码已交付。\n\n- 任务退出后由独立进程完成重启和核验。",
])
def test_closeout_deduplicates_background_wrapup_risk(answer):
    data = {"status": "partial", "answer": answer, "risk": "任务退出后由独立进程完成重启与核验。"}
    assert closeout.has_async_wrapup(data)
    assert closeout.format_closeout_receipt(data) == answer
    assert "> **待收尾**：" in closeout.format_closeout_receipt({**data, "answer": "代码已交付。"})
    material = {**data, "risk": "缺少集成环境，尚未交付验证报告。"}
    assert not closeout.has_async_wrapup(material)
    assert "> **部分完成**：" in closeout.format_closeout_receipt(material)


def test_callback_status_and_details_survive_retry(delivery_root):
    tid = _task()
    subtasks.finish(tid, 1, "done", result=(
        "<closeout>\nstatus: partial\nanswer: 配置已更新。\n"
        "risk: 任务退出后由独立进程完成重启与核验。\n"
        "artifacts: config.py\nverified: pytest 通过\n</closeout>"
    ), meta={"duration_ms": 1200})
    old_mid = subtasks.detail(tid)["result_message_id"]
    with storage.database() as db:
        initial = storage.fetch_turn(db, old_mid)
        task = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
        subtasks._queue_retry(db, task, "claude", "default")
    subtasks.claim()
    subtasks.finish(tid, 2, "failed", error="等待授权", auto_fallback=False)
    with storage.database() as db:
        old = storage.fetch_turn(db, old_mid)
        new = storage.fetch_turn(db, subtasks.detail(tid)["result_message_id"])

    assert old["callback_status"] == initial["callback_status"] == "partial"
    assert old["callback_meta"] == initial["callback_meta"]
    assert old["callback_meta"]["pending_wrapup"]
    assert old["callback_meta"]["artifacts"] == ["config.py"]
    assert old["callback_meta"]["executor"] == "codex"
    assert new["callback_status"] == "waiting_auth"
    assert new["callback_meta"]["executor"] == "claude"
    assert not new["callback_meta"]["artifacts"]


@pytest.mark.parametrize('markup', ['**{}**', '`{}`', '[{}](https://example.org)'])
def test_bounded_receipt_keeps_whole_markup_and_risk(markup):
    lead = 'The read-only check finished.'
    answer = lead + '\n\n' + markup.format('word' * 64)
    risk = 'Verification failed on the remaining items.'
    reply = closeout.format_closeout_receipt({'answer':answer,'risk':risk,'status':'partial'}, has_report=True)
    assert reply == f'{lead}\n\n> **部分完成**：{risk.rstrip(".")}' or reply == f'{lead}\n\n> **部分完成**：{risk}'
    assert len(reply) <= 320
    only_notice = closeout.format_closeout_receipt({'answer':markup.format('x'*295),'risk':risk,'status':'partial'}, has_report=True)
    assert only_notice.startswith('> **部分完成**：') and len(only_notice) <= 320


def test_report_did_prefix_and_inserted_paragraphs_fit_budget():
    did = 'Verified the configuration. ' + '**' + 'x'*286 + '**'
    reply = closeout.format_closeout_receipt({'did': did}, has_report=True)
    assert reply == '**结论**：Verified the configuration.'
    answer = ('x'*98 + '。') * 3 + 'y'*22
    assert len(answer) <= 320 < len(closeout._space_long_answer(answer))
    assert closeout.format_closeout_receipt({'answer':answer}, has_report=True) == answer
