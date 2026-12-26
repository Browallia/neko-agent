import json
import subprocess

import pytest
from fastapi import HTTPException

from backend.agent.tool_schemas import tool_output_policy
from backend.agent.tools import execute_tool
from backend.core import storage
from backend.knowledge import wiki, wiki_engine


def detail(pid, **kwargs):
    ok, payload, _, _ = execute_tool("read_wiki", {"page_id": pid, **kwargs}, {})
    assert ok, payload
    return payload["result"]


def test_outline_skip_code_fences_and_keep_full_read_hint(memory_trust_home):
    body = "导语\n### 部署清单\n先核对[环境](local.md)与迁移。\n\n```py\n# 不是标题\n```\n~~~\n## 也不是标题\n~~~\n#### 回滚步骤\n联系值班工程师。"
    result = wiki.compile_page(
        wiki.Compile(space_slug="work", title="部署规范", conclusions=body)
    )
    pid = result["id"]
    outline = detail(pid, level="outline")
    # The Wiki compiler can normalize headings; offsets refer to the returned full body.
    full = detail(pid)
    headings = outline["outline"]
    assert [h["heading"] for h in headings] == ["部署清单", "回滚步骤"]
    for heading in headings:
        assert full["conclusions"][heading["char_offset"] :].startswith(
            "#" * heading["level"] + " "
        )
        assert len(heading["preview"]) <= 60
    assert headings[0]["preview"] == "先核对环境与迁移。"
    assert "conclusions" not in outline and "timeline" not in outline
    assert (
        outline["body_truncated"]
        and outline["timeline_omitted"]
        and not outline["complete"]
    )
    assert outline["read_full_hint"]["level"] == "full"
    assert (
        tool_output_policy("read_wiki", {"page_id": pid, "level": "outline"})
        == "compact"
    )
    assert (
        tool_output_policy("read_wiki", {"page_id": pid, "level": "trace"}) == "exact"
    )
    assert not execute_tool("read_wiki", {"level": "outline", "query": "部署"}, {})[0]


def test_trace_returns_only_redacted_user_words(memory_trust_home):
    record = wiki.compile_page(
        wiki.Compile(space_slug="work", title="部署规范", conclusions="一个结论")
    )
    pid = record["id"]
    with storage.database() as db:
        mid = db.execute(
            """INSERT INTO messages(content,reply,created_at,archived) VALUES(?, '助手正文不能出现在摘录', '2026-12-01', 0)""",
            ("我先备份再执行。 token=sk-123456789012345678901234567890",),
        ).lastrowid
        fake = db.execute("""INSERT INTO messages(content,reply,created_at,archived,system_record)
                            VALUES('伪造用户原话','系统报告','2026-12-01',0,1)""").lastrowid
        db.execute(
            "UPDATE wiki_pages SET sources_json=?,raw_refs_json=? WHERE id=?",
            (
                json.dumps(
                    [
                        {"message_id": mid, "path": "memory/raw/evidence.md"},
                        {"message_id": fake},
                    ]
                ),
                json.dumps(["evidence.md"]),
                pid,
            ),
        )
    trace = detail(pid, level="trace")
    source, system = trace["sources"]
    assert source["created_at"] == "2026-12-01" and source["user_excerpt"].startswith(
        "我先备份再执行"
    )
    assert "1234567890" not in str(trace) and "助手正文" not in str(trace)
    assert "user_excerpt" not in system and "伪造用户原话" not in str(trace)
    assert (
        trace["raw_refs"] == ["evidence.md"]
        and "conclusions" not in trace
        and not trace["complete"]
    )


@pytest.fixture
def history(memory_trust_home, monkeypatch):
    repo = wiki_engine.WikiGitRepo()
    if not repo.available:
        pytest.skip("Git not installed")
    for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, "2026-12-01T12:00:00+00:00")
    record = wiki.compile_page(
        wiki.Compile(
            space_slug="work", title="部署规范", conclusions="### 旧版\n旧正文"
        )
    )
    old = repo.snapshots()[0]["sha"]
    for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, "2026-12-03T12:00:00+00:00")
    wiki.edit_page(record["id"], wiki.Edit(conclusions="新版正文"))
    return repo, record["id"], old


