"""Per-command Git view. Never bind a writable common ref or admin directory.

Git needs directory writes for lockfile renames. Give it a disposable admin
view, then import only verified objects, the index and a fast-forward of the
registered task branch. No worker-written config is used by the host.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import zlib
from pathlib import Path

from backend.runtime import task_workspace as ws


def _regular(path):
    if path.resolve() != path or not path.is_file():
        raise PermissionError("Invalid Git metadata")
    return path


MAX_IMPORT = 256 << 20
MAX_OBJECT = 64 << 20
MAX_OBJECTS = 100_000


def _import_pack(source, store, algorithm, remaining, objects_left):
    """Reindex in a clean, disposable Git directory; never trust worker indexes."""
    if _regular(source).stat().st_size > remaining:
        raise PermissionError("Pack exceeds import quota")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_NO_LAZY_FETCH="1",
            GIT_ALLOC_LIMIT=str(MAX_OBJECT),
        )

        def run(*args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL):
            try:
                subprocess.run(
                    ["git", "-c", "core.deltaBaseCacheLimit=16m", *args],
                    cwd=root,
                    env=env,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=True,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                raise PermissionError("Invalid task Git pack") from exc

        run("init", "--bare", "--template=", f"--object-format={algorithm}")
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(store)
        with source.open("rb", buffering=0) as pack:
            header = pack.read(12)
            count = int.from_bytes(header[8:], "big")
            if len(header) != 12 or header[:4] != b"PACK" or count > objects_left:
                raise PermissionError("Invalid pack object count")
            pack.seek(0)
            run("index-pack", "--strict", "--threads=1", "--stdin", stdin=pack)
        del env["GIT_ALTERNATE_OBJECT_DIRECTORIES"]
        total = 0
        with tempfile.TemporaryFile() as sizes:
            run(
                "cat-file",
                "--batch-all-objects",
                "--batch-check=%(objectsize)",
                stdout=sizes,
            )
            sizes.seek(0)
            for line in sizes:
                size = int(line)
                total += size
                if size > MAX_OBJECT or total > remaining:
                    raise PermissionError("Expanded pack exceeds import quota")
        folder = store / "pack"
        if folder.resolve() != folder:
            raise PermissionError("Invalid Git pack store")
        folder.mkdir(exist_ok=True)
        for ext in ("pack", "idx"):
            for file in (root / "objects/pack").glob(f"*.{ext}"):
                import shutil

                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmpfile:
                    tmp_path = Path(tmpfile.name)
                    try:
                        with file.open("rb") as content:
                            shutil.copyfileobj(content, tmpfile)
                        tmpfile.flush()
                        if hasattr(os, "fchmod"):
                            os.fchmod(tmpfile.fileno(), 0o444)
                    except BaseException:
                        tmpfile.close()
                        tmp_path.unlink(missing_ok=True)
                        raise
                try:
                    if not hasattr(os, "fchmod"):
                        os.chmod(tmp_path, 0o444)
                    try:
                        os.link(tmp_path, folder / file.name)
                    except FileExistsError:
                        pass
                finally:
                    if not hasattr(os, "fchmod"):
                        try:
                            os.chmod(tmp_path, 0o600)
                        except OSError:
                            pass
                    tmp_path.unlink(missing_ok=True)
        return max(total, source.stat().st_size), count


def _import_object(source, store, algorithm, remaining):
    # Verify the object name and content before installing it, create-only.
    name = source.parent.name + source.name
    if _regular(source).stat().st_size > min(remaining, MAX_OBJECT):
        raise PermissionError("Git object exceeds import quota")
    data = source.read_bytes()
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, min(remaining, MAX_OBJECT) + 1)
    header, sep, body = raw.partition(b"\0")
    if (
        len(raw) > min(remaining, MAX_OBJECT)
        or not decoder.eof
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
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(tmp.fileno(), 0o444)
        except BaseException:
            tmp.close()
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        if not hasattr(os, "fchmod"):
            os.chmod(tmp_path, 0o444)
        try:
            os.link(tmp_path, folder / name[2:])
        except FileExistsError:
            pass
    finally:
        if not hasattr(os, "fchmod"):
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)

    return max(len(raw), len(data))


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
            GIT_AUTHOR_NAME="Neko Worker",
            GIT_AUTHOR_EMAIL="worker@example.invalid",
            GIT_COMMITTER_NAME="Neko Worker",
            GIT_COMMITTER_EMAIL="worker@example.invalid",
            GIT_DIR=str(self.root),
            GIT_WORK_TREE=str(base),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(self.objects),
            GIT_ALLOW_PROTOCOL="",
        )

    def publish(self):
        ref = self.root / self.ref
        if ref.exists():
            new = _regular(ref).read_text().strip()
        else:
            new = ""
            try:
                with _regular(self.root / "packed-refs").open() as refs:
                    for line in refs:
                        oid, _, name = line.rstrip("\r\n").partition(" ")
                        if name == self.ref:
                            new = oid
                            break
            except FileNotFoundError as exc:
                raise PermissionError("Missing packed refs") from exc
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
                remaining = MAX_IMPORT
                objects_left = MAX_OBJECTS
                for source in (self.root / "objects").glob("??/*"):
                    if re.fullmatch("[0-9a-f]{2}", source.parent.name) and re.fullmatch(
                        "[0-9a-f]+", source.name
                    ):
                        if not objects_left:
                            raise PermissionError("Git object count exceeds import quota")
                        objects_left -= 1
                        remaining -= _import_object(
                            source, self.objects, algorithm, remaining
                        )
                for source in (self.root / "objects/pack").glob("*.pack"):
                    used, count = _import_pack(
                        source, self.objects, algorithm, remaining, objects_left
                    )
                    remaining -= used
                    objects_left -= count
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
