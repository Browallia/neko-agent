import hashlib
import json
import subprocess
import sys
import tarfile
from io import BytesIO
from pathlib import Path

import pytest

from backend import version
from backend.ops import server_runtime
from backend.plugins import manifest as plugin_manifest
from scripts import build_release

ROOT = Path(__file__).resolve().parents[1]
TAG = f"v{version.VERSION}"


def test_build_id_precedence_and_fallback(tmp_path):
    release = tmp_path / "RELEASE_META.json"
    index = tmp_path / "frontend/dist/index.html"
    assert version.build_id(tmp_path) == f"{version.VERSION}+source"
    index.parent.mkdir(parents=True)
    index.write_bytes(b"frontend")
    fallback = f"{version.VERSION}+{hashlib.sha256(b'frontend').hexdigest()[:12]}"
    assert version.build_id(tmp_path) == fallback
    for contents in (b"[]", b"\xff", b"{", b'{"version":"wrong","build_id":"other"}'):
        release.write_bytes(contents)
        assert version.read_release_metadata(tmp_path) == {}
        assert version.build_id(tmp_path) == fallback
    metadata = {"version": version.VERSION, "build_id": f"{version.VERSION}+abc"}
    release.write_text(json.dumps(metadata))
    assert version.read_release_metadata(tmp_path) == metadata
    assert version.build_id(tmp_path) == metadata["build_id"]
    metadata["build_id"] = 42
    release.write_text(json.dumps(metadata))
    assert version.build_id(tmp_path) == fallback


def test_source_versions_agree():
    assert build_release.check_versions(ROOT, TAG) == "3.11"
    assert version.VERSION == server_runtime.VERSION == plugin_manifest.HOST_VERSION


@pytest.fixture
def source_repo(tmp_path):
    root = tmp_path / "source"
    representative_files = {"backend": "backend/version.py", "neko_plugin_sdk": "neko_plugin_sdk/__init__.py"}
    for name in (*build_release.RELEASE_PATHS, "frontend/package-lock.json"):
        path = root / representative_files.get(name, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / path.relative_to(root)).read_bytes())
    (root / "start.sh").chmod(0o755)
    dist = root / "frontend/dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>frontend</html>")
    (dist / "assets").mkdir()
    (dist / "assets/index-BWF6aK7Y.js").write_text("frontend")
    (dist / ".env").write_text("local data")
    subprocess.run(["git", "init", "-q", root], check=True)
    if sys.platform == "win32":
        build_release.git(root, "config", "core.autocrlf", "false")
    build_release.git(root, "add", "--", *build_release.RELEASE_PATHS)
    if sys.platform == "win32":
        # NTFS chmod cannot set the Git executable bit used by a POSIX release.
        build_release.git(root, "update-index", "--chmod=+x", "--", "start.sh")
    build_release.git(
        root, "-c", "user.name=Release Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "release fixture",
    )
    return root


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("pyproject.toml", "pyproject.toml"),
        ("frontend/package.json", "frontend/package.json"),
        ("frontend/package-lock.json", "frontend/package-lock.json"),
        ("CHANGELOG.md", "CHANGELOG.md"),
        (None, "tag"),
    ],
)
def test_rejects_version_disagreement(source_repo, path, message):
    if path:
        file = source_repo / path
        file.write_text(file.read_text().replace(version.VERSION, "99.8.7"))
    with pytest.raises(ValueError, match=message):
        build_release.check_versions(source_repo, "v99.8.7" if path is None else TAG)


@pytest.fixture
def release_assets(source_repo, tmp_path):
    for name in (".env", "backend/credentials.json", "frontend/src/main.tsx"):
        file = source_repo / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("local file")
    output = tmp_path / "release"
    result = build_release.package_release(
        source_repo, source_repo / "frontend/dist", output, TAG, "example/neko",
    )
    return output, result


def test_packages_crlf_changelog_with_undated_heading(source_repo, tmp_path):
    body = "- 修正更新弹窗\n  并改进恢复提示。\n\n- 补充发布说明。"
    changelog = f"## [{version.VERSION}]\n\n{body}\n\n## [0.0.1]\n- 旧内容\n"
    raw = changelog.replace("\n", "\r\n").encode()
    (source_repo / "CHANGELOG.md").write_bytes(raw)
    build_release.git(
        source_repo, "-c", "core.autocrlf=false", "-c", "user.name=Release Test",
        "-c", "user.email=test@example.invalid", "commit", "-qam", "CRLF changelog",
    )
    assert build_release.git(source_repo, "show", "HEAD:CHANGELOG.md") == raw
    output = tmp_path / "release"
    manifest = build_release.package_release(
        source_repo, source_repo / "frontend/dist", output, TAG, "example/neko",
    )
    assert manifest["highlights"] == ["修正更新弹窗 并改进恢复提示。", "补充发布说明。"]
    assert not manifest["highlights_truncated"]
    assert (output / "RELEASE_NOTES.md").read_bytes() == (body + "\n").encode()


