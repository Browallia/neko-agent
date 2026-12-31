"""Prepare Release slots or a fast-forward of a clean source deployment."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.core import fs_security, i18n
from backend.ops import release, win_junction
from backend.ops.release import UpdateError

GIT_VENV = "frontend/dist/.neko-venv"
GIT_METADATA = "frontend/dist/.neko-release-meta.json"


def manual_update_commands(root, *, mode=None):
    if sys.platform != "win32" or (mode or deployment(root)) == "release_slot":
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


def _windows_slot(root):
    return (
        root.parent.name.lower() == "releases"
        and re.fullmatch("v" + release.VERSION_PATTERN, root.name)
        and not any(fs_security.is_symlink_or_reparse(path) for path in (root.parent, root))
        and root.is_dir() and not os.path.lexists(root / ".git")
        and all((root / name).is_file() for name in ("RELEASE_META.json", "start.ps1"))
    )


def windows_installation(root):
    """Recognize the physical installer layout, even without a current entry."""
    if sys.platform != "win32" or any(fs_security.is_symlink_or_reparse(p) for p in (root, root.parent)):
        return None
    root = root.resolve()
    return root.parent.parent if _windows_slot(root) else None


def recover_current(installation):
    releases = installation / "releases"
    win_junction.recover_junction(
        installation / "current",
        valid_target=lambda root: (
            root.parent == releases and _windows_slot(root)
            and release.venv_python(root / ".venv").is_file()
        ),
    )


def deployment(root):
    if sys.platform == "win32":
        # Accept current itself, but not a linked releases directory or slot.
        resolved = root.resolve() if root.name.lower() == "current" else root
        installation = windows_installation(resolved)
        if installation:
            current = installation / "current"
            if ((win_junction.is_junction(current) or current.is_symlink())
                    and current.resolve() == resolved.resolve()
                    and (root == resolved or root.parent.resolve() == installation)):
                return "release_slot"
        return "external"
    root = root.resolve()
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
    if sys.platform == "win32":
        return win_junction.replace_junction(link, destination)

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
        flags = ["-I"]
        if sys.platform == "win32":
            system = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "OS",
                      "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
            env.update({key: os.environ[key] for key in system if key in os.environ})
            env.update(dict.fromkeys(("USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP"), scratch))
            env["PYTHONUTF8"] = "1"
            flags += ["-X", "utf8"]  # -I ignores PYTHON* environment variables.
        release.run([
            str(python), *flags, "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from backend.app import app; "
            "from backend.version import DB_SCHEMA_VERSION\n"
            "if app.version != sys.argv[2] or DB_SCHEMA_VERSION != int(sys.argv[3]): "
            "raise SystemExit('Release version/schema mismatch')",
            str(project), manifest["version"], str(manifest["db_schema_version"]),
        ], cwd=scratch, env=env, timeout=60, operation="Release preflight")


def stage(root, path, manifest, txid, *, allow_current_commit=False):
    mode = deployment(root)
    if mode == "external":
        require_managed_update(root)
        raise UpdateError("deployment is managed externally")
    root = root.resolve()
    old = git_head(root) if mode == "git" else str(root)
    if mode == "release_slot":
        venvs = root.parent.parent / "venvs"
        if any(path.parent.resolve().is_relative_to(directory.resolve()) for directory in (root.parent, venvs)):
            raise UpdateError("persistent data must be outside the Release slots and dependency cache")
    else:
        venvs = path / "venvs"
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
        if fs_security.is_symlink_or_reparse(venvs):
            raise UpdateError("dependency cache must be a local directory")
        venv = venvs / manifest["deps_sha256"]
        if sys.platform == "win32":
            # The installer keys environments by interpreter as well as dependencies.
            active = (root / ".venv").resolve()
            requirements = root / "requirements.txt"
            if (active.parent == venvs and release.SHA256.fullmatch(active.name)
                    and not fs_security.is_symlink_or_reparse(requirements) and requirements.is_file()
                    and release.digest(requirements) == manifest["deps_sha256"]):
                venv = active
        if sys.platform == "win32" and os.path.lexists(venv) and not (venv / ".neko-ready").is_file():
            # An interrupted install can leave an unsealed cache. Never rebuild
            # it in place if any installed slot still uses it.
            if any((slot / ".venv").resolve() == venv.resolve() for slot in root.parent.glob("v*")):
                raise UpdateError("an installed Release references an incomplete dependency cache")
        python = release.prepare_venv(venv, staged / "requirements.txt")
        changes = {"deploy_mode": mode, "root": str(root), "staging": str(parent), "old": old}
        if mode == "release_slot":
            slot = root.parent / manifest["tag"]
            if os.path.lexists(slot):
                raise UpdateError("target Release slot already exists")
            preflight(staged, python, manifest, path)
            if sys.platform == "win32":
                win_junction.create_junction(staged / ".venv", venv)
            else:
                (staged / ".venv").symlink_to(Path("../..") / "venvs" / venv.name, target_is_directory=True)
            fs_security._retry_sharing(staged.rename, slot)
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
        if mode == "release_slot":
            win_junction.remove_slot(staged)
            fs_security._retry_sharing(parent.rmdir)
        elif not ready:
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
        permitted = {Path(tx["old"]).resolve()}
        if not forward:
            permitted.add(Path(tx["new"]).resolve())
        if actual not in permitted:
            raise UpdateError("current Release slot changed during the update")


def switch(tx, *, forward):
    root = Path(tx["root"])
    if tx["deploy_mode"] == "git":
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


def target_launch(tx, launch, *, forward=True):
    # Launch with the selected code and interpreter, not the updater's inherited
    # PYTHONPATH (which points to the newer slot during a manual rollback).
    root = Path(tx["root"])
    if tx["deploy_mode"] == "release_slot":
        root = Path(tx["new" if forward else "old"])
        python = release.venv_python(root / ".venv")
    else:
        python = Path(tx["python"] if forward else launch["argv"][0])
    env = {
        "PYTHONPATH": str(root),
        "PATH": str(python.parent) + os.pathsep + os.getenv("PATH", os.defpath),
    }
    if sys.platform == "win32":
        env["PYTHONUTF8"] = "1"
    return {**launch, "cwd": str(root), "argv": [str(python), *launch["argv"][1:]], "update_env": env}
