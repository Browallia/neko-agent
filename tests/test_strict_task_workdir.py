"""An explicit task directory must never silently select another workspace."""

import asyncio
import os

import pytest

from backend.core import config
from backend.runtime import runners


@pytest.fixture
def default_dir(tmp_path, monkeypatch):
    default = tmp_path / "default"
    default.mkdir()
    monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(default))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    return default


def test_only_unspecified_workdir_uses_defaults(default_dir, tmp_path):
    assert runners._safe_workdir(None) == str(default_dir.resolve())
    default_dir.rmdir()
    assert runners._safe_workdir(None) == str(tmp_path)
    with pytest.raises(runners.RuntimeFailure, match="工作目录"):
        runners._safe_workdir(str(default_dir))


def test_explicit_workdir_resolves_only_the_requested_path(default_dir, tmp_path):
    repo = tmp_path / "task repo"
    repo.mkdir()
    link = tmp_path / "link"
    link.symlink_to(repo, target_is_directory=True)
    assert runners._safe_workdir(str(link)) == str(repo.resolve())
    with pytest.raises(runners.RuntimeFailure, match="工作目录"):
        runners._safe_workdir(f"{repo} ")
    repo.rmdir()
    with pytest.raises(runners.RuntimeFailure, match="工作目录"):
        runners._safe_workdir(str(link))


@pytest.mark.parametrize("requested", ["", "  \t\n", "\0", False])
def test_blank_or_malformed_workdir_is_not_implicit(default_dir, requested):
    with pytest.raises(runners.RuntimeFailure, match="工作目录"):
        runners._safe_workdir(requested)


def test_file_is_not_a_workdir(default_dir, tmp_path):
    file = tmp_path / "file"
    file.touch()
    with pytest.raises(runners.RuntimeFailure, match="工作目录"):
        runners._safe_workdir(str(file))


def test_inaccessible_workdir_stops_but_read_only_is_allowed(default_dir, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        repo.chmod(0o500)
        assert runners._safe_workdir(str(repo)) == str(repo.resolve())
        repo.chmod(0o000)
        if os.access(repo, os.R_OK | os.X_OK):
            pytest.skip("Current user bypasses directory permission checks")
        with pytest.raises(runners.RuntimeFailure, match="工作目录"):
            runners._safe_workdir(str(repo))
    finally:
        repo.chmod(0o700)


@pytest.mark.parametrize(
    "provider,runner",
    [
        ("agy", runners.run_agy),
        ("codex", runners.run_codex),
        ("claude", runners.run_claude),
        ("dsh", runners.run_claude),
        ("deepseek", runners.run_api_model),
        ("ollama", runners.run_api_model),
    ],
)
def test_missing_workdir_stops_dispatch_and_direct_runner(
    default_dir, tmp_path, provider, runner
):
    async def unexpected_progress(message):
        pytest.fail(f"Runner started: {message}")

    missing = tmp_path / "removed-worktree"
    task = {
        "target_provider": provider,
        "target_model": "test",
        "title": "目录校验",
        "prompt": "检查目录",
        "workdir": str(missing),
    }
    for entry in (runners.run_subtask, runner):
        result = asyncio.run(entry(task, [], unexpected_progress, asyncio.Event()))
        assert result.text is None
        assert result.error and "工作目录" in result.error and "停止" in result.error
        assert not missing.exists()
