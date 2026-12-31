import subprocess
import tomllib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app as web
from backend.core import config, fs_security

URL = "/api/settings/event-review"
OWNER = {"Authorization": "Bearer fixture-owner"}


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / "host"
    root.mkdir(mode=0o700)
    fs_security.ensure_private_data_root(root)
    monkeypatch.setattr(config, "ROOT", root)
    # Other suites can initialize the legacy token globals before this fixture runs.
    monkeypatch.setattr(web, "TOKEN", "fixture-owner")
    monkeypatch.setattr(web, "_SYNCED_TOKEN", "fixture-owner")
    monkeypatch.setitem(web.app.state._state, "auth_token", web.auth_token.TokenConfig("fixture-owner", "explicit"))
    monkeypatch.setitem(web.app.state._state, "devices", SimpleNamespace(authenticate=lambda token: "device" if token == "paired" else None))
    return TestClient(web.app), root / "config.toml"


def put(host, repos, *, revision=None, headers=OWNER):
    client, _ = host
    if revision is None:
        revision = client.get(URL, headers=OWNER).json()["revision"]
    return client.put(URL, headers=headers, json={"revision": revision, "repos": repos})


def write(path, text):
    fs_security.atomic_write_text(path, text, private=True)


def test_defaults_roundtrip_add_edit_delete(host, tmp_path):
    client, config_file = host
    saved = client.get(URL, headers=OWNER).json()
    assert saved["repos"] == [] and not config_file.exists()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    other = tmp_path / "bare"
    subprocess.run(["git", "init", "--quiet", "--bare", str(other)], check=True)
    response = put(host, [{"repo": "org/widget", "path": str(repo)},
                          {"repo": "gitlab:Git.Example.org:8443:org/group/widget", "path": str(other)}])
    assert response.status_code == 200, response.text
    stored = response.json()
    assert stored["repos"][0] == dict(repo="org/widget", two_stage_review=False, stage2_full_access=False,
                                     delivery="silent", path=str(repo), wiki_pages=[])
    assert stored["repos"][1]["repo"] == "gitlab:git.example.org:8443:org/group/widget"
    assert client.get(URL, headers=OWNER).json() == stored
    response = put(host, [dict(repo="org/widget", two_stage_review=True, delivery="summary", wiki_pages=["eng/red-lines"])])
    assert response.status_code == 200
    assert tomllib.loads(config_file.read_text())["event_review"]["repos"] == {
        "org/widget": dict(two_stage_review=True, delivery="summary", wiki_pages=["eng/red-lines"]),
    }
    assert put(host, []).status_code == 200
    assert client.get(URL, headers=OWNER).json()["repos"] == []


@pytest.mark.parametrize("row,status", [
    ({"repo": "org/widget", "delivery": "public"}, 422),
    ({"repo": "org/widget", "two_stage_review": "true"}, 422),
    ({"repo": "org/widget", "two_stage_review": True, "stage2_full_access": "true"}, 422),
    ({"repo": "org/widget", "two_stage_review": True, "stage2_full_access": 1}, 422),
    ({"repo": "org/widget", "two_stage_review": False, "stage2_full_access": True}, 400),
    ({"repo": ""}, 422), ({"repo": "org/widget\n"}, 400), ({"repo": "../widget"}, 400),
    ({"repo": "https://example.org/org/widget"}, 400), ({"repo": "gitlab:.invalid:org/widget"}, 400),
    ({"repo": "github:example.org:99999:org/widget"}, 400),
    ({"repo": "org/widget", "wiki_pages": ["eng/../notes"]}, 400),
    ({"repo": "org/widget", "stage1_provider": "unexposed"}, 422),
])
def test_rejects_malformed_bindings_without_writing(host, row, status):
    response = put(host, [row])
    assert response.status_code == status, response.text
    assert not host[1].exists()


def test_duplicate_keys_rejected(host):
    response = put(host, [{"repo": "Org/Widget"}, {"repo": "org/widget"}])
    assert response.status_code == 400 and response.json()["detail"] == "event_review_duplicate"


