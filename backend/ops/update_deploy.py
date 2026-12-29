"""Prepare Release slots or a fast-forward of a clean source deployment."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.core import i18n
from backend.ops import release
from backend.ops.release import UpdateError

GIT_VENV = "frontend/dist/.neko-venv"
GIT_METADATA = "frontend/dist/.neko-release-meta.json"


def manual_update_commands(root):
    if sys.platform != "win32":
        return []
    if (root / ".git").exists():
        return [
            "git pull --ff-only",
            r".\.venv\Scripts\python.exe -m pip install -r requirements.txt",
            "npm --prefix frontend ci",
            "npm --prefix frontend run build",
        ]
    return [r".\current\scripts\install.ps1 -InstallDir ."]


def require_managed_update(root):
    if commands := manual_update_commands(root):
        raise UpdateError(i18n.t("update.windows_manual", commands="\n".join(commands)))


def deployment(root):
    # Windows junctions and source checkouts both require an offline upgrade.
    if sys.platform == "win32":
        return "external"
    if (
        root.parent.name == "releases"
        and re.fullmatch("v" + release.VERSION_PATTERN, root.name)
        and (root / "RELEASE_META.json").is_file()
        and (root.parent.parent / "current").is_symlink()
        and (root.parent.parent / "current").resolve() == root
    ):
        return "release_slot"
    if (root / ".git").exists():
        return "git"
    return "external"


def git(root, *args):
    return release.run(["git", "-C", str(root), *args], capture=True).strip()


def git_head(root):
    if any(
        line.startswith("S ") or line[0].islower()
        for line in git(root, "ls-files", "-v").splitlines()
    ):
        raise UpdateError("Git index hides tracked working-tree edits")
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise UpdateError("Git worktree has local changes")
    return git(root, "rev-parse", "HEAD")


def git_upstream(root):
    branch = git(root, "symbolic-ref", "--short", "HEAD")
    remote = git(root, "config", "--get", f"branch.{branch}.remote")
    ref = git(root, "config", "--get", f"branch.{branch}.merge")
    if not ref.startswith("refs/heads/") or remote == ".":
        raise UpdateError("Git updates require an upstream branch")
    return remote, ref


def git_is_ancestor(root, ancestor, descendant):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", ancestor, descendant],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise UpdateError("Git 提交比较超时") from None
    if result.returncode not in (0, 1):
        raise UpdateError("无法比较 Git 提交，请检查本地仓库和上游配置")
    return result.returncode == 0


def git_target(root, old, manifest, metadata, *, allow_current_commit=False):
    remote, ref = git_upstream(root)
    git(root, "fetch", "--no-tags", "--", remote, ref)
    upstream = git(root, "rev-parse", "FETCH_HEAD^{commit}")
    git(root, "fetch", "--no-tags", "--", remote, f'refs/tags/{manifest["tag"]}')
    target = git(root, "rev-parse", "FETCH_HEAD^{commit}")
    if target != metadata["git_sha"]:
        raise UpdateError("Git tag does not match the Release commit")
    # Check the fetched branch, not a potentially stale remote-tracking ref.
    if not git_is_ancestor(root, target, upstream):
        raise UpdateError("上游分支不包含目标发布提交，请检查 Git 上游配置")
    if target == old:
        if not allow_current_commit:
            raise UpdateError("Git is already at the Release commit")
    elif not git_is_ancestor(root, old, target):
        if git_is_ancestor(root, target, old):
            raise UpdateError("本地 Git 提交已领先于目标版本，请直接重启服务或按源码方式部署"
                              "（python -m backend.ops.server_ctl restart）")
        raise UpdateError("本地 Git 分支与上游目标版本已分叉，请先同步分支后再更新")
    return target


def replace_link(link, destination):
    from backend.core import fs_security

    with tempfile.TemporaryDirectory(dir=link.parent) as scratch:
        candidate = Path(scratch) / "link"
        candidate.symlink_to(os.path.relpath(destination, link.parent), target_is_directory=True)
        candidate.replace(link)
        fs_security.fsync_dir(link.parent)


def preflight(project, python, manifest, home):
    from backend.plugins.manifest import PLUGIN_ID, version_key

    directory = home.parent / "plugins"
    if directory.is_dir() and not directory.is_symlink():
        for package in directory.iterdir():
            path = package / "plugin.json"
            if not PLUGIN_ID.fullmatch(package.name) or package.is_symlink() or path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open("rb") as file:
                    minimum = version_key(json.loads(file.read(128 << 10))["min_pa_version"])
            except (OSError, KeyError, TypeError, ValueError):
                continue
            if minimum > version_key(manifest["version"]):
                raise UpdateError(f"installed plugin {package.name} requires a newer Neko version")
    with tempfile.TemporaryDirectory(prefix="preflight-", dir=home) as scratch:
        env = {
            "PATH": os.defpath, "HOME": scratch, "PERSONAL_AGENT_HOME": scratch,
            "AGY_BIN": "", "CODEX_BIN": "", "CLAUDE_BIN": "",
        }
        release.run([
            str(python), "-I", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from backend.app import app; "
            "from backend.version import DB_SCHEMA_VERSION\n"
            "if app.version != sys.argv[2] or DB_SCHEMA_VERSION != int(sys.argv[3]): "
            "raise SystemExit('Release version/schema mismatch')",
            str(project), manifest["version"], str(manifest["db_schema_version"]),
        ], cwd=scratch, env=env, timeout=60, operation="Release preflight")


def stage(root, path, manifest, txid, *, allow_current_commit=False):
    require_managed_update(root)
    mode = deployment(root)
    if mode == "external":
        raise UpdateError("deployment is managed externally")
    old = git_head(root) if mode == "git" else str(root)
    if mode == "release_slot" and path.is_relative_to(root.parent):
        raise UpdateError("persistent data must be outside the Release slots")
    minimum = tuple(map(int, manifest["min_python"].split(".")))
    if sys.version_info[:2] < minimum:
        raise UpdateError("Release requires a newer Python interpreter")
    if manifest.get("breaking") or manifest.get("requires_manual_upgrade"):
        raise UpdateError("Release requires a manual migration")
    # Git moves dist within the checkout filesystem, including on rollback.
    if mode == "git":
        git_upstream(root)
        frontend = root / "frontend"
        if frontend.is_symlink() or (frontend / "dist").is_symlink():
            raise UpdateError("Git update requires a local frontend directory")
        if git(root, "ls-files", "--", "frontend/dist"):
            raise UpdateError("Git update cannot replace a tracked frontend build")
        parent = frontend / f".neko-update-{txid}.tmp"
    else:
        parent = root.parent / f".neko-update-{txid}.tmp"
    db = path.parent / "agent.sqlite3"
    database_size = sum(file.stat().st_size for file in (db, db.with_name(db.name + "-wal")) if file.is_file())
    required = 3 * manifest["artifact"]["size"]
    if shutil.disk_usage(parent.parent).free < required or shutil.disk_usage(path).free < 2 * database_size:
        raise UpdateError("insufficient disk space to stage the update and snapshot")
    parent.mkdir(mode=0o700)
    staged = parent / "release"
    staged.mkdir()
    ready = False
    try:
        release.unpack(release.artifact_bytes(manifest), staged)
        metadata = release.validate_slot(staged, manifest)
        if mode == "git":
            target = git_target(root, old, manifest, metadata, allow_current_commit=allow_current_commit)
            if git(root, "ls-tree", "-r", "--name-only", target, "--", "frontend/dist"):
                raise UpdateError("Git Release tracks generated frontend files")
        venvs = root.parent.parent / "venvs" if mode == "release_slot" else path / "venvs"
        if venvs.is_symlink():
            raise UpdateError("dependency cache must be a local directory")
        venv = venvs / manifest["deps_sha256"]
        python = release.prepare_venv(venv, staged / "requirements.txt")
        changes = {"deploy_mode": mode, "root": str(root), "staging": str(parent), "old": old}
        if mode == "release_slot":
            slot = root.parent / manifest["tag"]
            if slot.exists() or slot.is_symlink():
                raise UpdateError("target Release slot already exists")
            preflight(staged, python, manifest, path)
            (staged / ".venv").symlink_to(Path("../..") / "venvs" / venv.name, target_is_directory=True)
            staged.rename(slot)
            changes.update(new=str(slot), python=str(release.venv_python(slot / ".venv")))
        else:
            preflight(staged, python, manifest, path)
            with tempfile.TemporaryDirectory(dir=path) as scratch:
                git(root, "worktree", "add", "--detach", scratch, target)
                try:
                    preflight(Path(scratch), python, manifest, path)
                finally:
                    git(root, "worktree", "remove", "--force", scratch)
            (staged / GIT_METADATA).write_text(json.dumps(metadata), encoding="utf-8")
            changes.update(
                new=target, python=str(python), had_dist=(frontend / "dist").exists(),
                git_already_at_target=target == old,
            )
        ready = True
        return changes, metadata["build_id"]
    finally:
        if not ready or mode == "release_slot":
            shutil.rmtree(parent)


def validate_checkout(tx, *, forward):
    root = Path(tx["root"])
    if tx["deploy_mode"] == "git":
        head = git_head(root)
        permitted = {tx["old"]} if forward else {tx["old"], tx["new"]}
        if head not in permitted:
            raise UpdateError("Git HEAD changed during the update")
    else:
        actual = (root.parent.parent / "current").resolve()
        permitted = {Path(tx["old"])} if forward else {Path(tx["old"]), Path(tx["new"])}
        if actual not in permitted:
            raise UpdateError("current Release slot changed during the update")


def switch(tx, *, forward):
    root = Path(tx["root"])
    require_managed_update(root)
    validate_checkout(tx, forward=forward)
    if tx["deploy_mode"] == "release_slot":
        replace_link(root.parent.parent / "current", Path(tx["new" if forward else "old"]))
        return

    stage_dir = Path(tx["staging"])
    live = root / "frontend/dist"
    staged = stage_dir / "release/frontend/dist"
    saved = stage_dir / "old-dist"
    if forward:
        if not tx.get("git_already_at_target"):
            git(root, "merge", "--ff-only", "--no-overwrite-ignore", tx["new"])
        if tx["had_dist"]:
            live.rename(saved)
        staged.rename(live)
        (root / GIT_VENV).symlink_to(Path(tx["python"]).parent.parent, target_is_directory=True)
    else:
        if not tx.get("git_already_at_target") and git_head(root) == tx["new"]:
            git(root, "reset", "--keep", tx["old"])
        if saved.exists() or (not tx["had_dist"] and not staged.exists()):
            if live.exists() and not staged.exists():
                live.rename(staged)
            if saved.exists():
                saved.rename(live)


def target_launch(tx, launch):
    # Always launch via the selected checkout and environment, even if the old
    # standalone server was started from a physical Release path.
    root = Path(tx["new"]) if tx["deploy_mode"] == "release_slot" else Path(tx["root"])
    return {
        **launch,
        "cwd": str(root),
        "argv": [tx["python"], *launch["argv"][1:]],
        "update_env": {
            "PYTHONPATH": str(root),
            "PATH": str(Path(tx["python"]).parent) + os.pathsep + os.getenv("PATH", os.defpath),
        },
    }
