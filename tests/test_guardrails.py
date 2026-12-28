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
    assert list(check_guardrails.check_plugin_ids(repo)) == []


def test_plugin_ids_reject_code_literals_and_reuse_of_legacy_id(repo):
    write(
        repo, "backend/example.py",
        'direct = "neko-plugin-weather"\n'
        'route = "/api/plugins/neko-plugin-music/config"\n'
        'escaped = "neko-plugin-\\x61bc"\n'
        'legacy = "neko-plugin-custom-providers"\n'
        'route_with_param = f"/api/plugins/neko-plugin-calendar/{action}"\n',
    )
    assert list(check_guardrails.check_plugin_ids(repo)) == [
        f"backend/example.py:{line}: hardcoded external plugin ID {plugin_id!r}"
        for line, plugin_id in enumerate(
            ("neko-plugin-weather", "neko-plugin-music", "neko-plugin-abc",
             "neko-plugin-custom-providers", "neko-plugin-calendar"),
            start=1,
        )
    ]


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
