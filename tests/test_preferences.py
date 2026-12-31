"""Routing preferences preserve selectable model IDs across read and write paths."""

import pytest
from fastapi import HTTPException

from backend.agent import preferences
from backend.core import storage
from backend.runtime import subtasks

MODEL = "custom/proxy/gemini-2.5-pro"
TAGGED_MODEL = "registry/team/model:v2"


@pytest.fixture
def routes(monkeypatch, tmp_path, init_test_db):
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    available = {"codex": ["default", MODEL, TAGGED_MODEL]}
    monkeypatch.setattr(subtasks, "routes", lambda: available)
    return available


def test_slash_model_routes_round_trip(routes):
    preferences.remember({"main": ("codex", MODEL), "code": ("codex", TAGGED_MODEL)})
    content = preferences.read()
    assert preferences.parse(content) == {
        "main": ("codex", MODEL),
        "code": ("codex", TAGGED_MODEL),
    }
    assert subtasks.dispatch_preference("写代码", "code") == ("codex", TAGGED_MODEL)

    preferences.manage({"action": "upsert", "key": "simple", "provider": "codex", "model": MODEL})
    assert preferences.parse(preferences.read())["simple"] == ("codex", MODEL)


@pytest.mark.parametrize(
    "model",
    [
        "../model", "team/../model", "team/..model", "/model", "model/",
        "team//model", ".hidden/model", "team/model name", "team/model\tname",
        "team/model\x00name", "team\\model", "team/model?version=2",
    ],
)
def test_invalid_model_ids_are_rejected_even_if_listed(routes, model):
    routes["codex"].append(model)
    with pytest.raises(HTTPException) as error:
        preferences.validate_rules({"main": ("codex", model)})
    assert error.value.status_code == 400
    with pytest.raises(HTTPException):
        preferences.remember({"main": ("codex", model)})
    assert preferences.parse(f"主 Agent：codex {model}") == {}


def test_existing_routes_and_aliases_still_parse():
    assert preferences.parse(
        "主 Agent：codex\n写代码交给 codex default\n复杂任务使用 deepseek"
    ) == {
        "main": ("codex", ""),
        "code": ("codex", "default"),
        "complex": ("deepseek", ""),
    }
    assert preferences.parse("主 Agent：gpt") == {"main": ("codex", "")}
    assert preferences.parse("主 Agent：gpt-5.4") == {"main": ("codex", "gpt-5.4")}
    assert preferences.parse("主 Agent：gemini-2.5-pro") == {"main": ("agy", "gemini-2.5-pro")}


def test_public_model_defaults_and_custom_slug_passthrough(monkeypatch, tmp_path):
    from backend.agent import deepseek
    from backend.core import config
    from backend.runtime import codex_catalog, codex_deepseek, dsh_catalog

    codex_home = tmp_path / "empty-codex"
    codex_home.mkdir()
    # Provider catalogs live under the agent root, independently of Codex home.
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "CODEX_BIN", "/usr/bin/codex")
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(config, "resolve_codex_home", lambda: codex_home)
    assert list(codex_catalog.choices()) == ["default"]

    assert dsh_catalog.OFFICIAL_MODELS == ("deepseek-chat", "deepseek-reasoner")
    assert codex_deepseek.MODELS == ("deepseek-chat", "deepseek-reasoner")

    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    (tmp_path / "memory").mkdir()
    storage.write(storage.MEM / "instructions.md", "- 主 Agent：deepseek custom-org/my-deepseek:v1\n")
    assert deepseek.active_model() == "custom-org/my-deepseek:v1"


def test_offline_custom_main_is_not_a_shorter_provider_or_auto(monkeypatch):
    monkeypatch.setattr(preferences.runtime_registry, 'known_provider_ids', lambda: {'gw'})
    text = '主 Agent：gw-fast model'
    assert not preferences.parse(text)
    assert preferences.parse(text, preserve_main=True) == {'main': ('gw-fast', 'model')}


@pytest.mark.parametrize("label", ["代码评审", "PR 评审", "评审任务", "评审"])
def test_review_preference_is_independent(label):
    assert preferences.parse(f"{label}：codex\n复杂分析：agy\n写代码：claude") == {
        "review": ("codex", ""), "complex": ("agy", ""), "code": ("claude", ""),
    }