def test_full_access_setting_roundtrips_and_can_be_removed(host):
    client, config_file = host
    row = dict(repo="org/widget", two_stage_review=True, stage2_full_access=True)
    saved = put(host, [row])
    assert saved.status_code == 200 and saved.json()["repos"][0]["stage2_full_access"] is True
    assert tomllib.loads(config_file.read_text())["event_review"]["repos"]["org/widget"]["stage2_full_access"] is True
    assert client.get(URL, headers=OWNER).json() == saved.json()
    disabled = put(host, [{**row, "stage2_full_access": False}])
    assert disabled.status_code == 200 and disabled.json()["repos"][0]["stage2_full_access"] is False
    assert "stage2_full_access" not in tomllib.loads(config_file.read_text())["event_review"]["repos"]["org/widget"]


@pytest.mark.parametrize("kind", ["host", "ssh", "gnupg", "aws", "configuration", "etc", "non_git", "relative", "symlink"])
def test_forbidden_paths_return_clear_400(host, tmp_path, kind):
    _, config_file = host
    fake_home = tmp_path / "ordinary"
    fake_home.mkdir()
    path = {
        "host": config_file.parent, "ssh": "~/.ssh", "gnupg": "~/.gnupg", "aws": "~/.aws",
        "configuration": "~/.config", "etc": "/etc", "non_git": fake_home, "relative": "repo",
    }.get(kind)
    if kind == "symlink":
        path = fake_home / "alias"
        try:
            path.symlink_to(config_file.parent, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks unavailable")
    response = put(host, [{"repo": "org/widget", "path": str(path)}])
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "event_review_path"
    assert "Git repository" in response.json()["detail"]["message"]
    assert not config_file.exists()


@pytest.mark.parametrize("binding", [
    '[event_review.repos."org/widget"]\ncontext_space = "engineering"\nbase_ref = "refs/heads/main"\n',
    'event_review.repos."org/widget".context_space = "engineering"\nevent_review.repos."org/widget".base_ref = "refs/heads/main"\n',
    'event_review = { repos = { "org/widget" = { context_space = "engineering", base_ref = "refs/heads/main" } } }\n',
])
def test_preserves_unedited_config_and_advanced_fields(host, binding):
    _, config_file = host
    other = '# Deployment notes\n[server]\nlabel = """\n[header in text]\nhello\n"""\n\n[[custom.items]]\nvalue = 2026-01-01\n'
    original = binding + other
    if not binding.startswith('event_review ='):
        original += '\n[event_review.stage1]\nprovider = "unchanged"\n'
    write(config_file, original)
    response = put(host, [{"repo": "org/widget", "two_stage_review": True}, {"repo": "forge/another"}])
    assert response.status_code == 200, response.text
    result = config_file.read_text()
    notes, _, sections = other.partition("\n")
    assert notes in result and sections in result
    initial, current = tomllib.loads(original), tomllib.loads(result)
    assert current["event_review"]["repos"]["org/widget"] == (initial["event_review"]["repos"]["org/widget"] | {
        "two_stage_review": True, "delivery": "silent",
    })
    del initial["event_review"]["repos"], current["event_review"]["repos"]
    assert initial == current
    assert put(host, []).status_code == 200
    result = config_file.read_text()
    assert notes in result and sections in result


def test_stale_or_invalid_config_is_never_replaced(host):
    client, config_file = host
    revision = client.get(URL, headers=OWNER).json()["revision"]
    for text in ('[other]\nvalue="edited"\n', '[broken', 'event_review = 2'):
        write(config_file, text)
        current_revision = client.get(URL, headers=OWNER)
        if text.startswith('[other]'):
            assert current_revision.status_code == 200
        else:
            assert current_revision.status_code == 409
        assert put(host, [{"repo": "org/widget"}], revision=revision).status_code == 409
        assert config_file.read_text() == text


def test_read_and_write_require_host_authority(host):
    client, config_file = host
    revision = client.get(URL, headers=OWNER).json()["revision"]
    for headers, status in (({}, 401), ({"Authorization": "Bearer paired"}, 403)):
        assert client.get(URL, headers=headers).status_code == status
        assert put(host, [dict(repo="org/widget", two_stage_review=True, stage2_full_access=True)],
                   revision=revision, headers=headers).status_code == status
    assert not config_file.exists()


def test_refuses_symlinked_config_without_touching_target(host, tmp_path):
    client, config_file = host
    revision = client.get(URL, headers=OWNER).json()["revision"]
    target = tmp_path / "other.toml"
    original = '[server]\nflag = true\n'
    write(target, original)
    try:
        config_file.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert client.get(URL, headers=OWNER).status_code == 409
    assert put(host, [{"repo": "org/widget"}], revision=revision).status_code == 409
    assert config_file.is_symlink() and target.read_text() == original
