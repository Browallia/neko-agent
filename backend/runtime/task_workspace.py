"""Persistent, create-only Git worktrees for individual subtasks."""

import json
import os
import re
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path

from backend.core import config

_OWNER = "neko-task.json"
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)


class WorkspaceMissing(ValueError):
    """The bound checkout directory itself is gone (not a broken Git record)."""


@contextmanager
def _errors():
    try:
        yield
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git 工作树操作超时，请检查仓库和工作树状态") from exc
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读写 Git 工作树或归属记录：{exc}") from exc


def _git(cwd: Path, *args: str, timeout: int = 120) -> str:
    # Never inherit the caller's checkout, index, config overrides or object store.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_CEILING_DIRECTORIES=str(cwd.parent),
    )
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "submodule.recurse=false",
            *args,
        ],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
    )
    if result.returncode:
        from backend.safety.secret_detector import redact_secrets

        reason = redact_secrets(result.stderr.decode(errors="replace").strip())[:500]
        raise ValueError(
            f"Git {args[0]} 失败：{reason or '请检查分支、提交和仓库状态'}"
        )
    return os.fsdecode(result.stdout).removesuffix("\n")


def _layout(task_id: int, replacement_attempt: int | None = None) -> tuple[Path, str]:
    if type(task_id) is not int or not 0 < task_id < 2**63:
        raise ValueError("子任务 ID 必须是正整数")
    parent = config.ROOT / "task_workspaces"
    if parent.resolve() != parent or parent.is_symlink():
        raise ValueError("子任务工作树目录不能经过符号链接")
    suffix = str(task_id)
    if replacement_attempt is not None:
        if type(replacement_attempt) is not int or not 0 < replacement_attempt < 2**63:
            raise ValueError("工作树重建轮次必须是正整数")
        suffix += f"-retry-{replacement_attempt}"
    return parent / f"neko-task-{suffix}", f"neko/subtask/{suffix}"


def _repository(path: Path) -> tuple[Path, Path]:
    dotgit = path / ".git"
    if path.resolve(strict=True) != path or dotgit.is_symlink() or not dotgit.exists():
        raise ValueError("请指定真实的 Git 工作树根目录")
    info = _git(
        path,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
        "--absolute-git-dir",
    ).split("\n")
    if len(info) != 3 or info[0] != str(path):
        raise ValueError("指定目录不是 Git 工作树根目录")
    common, admin = Path(info[1]), Path(info[2])
    if (common / "worktrees").is_symlink():
        raise ValueError("Git 工作树注册目录不能是符号链接")
    if admin != common:
        # A copied .git file can report the correct top-level directory while
        # resolving HEAD and the index through a different linked checkout.
        backlink = admin / "gitdir"
        if (
            admin.parent != common / "worktrees"
            or admin.resolve(strict=True) != admin
            or backlink.is_symlink()
            or not backlink.is_file()
            or (admin / os.fsdecode(backlink.read_bytes()).rstrip("\r\n")).resolve()
            != dotgit
        ):
            raise ValueError("Git 工作树注册记录未指向当前目录")
    return common, admin


def _base(repo: Path, ref: str | None) -> tuple[str, str]:
    if ref is None:
        oid = _git(repo, "rev-parse", "--verify", "HEAD")
        ref = "HEAD"
    elif not isinstance(ref, str) or not ref or "\0" in ref:
        raise ValueError("基线须为本地分支名或完整提交 ID")
    elif _OID.fullmatch(ref):
        oid = ref.lower()
    else:
        name = ref.removeprefix("refs/heads/")
        if (
            name in ("HEAD", "@")
            or name.startswith("-")
            or (ref.startswith("refs/") and name == ref)
        ):
            raise ValueError("基线须为本地分支名或完整提交 ID")
        local = f"refs/heads/{name}"
        _git(repo, "check-ref-format", local)
        oid = _git(repo, "show-ref", "--verify", "--hash", local)
    # Reject abbreviations in SHA-256 repos and tag objects that peel to commits.
    if (
        not _OID.fullmatch(oid)
        or _git(repo, "rev-parse", "--verify", f"{oid}^{{commit}}") != oid
    ):
        raise ValueError("基线不是完整的本地提交 ID")
    return ref, oid


def _registrations(repo: Path) -> list[list[str]]:
    raw = _git(repo, "worktree", "list", "--porcelain", "-z")
    entries = [record.split("\0") for record in raw.split("\0\0") if record]
    if not any(fields[0] == f"worktree {repo}" for fields in entries):
        raise ValueError("源工作树未在 Git 仓库中注册")
    return entries


