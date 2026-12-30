"""Check Python plugin literals, non-main runtime turns, and host version metadata."""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from backend.ops.release import version_key

ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = "backend/version.py"
PLUGIN_ID = re.compile(r"(?<![\w-])neko-plugin-[a-z0-9-]{1,36}(?![\w-])", re.ASCII)
ALLOWED_LITERALS = {
    # Keep the legacy credential redaction namespace working on plugin removal.
    "backend/plugins/secrets.py": {"neko-plugin-custom-providers"},
    # Host-owned temporary directory prefix.
    "backend/runtime/runners.py": {"neko-plugin-mcp-"},
}
EXCLUDED_DIRS = {"test", "tests", "docs", "__tests__"}
# Only the host CLI chat entry point may opt into resident main chat slots.
MAIN_TURN_ENTRYPOINTS = {"backend/agent/cli_chat.py"}


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def check_backend(root):
    """Scan tracked and new production Python sources, regardless of the PR base."""
    files = git(
        root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "backend"
    )
    for name in sorted(set(files.split("\0"))):
        relative = Path(name)
        path = root / relative
        if (
            relative.suffix != ".py"
            or EXCLUDED_DIRS.intersection(relative.parts[:-1])
            or relative.name.startswith("test_")
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        nodes = list(ast.walk(ast.parse(path.read_bytes(), filename=name)))
        yield from check_plugin_ids(name, nodes)
        if name not in MAIN_TURN_ENTRYPOINTS:
            yield from check_non_main_turns(name, nodes)


def check_plugin_ids(name, nodes):
    docstrings = {
        node.body[0].value
        for node in nodes
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and ast.get_docstring(node, clean=False) is not None
    }
    # A fragment ending at an interpolation boundary is not a complete ID.
    template_prefixes = {
        fragment
        for node in nodes
        if isinstance(node, ast.JoinedStr)
        for fragment, following in zip(node.values, node.values[1:], strict=False)
        if isinstance(fragment, ast.Constant) and isinstance(following, ast.FormattedValue)
    }
    allowed = ALLOWED_LITERALS.get(name, ())
    for node in nodes:
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node not in docstrings
            and node.value not in allowed
        ):
            for match in PLUGIN_ID.finditer(node.value):
                if node in template_prefixes and match.end() == len(node.value):
                    continue
                yield f"{name}:{node.lineno}: hardcoded external plugin ID {match[0]!r}"


def is_turn_call(func):
    # Match canonical spellings, not arbitrary methods named replace.
    if isinstance(func, ast.Name):
        return func.id in {"RuntimeTurn", "replace"}
    if isinstance(func, ast.Attribute):
        return func.attr == "RuntimeTurn" or (
            func.attr == "replace"
            and isinstance(func.value, ast.Name)
            and func.value.id == "dataclasses"
        )
    return False


def literal_main_session(mapping, current=None):
    """Find the effective value in a dict literal without guessing dynamic keys."""
    for key, value in zip(mapping.keys, mapping.values, strict=True):
        if key is None and isinstance(value, ast.Dict):
            current = literal_main_session(value, current)
        elif not isinstance(key, ast.Constant):
            # A dynamic key or unpack may overwrite the previously seen value.
            current = None
        elif key.value == "main_session":
            current = value
    return current


def check_non_main_turns(name, nodes):
    """Reject literal opt-ins on RuntimeTurn constructors and dataclass replacements."""
    for node in nodes:
        if not isinstance(node, ast.Call) or not is_turn_call(node.func):
            continue
        for keyword in node.keywords:
            if keyword.arg == "main_session":
                value = keyword.value
            elif keyword.arg is None and isinstance(keyword.value, ast.Dict):
                value = literal_main_session(keyword.value)
            else:
                continue
            if isinstance(value, ast.Constant) and value.value is True:
                line = keyword.lineno if keyword.arg else value.lineno
                yield f"{name}:{line}: non-main RuntimeTurn must not set main_session=True"


def read_versions(source, label):
    values = {}
    for node in ast.parse(source, filename=label).body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in {"VERSION", "DB_SCHEMA_VERSION"}:
                if target.id in values or not isinstance(node.value, ast.Constant):
                    raise ValueError(f"{label}: {target.id} must have one literal assignment")
                values[target.id] = node.value.value
    if not isinstance(values.get("VERSION"), str) or type(values.get("DB_SCHEMA_VERSION")) is not int:
        raise ValueError(f"{label}: expected string VERSION and integer DB_SCHEMA_VERSION")
    return values["VERSION"], values["DB_SCHEMA_VERSION"]


def check_versions(root, base_ref=None):
    version, schema = read_versions((root / VERSION_FILE).read_bytes(), VERSION_FILE)
    with (root / "pyproject.toml").open("rb") as project:
        project_version = tomllib.load(project).get("project", {}).get("version")
    if version != project_version:
        yield (
            f"{VERSION_FILE}: VERSION {version!r} must match "
            f"pyproject.toml [project].version {project_version!r}"
        )
    package = json.loads((root / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "frontend/package-lock.json").read_text(encoding="utf-8"))
    for label, metadata in (
        ("frontend/package.json", package),
        ("frontend/package-lock.json", lock),
        ("frontend/package-lock.json root package", lock.get("packages", {}).get("", {})),
    ):
        if metadata.get("version") != version:
            yield f"{VERSION_FILE}: VERSION {version!r} must match {label} version {metadata.get('version')!r}"
    if base_ref:
        commit = git(root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").strip()
        label = f"{base_ref}:{VERSION_FILE}"
        base_version, base_schema = read_versions(git(root, "show", f"{commit}:{VERSION_FILE}"), label)
        if schema != base_schema and version_key(version) <= version_key(base_version):
            yield (
                f"{VERSION_FILE}: DB_SCHEMA_VERSION changed from {base_schema} to {schema}. "
                f"Bump VERSION above {base_version} in {VERSION_FILE} and pyproject.toml "
                "so incompatible database schemas never share a host version."
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", help="Git branch, ref, or commit for the PR base")
    args = parser.parse_args()
    base_ref = args.base_ref
    if not base_ref and (branch := os.environ.get("GITHUB_BASE_REF")):
        base_ref = f"refs/remotes/origin/{branch}"

    try:
        errors = [
            *check_versions(ROOT, base_ref),
            *check_backend(ROOT),
        ]
    except subprocess.CalledProcessError as exc:
        errors = [f"Git could not read guardrail inputs (base {base_ref!r}): {exc.stderr.strip()}"]
    except (OSError, SyntaxError, ValueError) as exc:
        errors = [str(exc)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Backend guardrails passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
