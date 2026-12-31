"""Resolve Windows Copilot shims as data. Never run a batch interpreter."""

import json
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from backend.core import fs_security

_PACKAGE = Path("@github", "copilot")
_STATIC_COMMAND = re.compile(
    r'@?(?:(?P<node>node(?:\.exe)?|"%~dp0\\?node\.exe")\s+)?"(?P<target>[^"]+)"\s+%\*',
    re.IGNORECASE,
)


@contextmanager
def _trusted_windows_file(path: Path, *, root: Path | None = None):
    if root is None:
        opened = os.fdopen(fs_security.open_regular_nofollow(path, share_delete=False), "rb")
    else:
        opened = fs_security.open_confined_regular(root, path.relative_to(root))
    with opened as handle:
        fs_security.verify_trusted_executable_path(path, fd=handle.fileno(), root=root)
        yield handle


def _read_launcher(root: Path, relative: Path) -> str:
    with _trusted_windows_file(root / relative, root=root) as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise ValueError("Oversized Copilot launcher")
    return data.decode("utf-8-sig")


def _relative_path(raw: str) -> Path:
    path = PureWindowsPath(raw)
    if (
        not path.parts
        or path.anchor
        or any(
            part.endswith((".", " ")) or ":" in part or "%" in part
            for part in path.parts
        )
    ):
        raise ValueError("Invalid Copilot entry point")
    return Path(*path.parts)


def _entry_point(root: Path, shim: Path) -> tuple[Path, Path]:
    script = _read_launcher(root, shim)
    if shim.stem.lower() == "copilot":
        # npm generates multi-line, version-dependent batch code. Use only
        # the package's own loader or its declared bin, never those commands.
        base, package_dir = root, Path("node_modules") / _PACKAGE
        if root.name.lower() == ".bin" and root.parent.name.lower() == "node_modules":
            base, package_dir = root.parent, _PACKAGE
        loader = package_dir / "npm-loader.js"
        if os.path.lexists(base / loader):
            return base, loader
        if os.path.lexists(base / package_dir / "package.json"):
            package = json.loads(_read_launcher(base, package_dir / "package.json"))
            if (
                not isinstance(package, dict)
                or package.get("name") != "@github/copilot"
            ):
                raise ValueError("Unexpected package")
            entry = package.get("bin")
            if isinstance(entry, dict):
                entry = entry.get("copilot")
            if not isinstance(entry, str):
                raise ValueError("Missing Copilot entry point")
            return base, package_dir / _relative_path(entry)

    # Accept only one literal forwarder confined to its own installation.
    lines = [s.strip() for s in script.splitlines() if s.strip()]
    if lines and lines[0].lower() in ("@echo off", "echo off"):
        lines.pop(0)
    match = _STATIC_COMMAND.fullmatch(lines[0]) if len(lines) == 1 else None
    if not match:
        raise ValueError("Unsupported Copilot shim")
    raw = match["target"]
    if raw.lower().startswith("%~dp0"):
        raw = raw[5:].removeprefix("\\")
    else:
        raw = str(Path(raw).relative_to(root))
    target = _relative_path(raw)
    if bool(match["node"]) == (target.suffix.lower() == ".exe"):
        raise ValueError("Unexpected Copilot interpreter")
    return root, target


def resolve_shim(exe: Path, search_path: str) -> list[str]:
    root = exe.absolute().parent
    base, target = _entry_point(root, Path(exe.name))
    with _trusted_windows_file(base / target, root=base):
        if target.name.lower() == "copilot.exe":
            return [str(base / target)]
        if target.suffix.lower() not in (".js", ".mjs", ".cjs"):
            raise ValueError("Unsupported Copilot entry point")
    node = root / "node.exe"
    if not os.path.lexists(node):
        node = Path(shutil.which("node.exe", path=search_path) or "")
    if not node.is_absolute() or node.name.lower() != "node.exe":
        raise ValueError("Missing Node executable")
    with _trusted_windows_file(node):
        return [str(node), str(base / target)]
