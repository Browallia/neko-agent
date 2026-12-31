"""Validate Windows-managed data without rewriting existing permissions."""

import stat
from pathlib import Path

from backend.core import fs_security

# Workspaces can have their own layout, including versioned links. Do not
# descend into them or unrelated directories in a user-selected data root.
_DATA_TREES = ("memory", "uploads", "media", "reports", "audit", "plugin_secrets")


def _verify(path: Path, *, directory=False) -> None:
    try:
        # A closing SQLite connection may have marked a sidecar for deletion.
        fs_security._retry_sharing(fs_security.verify_private_path, path, secret=False, data=True, is_dir=directory)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Windows data path is not private: {exc}. Move it to a private NTFS location "
            "or correct its ACL before starting Neko."
        ) from exc


def verify_database(path: Path) -> None:
    if fs_security.IS_WINDOWS:
        fs_security.ensure_private_data_root(path.parent)
        for suffix in ("", "-wal", "-shm", "-journal"):
            _verify(path.with_name(path.name + suffix))


def ensure_data_directory(path: Path) -> None:
    # On Windows, mkdir(0700) can add an OWNER RIGHTS ACE rather than the
    # service SID. Create with the host DACL, never rewrite existing grants.
    if not fs_security.IS_WINDOWS:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif path.exists():
        _verify(path, directory=True)
    else:
        fs_security.ensure_private_dir(path)


def prepare_upload_directory(root: Path, day: Path) -> None:
    if fs_security.IS_WINDOWS:
        fs_security.ensure_private_data_root(root)
        ensure_data_directory(day.parent)
    ensure_data_directory(day)


def prepare_data_root(root: Path) -> None:
    if not fs_security.IS_WINDOWS:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return
    fs_security.ensure_private_data_root(root)
    for entry in root.iterdir():
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            _verify(entry)
    pending = [root / name for name in _DATA_TREES]
    while pending:
        directory = pending.pop()
        _verify(directory, directory=True)
        try:
            for entry in directory.iterdir():
                try:
                    info = entry.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry)
                else:
                    _verify(entry)
        except FileNotFoundError:
            continue
