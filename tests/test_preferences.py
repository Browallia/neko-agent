"""Routing preferences preserve selectable model IDs across read and write paths."""

import pytest
from fastapi import HTTPException

from backend.agent import preferences
from backend.core import storage
from backend.runtime import subtasks

MODEL = "mycodex/codex-copilot/gemini-4-neon"
TAGGED_MODEL = "registry/team/model:v2"


@pytest.fixture
def routes(monkeypatch, tmp_path):
    memory = tmp_path / "memory"
    memory.mkdir()
    monkeypatch.setattr(storage, "MEM", memory)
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
    assert preferences.parse("主 Agent：gpt") == {"main": ("codex", "gpt-6.3-astra")}