def _check_tree(
    repo: Path, common: Path, path: Path, branch: str | None
) -> tuple[Path, str]:
    tree_common, admin = _repository(path)
    if tree_common != common or admin == common or not (path / ".git").is_file():
        raise ValueError("子任务工作树不属于原 Git 仓库")
    entries = _registrations(repo)
    matches = [fields for fields in entries if fields[0] == f"worktree {path}"]
    if len(matches) != 1:
        raise ValueError("子任务工作树的 Git 注册已丢失或重复")
    head = _git(path, "rev-parse", "--verify", "HEAD")
    expected = f"branch refs/heads/{branch}" if branch else "detached"
    if (
        expected not in matches[0]
        or f"HEAD {head}" not in matches[0]
        or (branch and _git(path, "symbolic-ref", "HEAD") != f"refs/heads/{branch}")
        or (branch and sum(expected in entry for entry in entries) != 1)
    ):
        raise ValueError("子任务工作树的分支或 HEAD 与注册信息不符")
    return admin, head


@contextmanager
def _new_tree(source: Path, common: Path, path: Path, sha: str):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Exclusive mkdir reserves the task across processes, even for empty dirs.
    path.mkdir(mode=0o700)
    identity = path.lstat()
    admin = None
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("子任务工作树目录被重定向")
        _git(source, "worktree", "add", "--detach", str(path), sha)
        admin, head = _check_tree(source, common, path, None)
        if head != sha or not os.path.samestat(identity, path.lstat()):
            raise ValueError("新工作树的目录或基线已改变")
        yield admin, identity.st_ino
    except Exception as exc:
        try:
            if path.exists():
                if not os.path.samestat(identity, path.lstat()):
                    raise ValueError("原目录已被替换")
                if admin is None:
                    path.rmdir()  # Only our still-empty reservation.
                elif _check_tree(source, common, path, None) == (admin, sha):
                    _git(source, "worktree", "remove", str(path))
                else:
                    raise ValueError("工作树注册信息或提交已改变")
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"{exc}；未能安全回滚，请检查 {path}：{error}") from exc
        raise


def prepare(
    repo: str, task_id: int, base_ref: str | None = None, *, replacement_attempt: int | None = None,
) -> dict:
    """Create once. Resume only by passing the persisted result to validate()."""
    with _errors():
        path, branch = _layout(task_id, replacement_attempt)
        if (
            not isinstance(repo, str)
            or not repo
            or not Path(repo).expanduser().is_absolute()
        ):
            raise ValueError("请明确指定 Git 仓库根目录的绝对路径")
        source = Path(repo).expanduser().resolve(strict=True)
        common, _ = _repository(source)
        ref, sha = _base(source, base_ref)
        for fields in _registrations(source):
            root = Path(fields[0].removeprefix("worktree "))
            if path.is_relative_to(root) or root.is_relative_to(path):
                raise ValueError("子任务目录与已注册的 Git 工作树重叠")
            if f"branch refs/heads/{branch}" in fields:
                raise ValueError("子任务分支已被其他工作树占用")

        with _new_tree(source, common, path, sha) as (admin, inode):
            binding = {
                "repo": str(source),
                "task_id": task_id,
                "path": str(path),
                "path_inode": inode,
                "branch": branch,
                "base_ref": ref,
                "base_sha": sha,
                "git_dir": str(admin),
                "owner": secrets.token_hex(16),
            }
            if replacement_attempt is not None:
                binding["replacement_attempt"] = replacement_attempt
            # Git removes this private record with the registration. Recreating
            # a worktree at the same path and branch cannot restore ownership.
            with (admin / _OWNER).open("x", encoding="utf-8") as file:
                json.dump(binding, file)
            # Create the branch last: a failed checkout must not leave a branch,
            # and switch -c (never -C) refuses an existing ref atomically.
            _git(path, "switch", "--no-track", "-c", branch, sha)
            return binding


def _validated(binding: dict) -> tuple[Path, str]:
    if not isinstance(binding, dict):
        raise ValueError("子任务工作树绑定无效")
    path, branch = _layout(binding.get("task_id"), binding.get("replacement_attempt"))
    if (
        binding.get("path") != str(path)
        or binding.get("branch") != branch
        or not isinstance(binding.get("repo"), str)
        or not isinstance(binding.get("base_sha"), str)
        or not _OID.fullmatch(binding["base_sha"])
        or not binding.get("owner")
    ):
        raise ValueError("子任务工作树绑定不完整或已被修改")
    try:
        inode = path.lstat().st_ino
    except FileNotFoundError as exc:
        raise WorkspaceMissing("原任务工作树目录已不存在") from exc
    if binding.get("path_inode") != inode:
        raise ValueError("子任务工作树目录已被替换")
    source = Path(binding["repo"])
    common, _ = _repository(source)
    admin, head = _check_tree(source, common, path, branch)
    marker = admin / _OWNER
    if (
        binding.get("git_dir") != str(admin)
        or marker.is_symlink()
        or not marker.is_file()
        or json.loads(marker.read_text(encoding="utf-8")) != binding
    ):
        raise ValueError("子任务工作树归属记录缺失或不匹配")
    # The source branch may have moved or been deleted since preparation.
    try:
        _git(path, "merge-base", "--is-ancestor", binding["base_sha"], head)
    except ValueError as exc:
        raise ValueError("子任务分支无法追溯到绑定的起始提交") from exc
    return path, head


