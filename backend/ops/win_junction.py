"""Replace Windows directory junctions without traversing their targets."""

import os
import shutil
import stat
import uuid

from backend.core.fs_security import _retry_sharing, is_symlink_or_reparse
from backend.ops.release import UpdateError


def is_junction(path):
    try:
        tag = getattr(path.lstat(), "st_reparse_tag", None)
        return tag is not None and tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except FileNotFoundError:
        return False


def create_junction(link, target):
    import _winapi

    _retry_sharing(_winapi.CreateJunction, str(target.resolve(strict=True)), str(link))


def _detach(path):
    if is_junction(path):
        _retry_sharing(os.rmdir, path)
    elif path.is_symlink():
        _retry_sharing(path.unlink)
    elif is_symlink_or_reparse(path):
        raise UpdateError("unexpected reparse point in Release layout")


def replace_junction(link, destination):
    destination = destination.resolve(strict=True)
    had_link = is_junction(link) or link.is_symlink()
    if os.path.lexists(link) and not had_link:
        raise UpdateError("refusing to replace a non-link Release entry")
    if had_link and link.resolve() == destination:
        return
    suffix = f"{os.getpid()}.{uuid.uuid4().hex}"
    candidate = link.with_name(f".{link.name}.next.{suffix}")
    backup = link.with_name(f".{link.name}.prev.{suffix}")
    try:
        create_junction(candidate, destination)
        if not is_junction(candidate) or candidate.resolve(strict=True) != destination:
            raise UpdateError("could not verify the staged junction")
        if had_link:
            _retry_sharing(link.rename, backup)
        promoted = False
        try:
            _retry_sharing(candidate.rename, link)
            promoted = True
            if not is_junction(link) or link.resolve(strict=True) != destination:
                raise UpdateError("could not verify the active junction")
            _detach(backup)
        except BaseException:
            if promoted:
                _detach(link)
            if had_link:
                _retry_sharing(backup.rename, link)
            raise
    finally:
        _detach(candidate)


def recover_junction(link, *, valid_target):
    """Recover a missing current from a verified backup, under the installation update lock."""
    backups = list(link.parent.glob(f".{link.name}.prev.*"))
    backups.append(link.with_name(f".{link.name}.prev"))  # Older installer layout.

    def valid(path):
        if not (is_junction(path) or path.is_symlink()):
            return False
        try:
            return valid_target(path.resolve(strict=True))
        except (OSError, RuntimeError):
            return False

    if not os.path.lexists(link):
        candidates = [path for path in backups if valid(path)]
        if candidates:
            latest = max(candidates, key=lambda path: path.lstat().st_mtime_ns)
            _retry_sharing(latest.rename, link)
    if valid(link):
        for path in [*backups, *link.parent.glob(f".{link.name}.next.*")]:
            _detach(path)


def remove_slot(slot):
    """Detach the shared venv and any switch remnants before deleting a slot."""
    if is_symlink_or_reparse(slot):
        raise UpdateError("refusing to remove a linked Release slot")
    if not os.path.lexists(slot):
        return
    for path in [slot / ".venv", slot / "..venv.prev", *slot.glob("..venv.prev.*"), *slot.glob("..venv.next.*")]:
        _detach(path)
    _retry_sharing(shutil.rmtree, slot)
