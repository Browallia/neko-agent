"""Integration of dispatch, real Git worktrees, resume, and the public cards."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend.agent import agent
from backend.core import config, storage
from backend.runtime import resource_locks, subtask_review, subtask_workspaces, subtasks


def git(path, *args):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgSign=false",
            *args,
        ],
        cwd=path,
        text=True,
    ).strip()


@pytest.fixture
def project(tmp_path, monkeypatch, init_test_db):
    root = tmp_path.resolve() / "agent"
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")
    init_test_db()
    monkeypatch.setattr(
        subtasks, "resolve_route", lambda *a, **kw: ("codex", "default", None)
    )
    monkeypatch.setattr(subtasks, "_classify_terminal", lambda *a, **kw: None)
    monkeypatch.setattr(subtask_review, "submit", lambda *a, **kw: None)
    repo = root.parent / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "app").write_text("base")
    git(repo, "add", "app")
    git(repo, "commit", "-m", "initial")
    calls = []

    async def run(task, messages, *args, **kwargs):
        path = Path(task["workdir"])
        calls.append((path, (path / "app").read_text()))
        (path / "app").write_text(f"task {task['id']}")
        return subtasks.runners.RunnerResult(text="已完成")

    monkeypatch.setattr(subtasks.runners, "run_subtask", run)
    return repo, calls


def execute(tid):
    row = subtasks.claim()
    assert row["id"] == tid
    asyncio.run(subtasks.execute(row))
    return subtasks.detail(tid)


def test_pin_parallel_tasks_and_report_workspace(project):
    repo, calls = project
    base = git(repo, "rev-parse", "HEAD")
    first = subtasks.enqueue(
        subtasks.Dispatch(prompt="A", workdir=str(repo), task_kind="code")
    )
    turn = {"id": first["message_id"], "domain": "daily"}
    ok, result, _, _ = agent.execute_tool(
        "dispatch_subtask",
        {"prompt": "B", "workdir": str(repo), "base_ref": "main"},
        turn,
    )
    assert ok, result
    ids = [first["id"], result["subtask_id"]]
    # An unrelated branch may advance; the requested main must remain pinned.
    git(repo, "switch", "-c", "unrelated")
    (repo / "app").write_text("later")
    git(repo, "commit", "-am", "later")
    (repo / "app").write_text("user")
    for tid in ids:
        task = execute(tid)
        assert task["status"] == "done", task.get("error")
        ws = task["workspace"]
        assert ws["base_sha"] == ws["head_sha"] == base
        assert ws["base_ref"] == "main"
        assert ws["dirty"] and ws["changed_files"] == ["app"]
        assert ws["changed_file_count"] == 1
        assert ws == subtasks.execution(tid)["workspace"]
        assert ws == [e for e in subtasks.changes(0) if e["id"] == tid][-1]["workspace"]
        with storage.database() as db:
            card = storage.fetch_turn(db, first["message_id"])
            digest = subtasks.dependency_digest(
                subtasks.dependency_delivery_rows(db, [tid])
            )
            assert base in digest and "有未提交修改" in digest and ws["path"] in digest
            private = db.execute(
                "SELECT binding FROM subtask_workspaces WHERE subtask_id=?", (tid,)
            ).fetchone()[0]
        assert ws == next(t["workspace"] for t in card["subtasks"] if t["id"] == tid)
        assert json.loads(private)["owner"] not in json.dumps(
            [card, task, subtasks.execution(tid)]
        )
    assert len({path for path, _ in calls}) == 2
    assert all(old == "base" and path != repo for path, old in calls)
    assert (repo / "app").read_text() == "user"


@pytest.mark.parametrize("change", ["remove", "switch", "rebase"])
def test_workspace_drift_does_not_override_success(project, monkeypatch, caplog, change):
    repo, _ = project
    if change == "rebase":
        git(repo, "branch", "before-base")
        git(repo, "commit", "--allow-empty", "-m", "pinned base")

    async def run(task, *args, **kwargs):
        path = Path(task["workdir"])
        if change == "remove":
            git(repo, "worktree", "remove", str(path))
        elif change == "switch":
            git(path, "switch", "-c", "delivery")
        else:
            (path / "delivered").write_text("result")
            git(path, "add", "delivered")
            git(path, "commit", "-m", "deliver")
            git(path, "rebase", "--onto", "before-base", "main")
            assert git(path, "log", "-2", "--format=%s") == "deliver\ninitial"
        return subtasks.runners.RunnerResult(
            text="改动已交付。\n<closeout>\nstatus: done\n</closeout>", meta={"exit_code": 0},
        )

    monkeypatch.setattr(subtasks.runners, "run_subtask", run)
    caplog.set_level("INFO", logger="backend.runtime.subtask_workspaces")
    tid = subtasks.enqueue(subtasks.Dispatch(prompt="交付改动", workdir=str(repo), task_kind="code"))["id"]
    task = execute(tid)
    assert task["status"] == subtasks.delivery_status(task) == "done"
    assert not task["error"] and task["result"] == "改动已交付。"
    assert "head_sha" not in task["workspace"]
    assert "Skipped worktree snapshot" in caplog.text
    assert git(repo, "branch", "--show-current") == "main"


@pytest.mark.parametrize("inherit", [False, True], ids=["retry", "inherit"])
def test_missing_checkout_is_rebuilt_in_isolation(project, monkeypatch, inherit):
    repo, calls = project
    parent = subtasks.enqueue(subtasks.Dispatch(prompt="A", workdir=str(repo), task_kind="code"))
    tid = parent["id"]
    original = execute(tid)["workspace"]
    # Leave the original Git registration and branch behind (no global prune).
    shutil.rmtree(original["path"])
    (repo / "app").write_text("user edit")
    if inherit:
        next_id = subtasks.enqueue_for_message(
            parent["message_id"], "daily", "B", workdir=str(repo), task_kind="code",
            depends_on=[tid], dependency_mode="pipeline",
        )["id"]
    else:
        next_id = tid
        subtasks.send_message(tid, "继续")
    claim = subtasks.claim()
    assert claim["id"] == next_id
    if inherit:
        assert claim["workspace_owner_id"] == tid
    with storage.database() as db:
        db.execute("UPDATE subtasks SET native_session_id='old-session' WHERE id=?", (next_id,))
    claim["native_session_id"] = "old-session"
    base_run = subtasks.runners.run_subtask

    async def run(task, *args, **kwargs):
        assert task["native_session_id"] is None and task["resume_from_subtask_id"] is None
        assert task["_isolated_checkout"]
        assert "不含旧工作树上的改动" in subtasks.runners.workspace_guidance(task)
        return await base_run(task, *args, **kwargs)

    monkeypatch.setattr(subtasks.runners, "run_subtask", run)
    asyncio.run(subtasks.execute(claim))
    rebuilt = subtasks.detail(next_id)
    assert rebuilt["status"] == "done", rebuilt.get("error")
    assert rebuilt["workspace"]["base_sha"] == original["base_sha"]
    assert rebuilt["workspace"]["path"] not in (original["path"], str(repo))
    assert calls[-1] == (Path(rebuilt["workspace"]["path"]), "base")
    assert git(repo, "rev-parse", original["branch"]) == original["base_sha"]
    assert (repo / "app").read_text() == "user edit"
    if inherit:
        assert subtasks.detail(tid)["workspace"] == original


def test_resume_does_not_switch_or_recreate_checkout(project):
    repo, calls = project
    tid = subtasks.enqueue(subtasks.Dispatch(prompt="A", workdir=str(repo), task_kind="code"))["id"]
    assert execute(tid)["status"] == "done"
    path = calls[0][0]
    subtasks.send_message(tid, "继续")
    assert execute(tid)["status"] == "done"
    assert calls[1] == (path, f"task {tid}")
    git(path, "switch", "-c", "elsewhere")
    subtasks.send_message(tid, "继续")
    failed = execute(tid)
    assert failed["status"] == "failed" and "工作树" in failed["error"]
    assert len(calls) == 2
    assert "head_sha" not in failed["workspace"]
    assert git(path, "branch", "--show-current") == "elsewhere"


def test_default_workspace_and_keep_review_read_only(project, monkeypatch):
    repo, _ = project
    git(repo, "branch", "feature")
    monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(repo))
    nested = repo / "nested"
    nested.mkdir()
    plain = subtasks.enqueue(subtasks.Dispatch(prompt="A", workdir=str(nested)))
    task = subtasks.enqueue(subtasks.Dispatch(prompt="B", task_kind="code"))
    with storage.database() as db:
        rows = db.execute("SELECT * FROM subtask_workspaces").fetchall()
        assert len(rows) == 1 and rows[0]["subtask_id"] == task["id"] != plain["id"]
        assert rows[0]["base_ref"] == "main" and rows[0]["repo"] == str(repo)
    for args in (
        {"task_kind": "code", "workdir": str(nested)},
        {"workdir": str(repo), "base_ref": "missing"},
        {"workdir": str(repo), "task_mode": "review", "base_ref": "main"},
    ):
        with pytest.raises(HTTPException) as error:
            subtasks.enqueue(subtasks.Dispatch(prompt="A", **args))
        assert error.value.status_code == 422
    with pytest.raises(ValidationError):
        subtasks.Dispatch(prompt="A", workdir=str(repo) + " ")
    tid = subtasks.enqueue(
        subtasks.Dispatch(
            prompt="review", workdir=str(repo), task_mode="review", task_kind="code"
        )
    )["id"]
    with storage.database() as db:
        assert not db.execute(
            "SELECT 1 FROM subtask_workspaces WHERE subtask_id=?", (tid,)
        ).fetchone()


def test_missing_code_binding_cannot_resume_in_source(project):
    repo, calls = project
    task = subtasks.enqueue(subtasks.Dispatch(prompt="A", workdir=str(repo), task_kind="code"))
    with storage.database() as db:
        db.execute("DELETE FROM subtask_workspaces WHERE subtask_id=?", (task["id"],))
    stopped = execute(task["id"])
    assert stopped["status"] == "failed" and "工作区" in stopped["error"]
    assert not calls and (repo / "app").read_text() == "base"


@pytest.mark.parametrize("configured,expected", [
    ("danger-full-access", "workspace-write"), ("workspace-write", "workspace-write"),
    ("read-only", "read-only"),
])
def test_isolated_sandbox_never_widens(monkeypatch, configured, expected):
    monkeypatch.setattr(config, "CODEX_SANDBOX", configured)
    assert subtasks.runners.subtask_sandbox({"_isolated_checkout": True}) == expected
    assert subtasks.runners.subtask_sandbox({}) == configured


def test_changed_requested_branch_blocks_runner_and_delivers_replan(project):
    repo, calls = project
    task = subtasks.enqueue(subtasks.Dispatch(prompt="A", workdir=str(repo), task_kind="code"))
    (repo / "app").write_text("advanced")
    git(repo, "commit", "-am", "advanced")
    assert subtasks.claim() is None
    assert not calls
    with storage.database() as db:
        mid = db.execute("SELECT result_message_id FROM subtasks WHERE id=?", (task['id'],)).fetchone()[0]
        card = storage.fetch_turn(db, mid)['decision']
        assert card['intent'] == 'replan' and '基线变化' in card['questions'][0]['prompt']


def test_shared_checkout_writes_serialize_but_private_worktrees_run(project):
    repo, _ = project
    upstream = subtasks.enqueue(subtasks.Dispatch(prompt="Develop", workdir=str(repo), task_kind="code"))
    delivered = execute(upstream["id"])
    assert delivered["status"] == "done"
    subdir = repo / "src"
    subdir.mkdir()
    shared_key = resource_locks.repo_key(str(repo), "main")
    merge = subtasks.enqueue_for_message(
        upstream["message_id"], "work", "Fast-forward", workdir=str(repo), depends_on=[upstream["id"]],
    )
    push = subtasks.enqueue(subtasks.Dispatch(prompt="Push", workdir=str(subdir)))
    private = [
        subtasks.enqueue(subtasks.Dispatch(prompt="Develop independently", workdir=str(repo), task_kind="code"))
        for _ in range(2)
    ]
    first = subtasks.claim()
    assert first["id"] == merge["id"]
    assert first["workdir"] == str(repo) and first["workspace_owner_id"] is None
    assert first["resource_key"] == push["resource_key"] == shared_key
    for task in private:
        claim = subtasks.claim()
        assert claim["id"] == task["id"]
        assert claim["resource_key"] is None
    assert subtasks.claim() is None
    asyncio.run(subtasks.execute(first))
    assert subtasks.claim()["id"] == push["id"]


def test_read_only_handoffs_do_not_lock_inherited_checkout(project):
    repo, _ = project
    parent = subtasks.enqueue(subtasks.Dispatch(prompt="Develop", workdir=str(repo), task_kind="code"))
    assert parent["resource_key"] is None
    path = execute(parent["id"])["workspace"]["path"]

    def handoff(mode, kind=None):
        return subtasks.enqueue_for_message(
            parent["message_id"], "work", f"Handoff {mode}", workdir=str(repo),
            task_kind=kind, task_mode=mode, depends_on=[parent["id"]],
        )["id"]

    writer, sibling_writer = handoff("execute", "code"), handoff("execute", "code")
    readers = [handoff(mode) for mode in ("review", "review", "research", "design")]
    shared_key = resource_locks.repo_key(str(repo), "main")
    with storage.database() as db:
        # A legacy upstream row may still carry the old shared-branch key.
        db.execute("UPDATE subtasks SET resource_key=? WHERE id=?", (shared_key, parent["id"]))
        assert resource_locks.acquire(db, "wake:123", shared_key) is None
    writer_claim = subtasks.claim()
    assert writer_claim["id"] == writer
    for tid in readers:
        claim = subtasks.claim()
        assert claim["id"] == tid
        assert claim["resource_key"] is None
        assert claim["workspace_owner_id"] == parent["id"] and claim["workdir"] == path
        assert subtask_workspaces.activate(claim, subtasks.event)["path"] == path
    assert subtasks.claim() is None
    with storage.database() as db:
        # Only the writer owns a private checkout lock, not any of the readers.
        assert {r["owner"] for r in db.execute("SELECT owner FROM resource_locks")} == {
            "wake:123", f"task:{writer}",
        }
    asyncio.run(subtasks.execute(writer_claim))
    assert subtasks.claim()["id"] == sibling_writer


def test_git_view_imports_verified_repack(project, tmp_path, monkeypatch):
    import os

    from backend.runtime import task_workspace, worktree_git

    repo, _ = project
    binding = task_workspace.prepare(str(repo), 79)
    path = Path(binding['path'])
    view = worktree_git.GitView(path, Path(binding['git_dir']), tmp_path)
    (path/'added').write_text('packed')
    for args in [('add', 'added'), ('commit', '-m', 'sample'), ('repack', '-ald')]:
        subprocess.run(['git', *args], cwd=path, env=os.environ | view.env, check=True)
    with monkeypatch.context() as restricted:
        restricted.setattr(worktree_git, 'MAX_IMPORT', 2)
        with pytest.raises(PermissionError):
            view.publish()
    pack = next((view.root / "objects/pack").glob("*.pack"))
    count = int.from_bytes(pack.read_bytes()[8:12], "big")
    duplicate = pack.with_name("duplicate.pack")
    duplicate.write_bytes(pack.read_bytes())
    with monkeypatch.context() as restricted:
        restricted.setattr(worktree_git, "MAX_OBJECTS", count)
        with pytest.raises(PermissionError, match="object count"):
            view.publish()
        duplicate.unlink()
        subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"extra loose blob", cwd=path,
                       env=os.environ | view.env, capture_output=True, check=True)
        with pytest.raises(PermissionError, match="object count"):
            view.publish()
    ref = view.root / view.ref
    new = ref.read_text().strip()
    ref.unlink()
    with pytest.raises(PermissionError):
        view.publish()
    packed = view.root / "packed-refs"
    packed.write_text(f"{new} unrelated {view.ref}\n")
    with pytest.raises(PermissionError):
        view.publish()
    packed.write_text(f"{new} {view.ref}\n")
    view.publish()
    assert git(path, 'show', 'HEAD:added') == 'packed'
    assert git(repo, 'log','-1','--format=%s') == 'initial'
