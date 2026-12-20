import os
from datetime import UTC, datetime
from importlib import import_module

import pytest
from fastapi.testclient import TestClient

from backend.api.artifacts import MAX_MARKDOWN_BYTES
from backend.core import config

app_module = import_module("backend.app")


@pytest.fixture
def artifact_api(tmp_path, monkeypatch):
    project = tmp_path / "project"
    home = tmp_path / ".personal-agent"
    for folder in (project / "docs", home / "reports", home / "memory"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(config, "PROJECT_ROOT", project)
    monkeypatch.setattr(config, "ROOT", home)
    monkeypatch.setattr(app_module, "TOKEN", "test-artifact-token")
    client = TestClient(app_module.app)

    def read(path, authenticated=True):
        headers = {"Authorization": "Bearer test-artifact-token"} if authenticated else {}
        return client.get("/api/artifacts/markdown", params={"path": str(path)}, headers=headers)

    return read, project, home


def test_markdown_artifact_reads_whitelisted_paths(artifact_api, monkeypatch):
    read, project, home = artifact_api
    monkeypatch.setenv("HOME", str(home.parent))
    for path, request_path in [
        (project / "docs" / "设计.MD", "docs/设计.MD"),
        (project / "README.md", project / "README.md"),
        (home / "reports" / "report.md", "~/.personal-agent/reports/report.md"),
        (home / "memory" / "note.md", home / "memory" / "note.md"),
    ]:
        content = "# 预览\n"
        path.write_text(content, encoding="utf-8")
        assert read(request_path, authenticated=False).status_code == 401
        response = read(request_path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "path": path.relative_to(home if path.is_relative_to(home) else project).as_posix(),
            "name": path.name,
            "content": content,
            "size": len(content.encode()),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(),
            "truncated": False,
        }


def test_markdown_artifact_does_not_fall_back_to_project_data_paths(artifact_api):
    read, project, home = artifact_api
    for folder, name in (("memory", "behavior.md"), ("reports", "test.md")):
        home_path = home / folder / name
        project_path = project / folder / name
        project_path.parent.mkdir()
        home_path.write_text("# home", encoding="utf-8")
        project_path.write_text("# project", encoding="utf-8")

        response = read(f"{folder}/{name}")
        assert response.status_code == 200
        assert response.json()["path"] == f"{folder}/{name}"
        assert response.json()["content"] == "# home"

        home_path.unlink()
        response = read(f"{folder}/{name}")
        assert response.status_code == 404
        assert read(project_path).status_code == 403
        alias = project / "docs" / name
        alias.symlink_to(project_path)
        assert read(alias).status_code == 403


def test_markdown_artifact_denies_relative_home_sensitive_paths(artifact_api):
    read, _, home = artifact_api
    (home / ".live_token").write_text("private")
    (home / "memory" / "secrets.md").write_text("private")
    for path in ("memory/../.live_token", "memory/secrets.md"):
        assert read(path).status_code == 403, path


def test_markdown_artifact_denies_outside_and_sensitive_paths(artifact_api):
    read, project, home = artifact_api
    outside = project.parent / "outside.md"
    outside.write_text("private")
    (project / "docs" / "escape.md").symlink_to(outside)
    (project / "docs" / "outside-dir").symlink_to(outside.parent)
    (home / "reports").rmdir()
    (home / "reports").symlink_to(outside.parent)
    secret = project / ".env"
    secret.write_text("private")
    (project / "docs" / "alias.md").symlink_to(secret)
    for path in [
        "../outside.md",
        "docs/../README.md",
        outside,
        "docs/escape.md",
        "docs/outside-dir/outside.md",
        "docs/alias.md",
        "docs/secrets.md",
        "docs/.env.md",
        home / "outside.md",
        home / "reports" / "outside.md",
    ]:
        assert read(path).status_code == 403, path
    assert read(".env").status_code == 400
    assert read(".").status_code == 400
    assert read("docs/" + "x" * 300 + ".md").status_code == 400
    assert read("docs/missing.md").status_code == 404


def test_markdown_artifact_accepts_internal_links_and_only_regular_files(artifact_api):
    read, project, _ = artifact_api
    (project / "README.md").write_text("# readme")
    (project / "docs" / "readme.md").symlink_to("../README.md")
    (project / "docs" / "directory.md").mkdir()
    os.mkfifo(project / "docs" / "pipe.md")
    payload = read("docs/readme.md").json()
    assert (payload["path"], payload["name"], payload["content"]) == ("README.md", "README.md", "# readme")
    assert read("docs/directory.md").status_code == 403
    assert read("docs/pipe.md").status_code == 403


def test_markdown_artifact_truncates_at_a_utf8_character_boundary(artifact_api):
    read, project, _ = artifact_api
    path = project / "docs" / "large.md"
    prefix = b"x" * (MAX_MARKDOWN_BYTES - 1)
    path.write_bytes(prefix + "字".encode())
    response = read(path)
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert response.json()["size"] == MAX_MARKDOWN_BYTES + 2
    assert response.json()["content"] == prefix.decode()


def test_markdown_artifact_reads_immutable_raw_and_redacts_credentials(artifact_api):
    read, _, home = artifact_api
    raw = home / "memory" / "raw" / "12-abcd.md"
    raw.parent.mkdir()
    raw.write_text("### 原始记录\n\nToken: Abc9xK2mP7q\n", encoding="utf-8")
    raw.chmod(0o444)
    payload = read("memory/raw/12-abcd.md").json()
    assert payload["path"] == "memory/raw/12-abcd.md"
    assert "Abc9xK2mP7q" not in payload["content"]
    assert "### 原始记录" in payload["content"]

@pytest.mark.parametrize("name", ["secret-management.md", "credential-audit.md", "sqlite-migration.md"])
def test_markdown_preview_allows_technical_documentation(artifact_api, name):
    read, project, _ = artifact_api
    prose = "1. 应用密码：打开设置\n配置 token：200k"
    (project / "docs" / name).write_text(prose + "\n密码是 Abc!9xK2mP7q\n", encoding="utf-8")
    response = read(f"docs/{name}")
    assert response.status_code == 200
    assert response.json()["content"] == prose + "\n密码是 [已隐藏]\n"


def test_markdown_preview_rejects_private_directories(artifact_api):
    read, project, _ = artifact_api
    folder = project / "docs" / "plugin_secrets"
    folder.mkdir()
    (folder / "report.md").write_text("private")
    assert read("docs/plugin_secrets/report.md").status_code == 403
