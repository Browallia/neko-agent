import json

import pytest

from scripts import check_guardrails


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def write_versions(root, version, schema, project_version=None):
    write(
        root, "backend/version.py", f"VERSION = {version!r}\nDB_SCHEMA_VERSION = {schema}\n"
    )
    metadata = {"version": version}
    write(root, "frontend/package.json", json.dumps(metadata))
    write(root, "frontend/package-lock.json", json.dumps({**metadata, "packages": {"": metadata}}))
    write(root, "pyproject.toml", f"[project]\nversion = {(project_version or version)!r}\n")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    check_guardrails.git(tmp_path, "init", "-q", "--initial-branch=main")
    write_versions(tmp_path, "1.6.9", 3)
    check_guardrails.git(tmp_path, "add", ".")
    check_guardrails.git(
        tmp_path, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Baseline",
    )
    monkeypatch.setattr(check_guardrails, "ROOT", tmp_path)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    monkeypatch.delenv("NEKO_DESIGN_APPROVED", raising=False)
    return tmp_path


def test_plugin_ids_ignore_comments_docs_tests_and_host_literals(repo):
    write(repo, "backend/example.py", '''"""neko-plugin-documentation"""
# "neko-plugin-comment"
def related():
    """Example: neko-plugin-function-docstring."""
    return "neko-plugin-"
family = f"neko-plugin-family-{slug}"
''')
    write(repo, "backend/plugins/secrets.py", 'legacy = "neko-plugin-custom-providers"')
    write(repo, "backend/runtime/runners.py", 'prefix = "neko-plugin-mcp-"')
    write(repo, "backend/tests/example.py", 'plugin = "neko-plugin-fixture"')
    write(repo, "backend/test_example.py", 'plugin = "neko-plugin-other-fixture"')
    write(repo, "backend/docs/example.py", 'plugin = "neko-plugin-docs"')
    write(repo, "backend/README.md", 'plugin = "neko-plugin-docs"')
    assert list(check_guardrails.check_backend(repo)) == []


def test_plugin_ids_reject_code_literals_and_reuse_of_legacy_id(repo):
    write(
        repo, "backend/example.py",
        'direct = "neko-plugin-weather"\n'
        'route = "/api/plugins/neko-plugin-music/config"\n'
        'escaped = "neko-plugin-\\x61bc"\n'
        'legacy = "neko-plugin-custom-providers"\n'
        'route_with_param = f"/api/plugins/neko-plugin-calendar/{action}"\n',
    )
    assert list(check_guardrails.check_backend(repo)) == [
        f"backend/example.py:{line}: hardcoded external plugin ID {plugin_id!r}"
        for line, plugin_id in enumerate(
            ("neko-plugin-weather", "neko-plugin-music", "neko-plugin-abc",
             "neko-plugin-custom-providers", "neko-plugin-calendar"),
            start=1,
        )
    ]


@pytest.mark.parametrize(
    "name",
    [
        "backend/runtime/aux_llm.py",
        "backend/runtime/runners.py",
        "backend/plugins/new/session.py",
        "backend/agent/runtime_chat.py",
    ],
)
def test_cli_rejects_literal_main_session_outside_main_entrypoint(repo, monkeypatch, capsys, name):
    write(repo, name, "turn = RuntimeTurn(\n    messages=[],\n    main_session=True,\n)\n")
    check_guardrails.git(repo, "add", "--", name)
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    assert check_guardrails.main() == 1
    assert capsys.readouterr().err == f"{name}:3: non-main RuntimeTurn must not set main_session=True\n"


def test_non_main_guard_allows_only_the_exact_main_entrypoint(repo, monkeypatch, capsys):
    source = "turn = RuntimeTurn(messages=[], main_session=True)\n"
    write(repo, "backend/agent/cli_chat.py", source)
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    assert check_guardrails.main() == 0
    assert not capsys.readouterr().err

    name = "backend/agent/cli_chat_split.py"
    write(repo, name, source)
    assert check_guardrails.main() == 1
    assert capsys.readouterr().err == f"{name}:1: non-main RuntimeTurn must not set main_session=True\n"


