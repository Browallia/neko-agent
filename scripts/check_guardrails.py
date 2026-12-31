"""Check host architecture, version metadata, and PR design boundaries."""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from collections import Counter
from importlib.util import resolve_name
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
CLI_CHAT_MODULE = "backend.agent.cli_chat"
CORE_FILES = {
    "frontend/src/main.tsx",
    "backend/runtime/subtasks.py",
    "backend/knowledge/dreaming.py",
    "backend/core/storage.py",
    "backend/storage.py",  # Also cover the old location if reintroduced.
}
CORE_GROWTH_LIMIT = 50
PR_GROWTH_LIMIT = 800
LOCKFILES = {
    "npm-shrinkwrap.json", "package-lock.json", "pnpm-lock.yaml",
    "Pipfile.lock", "uv.lock", "poetry.lock", "yarn.lock", "bun.lockb",
}
DESIGN_GUIDANCE = (
    "Open a short Design Issue first: explain who owns the state and why existing "
    "primitives cannot be reused. After review, ask a maintainer to add `design-approved`."
)
CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r'(?P<name>(?:[\w.]|"[^"\n]+"|`[^`\n]+`|\[[^\]\n]+\])+)(?=\s*\(|\s+AS\b)',
    re.IGNORECASE,
)


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, encoding="utf-8", errors="surrogateescape"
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
            or not path_is_regular(path)
        ):
            continue
        nodes = list(ast.walk(ast.parse(path.read_bytes(), filename=name)))
        yield from check_plugin_ids(name, nodes)
        if relative.parts[:2] == ("backend", "runtime"):
            yield from check_runtime_imports(name, nodes)
        if name not in MAIN_TURN_ENTRYPOINTS:
            yield from check_non_main_turns(name, nodes)


def check_runtime_imports(name, nodes):
    package = ".".join(Path(name).parts[:-1])
    for node in nodes:
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = resolve_name("." * node.level + module, package)
                except ImportError:
                    continue  # An invalid relative import cannot target this module.
            imports = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        else:
            continue
        if any(target == CLI_CHAT_MODULE or target.startswith(CLI_CHAT_MODULE + ".") for target in imports):
            yield f"{name}:{node.lineno}: runtime must not import {CLI_CHAT_MODULE}"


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


def production_file(name):
    path = Path(name)
    return not (
        EXCLUDED_DIRS.intersection(path.parts[:-1])
        or path.name.startswith("test_")
        or re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", path.name)
        or path.suffix.lower() in {".md", ".mdx", ".rst", ".lock"}
        or path.name in LOCKFILES
    )


def diff_numstat(root, base):
    fields = iter(git(root, "diff", "--numstat", "-z", "--find-renames", "--no-ext-diff",
                      "--no-textconv", base, "--").split("\0"))
    for field in fields:
        if not field:
            break
        added, removed, name = field.split("\t", 2)
        old, new = (name, name) if name else (next(fields), next(fields))
        yield old, new, added, removed


def check_pr_changes(root, base_ref, *, design_approved=False, pr_gate=False):
    """Compare the merge base with the worktree (including new, untracked files)."""
    base = git(root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").strip()
    base = git(root, "merge-base", base, "HEAD").strip()
    if design_approved:
        return
    baseline_paths = set(git(root, "ls-tree", "-rz", "--name-only", base).split("\0"))
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    changes = list(diff_numstat(root, base))
    for name in filter(None, untracked):
        if production_file(name) and path_is_regular(root / name):
            content = (root / name).read_bytes()
            changes.append((None, name, "-" if b"\0" in content else str(line_count(content)), "0"))

    net = 0
    for old, new, added, removed in changes:
        if pr_gate and "backend/safety/policy.py" in (old, new):
            yield f"backend/safety/policy.py changed. {DESIGN_GUIDANCE}"
        old_code = bool(old and production_file(old))
        new_code = production_file(new)
        if added == "-" or not (old_code or new_code):
            continue
        growth = int(added) - int(removed)
        if new in CORE_FILES and growth > CORE_GROWTH_LIMIT:
            yield (
                f"{new}: net growth of {growth} lines exceeds {CORE_GROWTH_LIMIT}. "
                "Split out a focused module instead of growing this core file. " + DESIGN_GUIDANCE
            )
        before = git(root, "show", f"{base}:{old}") if old_code and old in baseline_paths else ""
        after = (root / new).read_bytes().decode("utf-8", errors="replace") if (
            new_code and path_is_regular(root / new)
        ) else ""
        if old_code == new_code or old is None:
            net += growth
        else:  # Moving code across a test/docs boundary adds/removes the whole file.
            net += line_count(after) - line_count(before)
        existing = Counter(table_name(match) for match in CREATE_TABLE.finditer(before))
        for match in CREATE_TABLE.finditer(after):
            name = table_name(match)
            if existing[name]:
                existing[name] -= 1
            else:
                line = after.count("\n", 0, match.start()) + 1
                yield f"{new}:{line}: added CREATE TABLE for {match['name']}. {DESIGN_GUIDANCE}"
    if pr_gate and net > PR_GROWTH_LIMIT:
        yield f"PR adds {net} net non-test code lines (limit: {PR_GROWTH_LIMIT}). {DESIGN_GUIDANCE}"


def table_name(match):
    # Quoting and case alone do not introduce a new SQLite table.
    return match["name"].translate(str.maketrans("", "", '"`[]')).casefold()


def line_count(content):
    newline = b"\n" if isinstance(content, bytes) else "\n"
    return content.count(newline) + bool(content and not content.endswith(newline))


def path_is_regular(path):
    return not path.is_symlink() and path.is_file()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", help="Git branch, ref, or commit for the PR base")
    parser.add_argument("--pr-gate", action="store_true", help="also enforce PR size and safety-policy review")
    args = parser.parse_args()
    base_ref = args.base_ref
    if not base_ref and (branch := os.environ.get("GITHUB_BASE_REF")):
        base_ref = f"refs/remotes/origin/{branch}"

    if args.pr_gate and not base_ref:
        parser.error("--pr-gate requires a PR base ref")

    try:
        errors = [
            *check_versions(ROOT, base_ref),
            *check_backend(ROOT),
        ]
        if base_ref:
            errors.extend(check_pr_changes(
                ROOT, base_ref, pr_gate=args.pr_gate,
                design_approved=os.environ.get("NEKO_DESIGN_APPROVED") == "true",
            ))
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