@pytest.mark.parametrize(("body", "expected"), [
    ("", []),
    ("### 优化\n\n一段 **说明**。\n续行。\n\n其它段落不进入摘要。", ["一段 说明。 续行。"]),
    ("- 修复 **布局**，支持 `API`\n  并更新 [指南](https://example.test) (#12)\n"
     "* 清理 ~~旧版~~ 文案\n+ 兼容 _旧数据_\n1. 完善 __日志__\n```sh\n- 不应入选\n```",
     ["修复 布局，支持 API 并更新 指南", "清理 旧版 文案", "兼容 旧数据", "完善 日志"]),
])
def test_extract_changelog_section(body, expected):
    changelog = "## [Unreleased]\n- 未发布\n\n## [2.3.4] - 2026-01-01\n" + body + "\n\n## [2.3.3]\n- 旧功能"
    assert build_release.extract_changelog_section(changelog, "2.3.4") == (body, expected, False)


def test_release_contract(release_assets, source_repo):
    output, result = release_assets
    filename = f"neko-agent-{TAG}.tar.gz"
    tarball = output / filename
    sha256 = hashlib.sha256(tarball.read_bytes()).hexdigest()
    assert json.loads((output / "release-manifest.json").read_text(encoding="utf-8")) == result
    assert (output / "SHA256SUMS.txt").read_text(encoding="ascii") == f"{sha256}  {filename}\n"
    assert result["tag"] == TAG
    assert result["version"] == version.VERSION
    assert result["channel"] == "stable"
    assert result["schema_version"] == 1
    assert result["auto_update_eligible"] is False
    assert result["breaking"] is False
    assert result["sha256"] == sha256
    assert result["artifact"] == {
        "url": result["tarball_url"],
        "sha256": sha256,
        "size": tarball.stat().st_size,
    }
    assert result["tarball_url"] == f"https://github.com/example/neko/releases/download/{TAG}/{filename}"
    notes, highlights, truncated = build_release.extract_changelog_section(
        (source_repo / "CHANGELOG.md").read_text(encoding="utf-8"), version.VERSION,
    )
    assert notes and highlights
    assert result["highlights"] == highlights
    assert result["highlights_truncated"] == truncated
    assert (output / "RELEASE_NOTES.md").read_text(encoding="utf-8") == notes + "\n"
    assert result["release_notes_url"] == f"https://github.com/example/neko/releases/tag/{TAG}"
    with tarfile.open(tarball) as archive:
        names = archive.getnames()
        assert {"backend/version.py", "neko_plugin_sdk/__init__.py", "docs/plugin-sdk.md",
                "start.ps1", "scripts/install.ps1", "scripts/windows/install-service.ps1",
                "scripts/windows/neko-agent.winsw.xml",
                ".env.example", "frontend/dist/index.html", "RELEASE_META.json"} <= set(names)
        assert "frontend/dist/assets/index-BWF6aK7Y.js" in names
        assert not set(names) & {
            ".git", ".env", "backend/credentials.json", "frontend/src/main.tsx", "frontend/dist/.env", "tests",
        }
        metadata = json.load(archive.extractfile("RELEASE_META.json"))
        requirements = archive.extractfile("requirements.txt").read()
        assert archive.getmember("start.sh").mode & 0o111
    assert metadata["deps_sha256"] == result["deps_sha256"] == hashlib.sha256(requirements).hexdigest()
    assert metadata["db_schema_version"] == result["db_schema_version"] == version.DB_SCHEMA_VERSION
    assert metadata["git_sha"] == build_release.git(source_repo, "rev-parse", "HEAD").decode().strip()
    assert metadata["build_id"] == f"{version.VERSION}+{metadata['git_sha'][:12]}"
    assert metadata["built_at"] == result["published_at"]
    assert metadata["built_at"].endswith("Z")


def test_refuses_dirty_source(source_repo, tmp_path):
    (source_repo / "README.md").write_text("uncommitted")
    with pytest.raises(ValueError, match="commit tracked changes"):
        build_release.package_release(
            source_repo, source_repo / "frontend/dist", tmp_path / "release", TAG, "example/neko",
        )


