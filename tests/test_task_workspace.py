import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend.core import config
from backend.runtime import task_workspace as ws


def git(repo, *args):
    return subprocess.check_output(
        ["git", *args], cwd=repo, stdin=subprocess.DEVNULL, text=True
    ).rstrip("\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in os.environ.copy():
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config, "ROOT", tmp_path.resolve() / "agent home")
    source = tmp_path.resolve() / "source $repo"
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    git(source, "config", "user.name", "Workspace Test")
    git(source, "config", "user.email", "test@example.invalid")
    (source / "code").write_text("initial")
    git(source, "add", "code")
    git(source, "commit", "-qm", "initial")
    return source


def test_dirty_source_environment_and_restart(repo, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "code").write_text("staged")
    git(repo, "add", "code")
    (repo / "code").write_text("dirty")
    (repo / "private").write_text("untracked")
    before = git(repo, "status", "--porcelain")
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    with monkeypatch.context() as env:
        env.setenv("GIT_DIR", str(repo / "wrong.git"))
        env.setenv("GIT_WORK_TREE", str(repo))
        env.setenv("GIT_INDEX_FILE", str(repo / ".git/index"))
        env.setenv("GIT_CONFIG_COUNT", "1")
        env.setenv("GIT_CONFIG_KEY_0", "core.worktree")
        env.setenv("GIT_CONFIG_VALUE_0", str(repo))
        binding = ws.prepare(str(repo), 1)
        path = Path(ws.validate(binding))
        assert not ws.snapshot(binding)["dirty"]

    assert binding["repo"] == str(repo)
    assert binding["task_id"] == 1
    assert binding["base_sha"] == base
    assert binding["base_ref"] == "HEAD"
    assert path.is_relative_to(config.ROOT)
    assert git(path, "branch", "--show-current") == binding["branch"]
    assert (path / "code").read_text() == "initial"
    assert not (path / "private").exists()
    (path / "code").write_text("task edit")
    assert git(repo, "branch", "--show-current") == "main"
    assert git(repo, "rev-parse", "HEAD") == base
    assert git(repo, "status", "--porcelain") == before
    assert git(repo, "show", ":code") == "staged"
    assert (repo / "code").read_text() == "dirty"
    assert (repo / "private").read_text() == "untracked"
    # A different interpreter must be able to resume with only persisted JSON.
    resumed = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import json, sys; from backend.runtime.task_workspace import validate; "
            "print(validate(json.load(sys.stdin)))",
        ],
        input=json.dumps(binding),
        text=True,
        env={**os.environ, "PERSONAL_AGENT_HOME": str(config.ROOT)},
    )
    assert resumed.strip() == str(path)


def test_pinned_local_branch_and_commit_from_linked_source(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "topic/test")
    (repo / "code").write_text("next")
    git(repo, "commit", "-qam", "next")
    git(repo, "tag", "topic/test")  # The local branch, not this tag, is requested.
    linked = tmp_path.resolve() / "linked"
    git(repo, "worktree", "add", "--detach", str(linked), base)
    bindings = []
    for task_id, ref in enumerate(
        ("topic/test", "refs/heads/topic/test", base, None), 1
    ):
        source = linked if ref is None else repo
        binding = ws.prepare(str(source), task_id, ref)
        assert binding["base_sha"] == base
        assert git(ws.validate(binding), "rev-parse", "HEAD") == base
        bindings.append(binding)
    git(repo, "update-ref", "refs/heads/topic/test", "main", base)
    for binding in bindings:
        assert ws.snapshot(binding)["head_sha"] == base