def test_main_entrypoint_still_checks_plugin_ids(repo):
    name = "backend/agent/cli_chat.py"
    write(repo, name, 'plugin = "neko-plugin-weather"\n')
    assert list(check_guardrails.check_backend(repo)) == [
        f"{name}:1: hardcoded external plugin ID 'neko-plugin-weather'"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "sdk.RuntimeTurn(messages=[], main_session=True)",
        "replace(turn, main_session=True)",
        "dataclasses.replace(turn, main_session=True)",
        'RuntimeTurn(messages=[], **{"main_session": True})',
        'sdk.RuntimeTurn(messages=[], **{"main_session": False, **{"main_session": True}})',
        'replace(turn, **{**options, "main_session": True})',
    ],
)
def test_non_main_guard_rejects_explicit_opt_ins(repo, monkeypatch, capsys, source):
    name = "backend/runtime/runners.py"
    write(repo, name, source)
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    assert check_guardrails.main() == 1
    assert capsys.readouterr().err == f"{name}:1: non-main RuntimeTurn must not set main_session=True\n"


def test_non_main_guard_ignores_non_opt_ins_and_non_production_files(repo, monkeypatch):
    violation = "turn = RuntimeTurn(messages=[], main_session=True)\n"
    write(repo, "backend/tests/helper.py", violation)
    write(repo, "backend/plugins/test_turns.py", violation)
    write(repo, "backend/docs/turns.py", violation)
    write(repo, "backend/plugins/session.py", '''# RuntimeTurn(messages=[], main_session=True)
example = "RuntimeTurn(messages=[], main_session=True)"
other = other_call(main_session=True)
other = other_call(**{"main_session": True})
other = helper.replace(turn, main_session=True)
turn = RuntimeTurn(messages=[])
turn = sdk.RuntimeTurn(messages=[], main_session=False)
turn = replace(turn, main_session=mode)
turn = RuntimeTurn(messages=[], main_session=1)
turn = RuntimeTurn(messages=[], **options)
turn = RuntimeTurn(messages=[], **{"other": True})
turn = RuntimeTurn(messages=[], **{"main_session": "True"})
turn = RuntimeTurn(messages=[], **{"main_session": True, "main_session": False})
turn = RuntimeTurn(messages=[], **{"main_session": True, **{"main_session": False}})
turn = RuntimeTurn(messages=[], **{"main_session": True, **options})
turn = RuntimeTurn(messages=[], **{"main_session": True, key: False})
''')
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    assert check_guardrails.main() == 0


def test_cli_base_ref_still_checks_new_backend_modules(repo, monkeypatch, capsys):
    source = 'turn = sdk.RuntimeTurn(messages=[], **{"main_session": True})\n'
    write(repo, "backend/agent/cli_chat.py", source)
    monkeypatch.setattr("sys.argv", ["check_guardrails.py", "--base-ref", "main"])
    assert check_guardrails.main() == 0
    assert not capsys.readouterr().err

    name = "backend/plugins/session.py"
    write(repo, name, source)
    assert check_guardrails.main() == 1
    assert capsys.readouterr().err == f"{name}:1: non-main RuntimeTurn must not set main_session=True\n"


@pytest.mark.parametrize(
    ("version", "schema", "blocked"),
    [
        ("1.6.9", 3, False),
        ("1.6.9", 4, True),
        ("1.6.8", 4, True),
        ("1.6.9", 2, True),
        ("1.6.10", 4, False),
    ],
)
def test_schema_changes_require_a_higher_version(repo, version, schema, blocked):
    write_versions(repo, version, schema)
    errors = list(check_guardrails.check_versions(repo, "main"))
    assert bool(errors) is blocked
    if blocked:
        assert "Bump VERSION above 1.6.9" in errors[0]
        assert "incompatible database schemas" in errors[0]


def test_local_check_requires_toml_to_match_but_has_no_schema_baseline(repo):
    write_versions(repo, "1.6.9", 4)
    assert list(check_guardrails.check_versions(repo)) == []
    write_versions(repo, "1.6.10", 4, project_version="1.6.9")
    errors = list(check_guardrails.check_versions(repo))
    assert len(errors) == 1
    assert "must match pyproject.toml" in errors[0]