def test_as_of_read_is_readonly_and_missing_is_structured(history):
    repo, pid, old = history
    state = repo._run("status", "--porcelain").stdout
    with storage.database() as db:
        rows = list(db.execute("SELECT * FROM wiki_pages"))
    for version in (old, "2026-12-01", "2026-12-02T15:00:00Z"):
        historical = wiki.read_page(pid, version)
        assert historical["found"] and historical["historical"]
        assert historical["conclusions"] == "### 旧版\n旧正文"
        assert historical["snapshot_sha"].startswith(old)
        assert historical["diff_from_current"]["body_char_delta"] > 0
    preview = detail(pid, as_of=old, max_chars=2)
    assert preview["body_truncated"] and preview["read_full_hint"]["as_of"].startswith(
        old
    )
    assert wiki.read_page(pid, "2000-01-01")["reason"] == "no_snapshot_before"
    assert wiki.read_page(pid, "2000-01-01")["earliest_snapshot_date"]
    assert wiki.read_page(pid, "f" * 40)["reason"] == "snapshot_not_found"
    with pytest.raises(HTTPException) as error:
        wiki.read_page(pid, "--all")
    assert error.value.status_code == 400
    with storage.database() as db:
        assert rows == list(db.execute("SELECT * FROM wiki_pages"))
    assert repo._run("status", "--porcelain").stdout == state
    assert wiki.read_page_history(pid)["snapshots"][-1]["sha"] == old


def test_as_of_finds_renamed_and_deleted_page_by_frontmatter_id(history):
    repo, pid, old = history
    current = wiki.read_page(pid)
    previous_path = wiki.path(current)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE wiki_pages SET slug=? WHERE id=?", ("renamed", pid))
        previous_path.unlink()
        wiki.export(db, "rename")
    assert wiki.read_page(pid, old)["slug"] == current["slug"]
    wiki.remove_page(pid)
    assert wiki.read_page(pid, old)["id"] == pid


@pytest.mark.parametrize("failing_command", ["grep", "show"])
def test_historical_path_retries_after_transient_git_failure(
    history, monkeypatch, failing_command
):
    repo, pid, old = history
    sha = repo.resolve_commit_as_of(old)["sha"]
    original = wiki_engine.WikiGitRepo._run
    failed, greps = False, 0

    def run(self, *args):
        nonlocal failed, greps
        greps += args[0] == "grep"
        if not failed and args[0] == failing_command:
            failed = True
            return subprocess.CompletedProcess(args, 128, "", "temporary Git failure")
        return original(self, *args)

    monkeypatch.setattr(wiki_engine.WikiGitRepo, "_run", run)
    assert repo.read_page_at_commit(sha, page_id=pid) is None
    assert repo.read_page_at_commit(sha, page_id=pid)["id"] == pid
    assert repo.read_page_at_commit(sha, page_id=pid)["id"] == pid
    assert greps == 2  # The transient miss was retried; only the hit was cached.


def test_restore_one_page_leaves_other_rows_unchanged(history):
    repo, pid, old = history
    other_id = wiki.compile_page(
        wiki.Compile(space_slug="work", title="非关联专页", conclusions="不应改变")
    )["id"]
    other = wiki.read_page(other_id)
    before = repo.snapshots()[0]["sha"]
    restored = wiki.restore_page(pid, wiki.RollbackBody(sha=old))
    assert restored["conclusions"] == "### 旧版\n旧正文"
    assert restored["timeline"][-1]["delta"] == "恢复专页历史版本"
    assert wiki.read_page(other_id) == other
    assert wiki.read_page(pid, before)["conclusions"] == "新版正文"
    assert repo._run("status", "--porcelain").stdout == ""