def test_snapshot_combines_commits_index_worktree_and_untracked(repo):
    binding = ws.prepare(str(repo), 7, "main")
    tree = Path(binding["path"])
    (tree / "code").write_text("committed")
    git(tree, "commit", "-qam", "task")
    head = git(tree, "rev-parse", "HEAD")
    assert ws.snapshot(binding)["changed_files"] == ["code"]
    assert not ws.snapshot(binding)["dirty"]
    (tree / "code").write_text("local")
    (tree / "staged").write_text("index")
    git(tree, "add", "staged")
    (tree / "new").mkdir()
    (tree / "new/文件\n x").write_text("untracked")
    facts = ws.snapshot(json.loads(json.dumps(binding)))
    assert facts["head_sha"] == head != binding["base_sha"]
    assert facts["dirty"]
    assert facts["changed_files"] == ["code", "new/文件\n x", "staged"]
    assert facts["changed_file_count"] == 3


def test_parallel_tasks_including_duplicate_id(repo):
    def create(task_id):
        try:
            return ws.prepare(str(repo), task_id)
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, [1, 2, 3, 1]))
    bindings = [result for result in results if isinstance(result, dict)]
    assert sorted(b["task_id"] for b in bindings) == [1, 2, 3], results
    assert len({b["branch"] for b in bindings}) == 3
    for binding in bindings:
        (Path(ws.validate(binding)) / "code").write_text(binding["branch"])
    for binding in bindings:
        assert (Path(ws.validate(binding)) / "code").read_text() == binding["branch"]
    assert (repo / "code").read_text() == "initial"


def test_reject_invalid_roots_ids_and_refs(repo, tmp_path, monkeypatch):
    subdir = repo / "subdir"
    subdir.mkdir()
    bare = tmp_path / "bare"
    git(repo, "init", "--bare", str(bare))
    for root in ("", ".", str(subdir), str(bare), str(tmp_path / "missing"), None):
        with pytest.raises(ValueError):
            ws.prepare(root, 2)
    for task_id in (0, -1, True, "../1", None, 2**63):
        with pytest.raises(ValueError):
            ws.prepare(str(repo), task_id)
    git(repo, "tag", "-a", "release", "-m", "release")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    for ref in (
        "",
        "HEAD",
        "HEAD~0",
        "main^{commit}",
        "@{-1}",
        "-b",
        "missing",
        "release",
        "origin/main",
        "refs/remotes/origin/main",
        "refs/tags/release",
        git(repo, "rev-parse", "release"),
        git(repo, "rev-parse", "--short", "HEAD"),
        git(repo, "rev-parse", "HEAD:code"),
        "f" * 40,
        1,
    ):
        with pytest.raises(ValueError):
            ws.prepare(str(repo), 2, ref)
    assert not config.ROOT.exists()
    monkeypatch.setattr(config, "ROOT", repo / "inside")
    with pytest.raises(ValueError, match="重叠"):
        ws.prepare(str(repo), 1)
    assert not config.ROOT.exists()


def test_never_adopt_existing_path_branch_or_worktree(repo, tmp_path):
    path, branch = ws._layout(10)
    path.mkdir(parents=True)
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 10)
    assert path.is_dir() and not list(path.iterdir())
    path.rename(tmp_path / "reserved")
    foreign = tmp_path / "foreign"
    git(repo, "worktree", "add", "-b", branch, str(foreign))
    (foreign / "code").write_text("keep me")
    before = git(repo, "worktree", "list", "--porcelain")
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 10)
    assert git(repo, "worktree", "list", "--porcelain") == before
    assert (foreign / "code").read_text() == "keep me"
    assert not path.exists()
    git(repo, "worktree", "add", "--detach", str(path))
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 10)
    assert git(path, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")


def test_branch_creation_failure_rolls_back_only_our_registration(repo):
    path, branch = ws._layout(11)
    lock = repo / ".git/refs/heads" / f"{branch}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("busy")
    before = git(repo, "worktree", "list", "--porcelain")
    with pytest.raises(ValueError, match="switch"):
        ws.prepare(str(repo), 11)
    assert not path.exists()
    assert lock.read_text() == "busy"
    assert git(repo, "worktree", "list", "--porcelain") == before
    assert not git(repo, "branch", "--list", branch)
    lock.rename(repo / ".git/old-lock")
    assert ws.validate(ws.prepare(str(repo), 11)) == str(path)


def test_existing_unchecked_branch_is_not_reset(repo):
    path, branch = ws._layout(13)
    original = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", branch, original)
    git(repo, "commit", "--allow-empty", "-qm", "advance main")
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 13)
    assert git(repo, "rev-parse", branch) == original
    assert not path.exists()