def _installer(archive, root):
    if sys.platform == "win32":
        return [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", ROOT / "scripts/install.ps1", "-Archive", archive, "-InstallDir", root,
        ]
    return ["bash", ROOT / "scripts/install.sh", "--archive", archive, "--install-dir", root]


def _posix_installer_source():
    return (ROOT / "scripts/install.sh").read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].rsplit("\ntry:\n    main()", 1)[0]


def test_install_dry_run_and_bad_digest(release_assets, tmp_path):
    output, _ = release_assets
    archive = output / f"neko-agent-{TAG}.tar.gz"
    root = tmp_path / "install space"
    install = _installer(archive, root)
    preview_cmd = install
    if sys.platform == "win32":
        native = subprocess.run([*install, "-DryRun"], capture_output=True, text=True, check=True)
        assert str(root / "current/start.ps1") in native.stdout
        # Still exercise both POSIX service previews without requiring a POSIX shell on Windows.
        preview_cmd = [sys.executable, "-c", _posix_installer_source() + "\nmain()", "--archive", archive,
                       "--install-dir", root]
    preview = subprocess.run(
        [*preview_cmd, "--dry-run", "--service", "launchd"], capture_output=True, text=True, check=True,
    )
    assert str(root / "current/start.sh") in preview.stdout
    assert "<plist" in preview.stdout
    unit = subprocess.run(
        [*preview_cmd, "--dry-run", "--service", "systemd"], capture_output=True, text=True, check=True,
    ).stdout
    assert "Web updates are read-only by default under systemd" in unit
    assert ".venv/bin/python -m backend.ops.updater apply" in unit
    assert not root.exists()

    with archive.open("r+b") as file:
        file.write(b"invalid")
    failure = subprocess.run(install, capture_output=True, text=True, check=False)
    assert failure.returncode
    assert "SHA-256 verification failed" in failure.stderr
    assert not (root / "current").exists()


@pytest.mark.parametrize("success_index", [0, 1, 2, 3, None])
def test_installer_venv_fallback_checks_pip_and_cleans_failed_attempts(tmp_path, monkeypatch, success_index):
    source = _posix_installer_source()
    installer = {}
    exec(compile(source, "scripts/install.sh", "exec"), installer)
    path = tmp_path / "venv"
    requirements = tmp_path / "requirements.txt"
    python = str(path / "bin/python")
    monkeypatch.setattr(installer["shutil"], "which", lambda name: f"/test-bin/{name}")
    seed = ["--no-periodic-update", "--no-setuptools", "--no-wheel", str(path)]
    commands = [
        [sys.executable, "-m", "venv", str(path)],
        ["/test-bin/uv", "venv", "--python", sys.executable, "--seed", str(path)],
        ["/test-bin/virtualenv", "-p", sys.executable, *seed],
        [sys.executable, "-m", "virtualenv", *seed],
    ]
    attempts = []
    pip_commands = []

    def run(command, *, check):
        assert check
        if command[0] == python:
            pip_commands.append(command)
            if command[-1] == "--version" and len(attempts) - 1 != success_index:
                raise subprocess.CalledProcessError(1, command)
            return
        assert not path.exists()
        path.mkdir()
        attempts.append(command)
        if len(attempts) == 1 and success_index != 0:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", run)
    probe = [python, "-I", "-m", "pip", "--version"]
    if success_index is None:
        with pytest.raises(ValueError, match="cannot bootstrap pip"):
            installer["prepare_venv"](path, requirements)
        assert attempts == commands
        assert pip_commands == [probe] * 3
        assert not path.exists()
    else:
        installer["prepare_venv"](path, requirements)
        assert attempts == commands[:success_index + 1]
        assert pip_commands == [probe] * max(1, success_index) + [
            [python, "-m", "pip", "install", "-r", str(requirements)],
            [python, "-m", "pip", "check"],
        ]
        assert (path / ".neko-ready").is_file()


def test_install_rejects_parent_paths(release_assets, tmp_path):
    output, manifest = release_assets
    archive = output / f"neko-agent-{TAG}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("../outside")
        member.size = 1
        tar.addfile(member, BytesIO(b"x"))
    sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest["artifact"].update(sha256=sha256, size=archive.stat().st_size)
    manifest["sha256"] = sha256
    (output / "release-manifest.json").write_text(json.dumps(manifest))
    (output / "SHA256SUMS.txt").write_text(f"{sha256}  {archive.name}\n")
    root = tmp_path / "install"
    failure = subprocess.run(
        _installer(archive, root),
        capture_output=True, text=True, check=False,
    )
    assert failure.returncode
    assert "unsafe archive member" in failure.stderr
    assert not (root / "current").exists()
    assert not (root / "outside").exists()
