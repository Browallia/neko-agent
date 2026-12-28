"""Per-command Git view. Never bind a writable common ref or admin directory.

Git needs directory writes for lockfile renames. Give it a disposable admin
view, then import only loose objects, the index and a fast-forward of the
registered task branch. No worker-written config is used by the host.
"""

import hashlib
import json
import os
import re
import tempfile
import zlib
from pathlib import Path

from backend.runtime import task_workspace as ws


def _regular(path):
    if path.resolve() != path or not path.is_file():
        raise PermissionError("Invalid Git metadata")
    return path


def _import_object(source, store, algorithm):
    # Verify the object name and content before installing it, create-only.
    name = source.parent.name + source.name
    data = _regular(source).read_bytes()
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, 128 * 1024 * 1024)
    header, sep, body = raw.partition(b"\0")
    if (
        not decoder.eof
        or decoder.unused_data
        or not sep
        or header.split(b" ")[0] not in (b"blob", b"tree", b"commit", b"tag")
        or header.partition(b" ")[2] != str(len(body)).encode()
        or hashlib.new(algorithm, raw).hexdigest() != name
    ):
        raise PermissionError("Invalid Git object")
    folder = store / name[:2]
    if folder.resolve() != folder:
        raise PermissionError("Invalid Git object store")
    folder.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o444)
        try:
            os.link(tmp.name, folder / name[2:])
        except FileExistsError:
            pass


class GitView:
    def __init__(self, base, admin, scratch):
        pointer = _regular(base / ".git").read_text().rstrip("\r\n")
        if (
            not pointer.startswith("gitdir: ")
            or (base / pointer[8:]).resolve() != admin
        ):
            raise PermissionError("Git worktree pointer mismatch")
        self.binding = json.loads(_regular(admin / ws._OWNER).read_text())
        if self.binding.get("git_dir") != str(admin) or ws.validate(
            self.binding
        ) != str(base):
            raise PermissionError("Unregistered Git worktree")
        self.base, self.admin = base, admin
        self.objects = admin.parent.parent / "objects"
        if self.objects.resolve() != self.objects or not self.objects.is_dir():
            raise PermissionError("Invalid Git object store")
        self.head = ws._git(base, "rev-parse", "HEAD")
        self.ref = "refs/heads/" + self.binding["branch"]
        self.root = Path(scratch).resolve() / "task-git"
        (self.root / "objects").mkdir(parents=True)
        (self.root / self.ref).parent.mkdir(parents=True)
        (self.root / self.ref).write_text(self.head + "\n")
        (self.root / "HEAD").write_text(f"ref: {self.ref}\n")
        if len(self.head) == 64:
            (self.root / "config").write_text(
                "[core]\nrepositoryformatversion=1\n[extensions]\nobjectformat=sha256\n"
            )
        self.index = _regular(admin / "index").read_bytes()
        (self.root / "index").write_bytes(self.index)
        self.env = dict(
            GIT_DIR=str(self.root),
            GIT_WORK_TREE=str(base),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(self.objects),
            GIT_ALLOW_PROTOCOL="",
        )

    def publish(self):
        new = _regular(self.root / self.ref).read_text().strip()
        if (
            not ws._OID.fullmatch(new)
            or len(new) != len(self.head)
            or _regular(self.root / "HEAD").read_text().strip() != f"ref: {self.ref}"
        ):
            raise PermissionError("Task branch switch is not permitted")
        staged = _regular(self.root / "index").read_bytes()
        algorithm = "sha256" if len(new) == 64 else "sha1"
        if new == self.head and staged == self.index:
            return
        size = hashlib.new(algorithm).digest_size
        if (
            not staged.startswith(b"DIRC")
            or len(staged) < size + 12
            or hashlib.new(algorithm, staged[:-size]).digest() != staged[-size:]
        ):
            raise PermissionError("Invalid task index")
        if ws.validate(self.binding) != str(self.base):
            raise PermissionError("Git worktree changed")
        lock = self.admin / "index.lock"
        with lock.open("xb") as output:
            try:
                if (
                    _regular(self.admin / "index").read_bytes() != self.index
                    or ws._git(self.base, "rev-parse", "HEAD") != self.head
                ):
                    raise PermissionError("Git index or HEAD changed concurrently")
                for source in (self.root / "objects").glob("??/*"):
                    if re.fullmatch("[0-9a-f]{2}", source.parent.name) and re.fullmatch(
                        "[0-9a-f]+", source.name
                    ):
                        _import_object(source, self.objects, algorithm)
                output.write(staged)
                output.flush()
                if new != self.head:
                    ws._git(self.base, "merge-base", "--is-ancestor", self.head, new)
                    ws._git(
                        self.base,
                        "update-ref",
                        "-m",
                        "task commit",
                        self.ref,
                        new,
                        self.head,
                    )
                lock.replace(self.admin / "index")
            except BaseException:
                lock.unlink(missing_ok=True)
                raise