def test_reject_symlinks_and_missing_tree_without_repair(repo, tmp_path):
    path, _ = ws._layout(12)
    config.ROOT.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    path.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 12)
    assert not list(outside.iterdir())
    path.parent.rename(config.ROOT / "old-link")
    binding = ws.prepare(str(repo), 12)
    moved = tmp_path / "moved"
    path.rename(moved)
    with pytest.raises(ValueError):
        ws.validate(binding)
    with pytest.raises(ValueError):
        ws.prepare(str(repo), 12)
    assert not path.exists()
    path.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ValueError):
        ws.snapshot(binding)
    assert (moved / "code").read_text() == "initial"


def test_reject_replaced_directory_even_with_valid_git_pointer(repo, tmp_path):
    binding = ws.prepare(str(repo), 3)
    path = Path(binding["path"])
    moved = path.rename(tmp_path / "original")
    path.mkdir()
    (path / ".git").write_bytes((moved / ".git").read_bytes())
    assert git(path, "rev-parse", "HEAD") == binding["base_sha"]
    with pytest.raises(ValueError):
        ws.validate(binding)
    assert (moved / "code").read_text() == "initial"


def test_tampered_binding_or_recreated_registration(repo):
    first = ws.prepare(str(repo), 1)
    other = ws.prepare(str(repo), 2)
    for key, value in {
        "task_id": 2,
        "path": other["path"],
        "repo": other["path"],
        "branch": other["branch"],
        "base_sha": "0" * 40,
        "base_ref": "main",
        "owner": other["owner"],
        "git_dir": other["git_dir"],
    }.items():
        with pytest.raises(ValueError):
            ws.validate({**first, key: value})
    for bad in (None, {}, {"task_id": 1}):
        with pytest.raises(ValueError):
            ws.snapshot(bad)
    git(repo, "worktree", "remove", first["path"])
    git(repo, "worktree", "add", first["path"], first["branch"])
    with pytest.raises(ValueError):
        ws.validate(first)
    assert ws.validate(other) == other["path"]
    marker = Path(other["git_dir"]) / ws._OWNER
    marker.write_text("{}")
    with pytest.raises(ValueError, match="归属"):
        ws.validate(other)


def test_reject_branch_drift_and_unrelated_history(repo):
    binding = ws.prepare(str(repo), 1)
    path = binding["path"]
    git(path, "switch", "--detach")
    with pytest.raises(ValueError):
        ws.validate(binding)
    git(path, "switch", "-c", "elsewhere")
    with pytest.raises(ValueError):
        ws.snapshot(binding)
    unrelated = git(repo, "commit-tree", "HEAD^{tree}", "-m", "unrelated")
    git(repo, "update-ref", f"refs/heads/{binding['branch']}", unrelated)
    git(path, "switch", binding["branch"])
    with pytest.raises(ValueError, match="起始提交"):
        ws.validate(binding)


def test_reject_broken_git_backlink(repo):
    binding = ws.prepare(str(repo), 1)
    backlink = Path(binding["git_dir"]) / "gitdir"
    backlink.write_text(str(repo / "unregistered/.git") + "\n")
    with pytest.raises(ValueError, match="注册"):
        ws.validate(binding)


def test_linked_source_must_point_to_its_own_git_registration(repo, tmp_path):
    first, second = tmp_path.resolve() / "a", tmp_path.resolve() / "b"
    for linked in (first, second):
        git(repo, "worktree", "add", "--detach", str(linked))
    (first / ".git").write_bytes((second / ".git").read_bytes())
    with pytest.raises(ValueError, match="注册"):
        ws.prepare(str(first), 1)
    assert not config.ROOT.exists()