def test_cli_resolves_pr_base_and_fails_if_it_cannot_be_read(repo, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    assert check_guardrails.main() == 1
    assert "refs/remotes/origin/main" in capsys.readouterr().err

    check_guardrails.git(repo, "update-ref", "refs/remotes/origin/main", "main")
    write_versions(repo, "1.6.9", 4)
    assert check_guardrails.main() == 1
    assert "DB_SCHEMA_VERSION changed from 3 to 4" in capsys.readouterr().err

    write_versions(repo, "1.6.10", 4)
    assert check_guardrails.main() == 0


def test_cli_prefers_explicit_base_commit(repo, monkeypatch):
    commit = check_guardrails.git(repo, "rev-parse", "main").strip()
    monkeypatch.setenv("GITHUB_BASE_REF", "missing")
    monkeypatch.setattr("sys.argv", ["check_guardrails.py", "--base-ref", commit])
    assert check_guardrails.main() == 0


@pytest.mark.parametrize("filename,nested", [("package.json", False), ("package-lock.json", False), ("package-lock.json", True)])
def test_frontend_versions_must_match_host(repo, filename, nested):
    path = repo / "frontend" / filename
    metadata = json.loads(path.read_text())
    target = metadata["packages"][""] if nested else metadata
    target["version"] = "0.1.0"
    path.write_text(json.dumps(metadata))
    error, = check_guardrails.check_versions(repo)
    assert filename in error and "0.1.0" in error
    assert ("root package" in error) == nested


@pytest.mark.parametrize(("name", "statement"), [
    ("worker.py", "import backend.agent.cli_chat as cli"),
    ("worker.py", "from backend.agent import cli_chat as cli"),
    ("worker.py", "from backend.agent.cli_chat import stream"),
    ("worker.py", "from ..agent import cli_chat"),
    ("adapters/worker.py", "from ...agent.cli_chat import stream"),
    ("adapters/__init__.py", "from ...agent import cli_chat"),
])
def test_runtime_cannot_import_cli_chat(repo, name, statement):
    path = f"backend/runtime/{name}"
    write(repo, path, "if False:\n    " + statement + "\n")
    assert list(check_guardrails.check_backend(repo)) == [
        f"{path}:2: runtime must not import backend.agent.cli_chat"
    ]


def test_runtime_import_check_ignores_siblings_and_other_packages(repo):
    write(repo, "backend/api/chat.py", "from backend.agent import cli_chat")
    write(repo, "backend/runtime/test_worker.py", "from backend.agent import cli_chat")
    write(repo, "backend/runtime/worker.py", '''from ..agent import tools
import backend.agent.cli_chat_helpers
from .agent import cli_chat
from vendor.backend.agent import cli_chat
example = "from backend.agent import cli_chat"
''')
    assert list(check_guardrails.check_backend(repo)) == []


def commit(repo):
    check_guardrails.git(repo, "add", ".")
    check_guardrails.git(
        repo, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture",
    )


@pytest.mark.parametrize("path", [
    "frontend/src/main.tsx",
    "backend/runtime/subtasks.py",
    "backend/knowledge/dreaming.py",
    "backend/core/storage.py",
    "backend/storage.py",
])
def test_core_file_budget_is_net_and_checks_worktree_changes(repo, path):
    write(repo, path, "# old\n" * 20)
    commit(repo)
    write(repo, path, "# replacement\n" * 70)
    assert list(check_guardrails.check_pr_changes(repo, "main")) == []
    write(repo, path, "# replacement\n" * 71)
    error, = check_guardrails.check_pr_changes(repo, "main")
    assert path in error and "net growth of 51 lines exceeds 50" in error
    assert "Split out a focused module" in error


def test_schema_check_ignores_existing_ddl_but_detects_new_multiline_table(repo):
    path = "backend/migrations/store.sql"
    write(repo, path, "CREATE TABLE IF NOT EXISTS old_table (id INTEGER);\n")
    commit(repo)
    write(repo, path, "create\nTABLE old_table (id INTEGER, label TEXT);\n")
    assert list(check_guardrails.check_pr_changes(repo, "main")) == []
    with (repo / path).open("a", encoding="utf-8") as sql:
        sql.write('create temporary\n table IF NOT EXISTS "new table"\n (id INTEGER);\n')
    error, = check_guardrails.check_pr_changes(repo, "main")
    assert f'{path}:3: added CREATE TABLE for "new table"' in error
    assert "Design Issue" in error and "design-approved" in error


def test_new_embedded_schema_is_detected_without_staging(repo):
    path = "backend/migration.py"
    write(repo, path, 'SCHEMA = """\nCREATE TABLE item AS SELECT 1 AS id;\n"""\n')
    error, = check_guardrails.check_pr_changes(repo, "main")
    assert f"{path}:2: added CREATE TABLE for item" in error


def test_file_rename_with_existing_schema_is_not_new_ddl(repo):
    write(repo, "backend/old.sql", "CREATE TABLE existing (id INTEGER);\n")
    commit(repo)
    check_guardrails.git(repo, "mv", "backend/old.sql", "backend/new schema.sql")
    assert list(check_guardrails.check_pr_changes(repo, "main", pr_gate=True)) == []


def test_pr_net_line_budget_excludes_tests_docs_locks_and_binary(repo):
    write(repo, "backend/removed.py", "# removed\n" * 20)
    commit(repo)
    (repo / "backend/removed.py").unlink()
    for path in ("tests/example.py", "docs/example.sql", "backend/README.md",
                 "frontend/src/example.test.tsx", "frontend/yarn.lock"):
        write(repo, path, "CREATE TABLE example (id INTEGER);\n" * 900)
    (repo / "binary.dat").write_bytes(b"\0\n" * 1000)
    write(repo, "backend/example.py", "# new\n" * 820)
    assert list(check_guardrails.check_pr_changes(repo, "main", pr_gate=True)) == []
    write(repo, "backend/example.py", "# new\n" * 821)
    error, = check_guardrails.check_pr_changes(repo, "main", pr_gate=True)
    assert "801 net non-test code lines (limit: 800)" in error


def test_pr_gate_checks_policy_even_if_only_deleted(repo):
    path = "backend/safety/policy.py"
    write(repo, path, "# baseline\n")
    commit(repo)
    (repo / path).unlink()
    assert list(check_guardrails.check_pr_changes(repo, "main")) == []
    error, = check_guardrails.check_pr_changes(repo, "main", pr_gate=True)
    assert f"{path} changed" in error and "design-approved" in error


def test_design_approval_bypasses_only_review_thresholds(repo, monkeypatch, capsys):
    write(repo, "backend/core/storage.py", '# line\n' * 51 + 'SQL = "CREATE TABLE sample (id INTEGER)"\n')
    write(repo, "backend/safety/policy.py", "# new\n" * 801)
    monkeypatch.setattr("sys.argv", ["check_guardrails.py"])
    assert check_guardrails.main() == 0  # Diff-only rules need a base.
    monkeypatch.setattr("sys.argv", ["check_guardrails.py", "--base-ref", "main", "--pr-gate"])
    monkeypatch.setenv("NEKO_DESIGN_APPROVED", "false")
    assert check_guardrails.main() == 1
    assert capsys.readouterr().err.count("design-approved") == 4
    monkeypatch.setenv("NEKO_DESIGN_APPROVED", "true")
    assert check_guardrails.main() == 0
    write(repo, "backend/runtime/worker.py", "from backend.agent import cli_chat\n")
    write_versions(repo, "1.6.9", 4)
    assert check_guardrails.main() == 1
    error = capsys.readouterr().err
    assert "runtime must not import" in error and "Bump VERSION" in error


def test_pr_diff_uses_merge_base_not_unrelated_changes_on_base_branch(repo):
    check_guardrails.git(repo, "branch", "feature")
    write(repo, "backend/other.py", "# base-only change\n" * 900)
    commit(repo)
    check_guardrails.git(repo, "checkout", "-q", "feature")
    write(repo, "backend/feature.py", "# PR change\n" * 801)
    error, = check_guardrails.check_pr_changes(repo, "main", pr_gate=True)
    assert "801 net non-test code lines" in error