def validate(binding: dict) -> str:
    """Fail closed on missing, replaced, detached or unrelated worktrees."""
    with _errors():
        return str(_validated(binding)[0])


def snapshot(binding: dict) -> dict:
    """Count committed and local changes, listing the first 100 distinct paths."""
    with _errors():
        path, head = _validated(binding)
        base = binding["base_sha"]
        diff = _git(path, "diff", "--no-renames", "--name-only", "-z", base, head, "--")
        status = _git(
            path,
            "status",
            "--porcelain=v1",
            "--no-renames",
            "-z",
            "--untracked-files=all",
        )
        files = {name for name in diff.split("\0") if name}
        files.update(row[3:] for row in status.split("\0") if row)
        return {
            "head_sha": head,
            "base_sha": base,
            "branch": binding["branch"],
            "dirty": bool(status),
            "changed_file_count": len(files),
            "changed_files": sorted(files)[:100],
        }


def checkout_branch(cwd: Path) -> tuple[str, str] | None:
    """Find the containing checkout and its branch without pinning a commit."""
    with _errors():
        for path in (cwd, *cwd.parents):
            dotgit = path / ".git"
            # An empty .git directory is not a repository. Linked checkouts
            # instead have a .git file pointing at the Git admin directory.
            if dotgit.is_file() or (dotgit / "HEAD").is_file():
                _repository(path)
                return str(path), _git(path, "branch", "--show-current") or "HEAD"
    return None


def resolve_base(repo: Path, base_ref: str | None) -> tuple[str, str, str]:
    """Pin the exact local commit before queuing. Never guess between branches."""
    with _errors():
        root = repo.resolve(strict=True)
        _repository(root)
        if base_ref is None:
            base_ref = _git(root, "branch", "--show-current") or _git(root, "rev-parse", "HEAD")
        ref, sha = _base(root, base_ref)
        return str(root), ref, sha


def inspect_repository(path, *, branches=False, source=None):
    """Bounded local observations. Never expose the configured remote URL."""
    root = Path(path)
    if not root.is_absolute() or root.resolve(strict=True) != root or (root / ".git").is_symlink():
        raise ValueError("请选择真实的仓库目录")
    try:
        if source is not None:
            repo = Path(source)
            if not (root / ".git").is_file() or _repository(root)[0] != _repository(repo)[0]:
                raise ValueError
            branch = _git(root, "symbolic-ref", "--short", "HEAD", timeout=3)
            origin = _git(repo, "remote", "get-url", "origin", timeout=3)
            match = re.fullmatch(
                r"(?:(?:https?|ssh)://(?:[^/?#\s]*@)?([\w.-]+)(?::\d+)?/|(?:[\w.-]+@)?([\w.-]+):)"
                r"([\w.-]+(?:/[\w.-]+)+)/?(?:[?#]\S*)?", origin,
            )
            if not match or any(p in ("", ".", "..") for p in match[3].removesuffix(".git").split("/")):
                raise ValueError
            return dict(branch=branch, host=(match[1] or match[2]).lower(), repo=match[3].removesuffix(".git"))
        if _git(root, "rev-parse", "--show-toplevel", timeout=2) != str(root):
            raise ValueError
        rows = _git(root, "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
                    "--ignore-submodules=all", "--untracked-files=normal", timeout=2).splitlines()
        fields = dict(row[2:].split(" ", 1) for row in rows if row.startswith("# "))
        branch, sha = fields["branch.head"], fields["branch.oid"]
        item = dict(branch=None if branch == "(detached)" else branch,
                    head=None if sha == "(initial)" else sha,
                    dirty=any(not r.startswith("# ") for r in rows))
        if branches:
            names = _git(root, "for-each-ref", "--count=21", "--sort=-committerdate",
                         "--format=%(refname:strip=2)", "refs/heads/", timeout=2).splitlines()
            item.update(branches=names[:20], more_branches=len(names) > 20)
        return item
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        raise ValueError("无法核实仓库状态，请检查目录和 Git 环境") from None
