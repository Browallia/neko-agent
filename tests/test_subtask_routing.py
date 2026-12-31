import pytest
from pydantic import ValidationError

from backend.agent import preferences
from backend.core import storage
from backend.runtime import subtasks

CODE_HEAVY_PROMPT = "核对 PR 分支里的 Python 代码、bug 修复和单元测试"


@pytest.fixture
def analysis_routes(batch_a_home, monkeypatch):
    monkeypatch.setattr(
        preferences,
        "read",
        lambda: (
            "- 复杂分析：agy analysis-model\n"
            "- 写代码：ollama code-model\n"
            "- 简单任务：ollama simple-model\n"
        ),
    )
    monkeypatch.setattr(
        subtasks,
        "routes",
        lambda: {
            "agy": ["analysis-model"],
            "ollama": ["simple-model", "code-model"],
        },
    )
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: False)
    storage.set_settings({"default_subtask_provider": "ollama"})


@pytest.mark.parametrize("mode", ["review", "design", "research"])
@pytest.mark.parametrize("kind", ["", None])
def test_resolve_route_defaults_analysis_to_complex(analysis_routes, mode, kind):
    assert subtasks.resolve_route(
        "auto",
        prompt=CODE_HEAVY_PROMPT,
        kind=kind,
        task_mode=mode,
    ) == ("agy", "analysis-model", None)


@pytest.mark.parametrize(
    ("mode", "kind", "expected_model"),
    [
        ("execute", "", "code-model"),
        ("execute", None, "code-model"),
        ("design", "code", "code-model"),
        ("research", "simple", "simple-model"),
    ],
)
def test_resolve_route_preserves_execute_inference_and_explicit_kind(
    analysis_routes,
    mode,
    kind,
    expected_model,
):
    assert subtasks.resolve_route(
        "auto",
        prompt=CODE_HEAVY_PROMPT,
        kind=kind,
        task_mode=mode,
    ) == ("ollama", expected_model, None)


def test_resolve_route_preserves_explicit_provider(analysis_routes):
    assert subtasks.resolve_route(
        "ollama",
        prompt=CODE_HEAVY_PROMPT,
        task_mode="design",
    ) == ("ollama", "simple-model", None)


@pytest.mark.parametrize(
    ("mode", "kind", "saved_kind", "route"),
    [
        ("review", "", "complex", ("agy", "analysis-model")),
        ("design", "", "complex", ("agy", "analysis-model")),
        ("research", "", "complex", ("agy", "analysis-model")),
        ("research", None, "complex", ("agy", "analysis-model")),
        ("execute", "", "", ("ollama", "code-model")),
        ("review", "code", "code", ("agy", "analysis-model")),
    ],
)
def test_enqueue_for_message_defaults_only_unspecified_analysis_kind(
    analysis_routes,
    mode,
    kind,
    saved_kind,
    route,
):
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES('check','','now',0)",
        ).lastrowid

    task = subtasks.enqueue_for_message(
        mid, None, CODE_HEAVY_PROMPT, task_kind=kind, task_mode=mode
    )

    assert (task["target_provider"], task["target_model"]) == route
    assert (task["task_mode"], task["task_kind"]) == (mode, saved_kind)


@pytest.mark.parametrize("mode", ["review", "design", "research"])
@pytest.mark.parametrize("kind", ["", None])
def test_create_defaults_analysis_to_complex(analysis_routes, mode, kind):
    task = subtasks.create(
        subtasks.Dispatch(prompt=CODE_HEAVY_PROMPT, task_mode=mode, task_kind=kind),
    )

    assert (task["target_provider"], task["target_model"]) == ("agy", "analysis-model")
    assert (task["task_mode"], task["task_kind"]) == (mode, "complex")


def test_execute_dispatch_still_rejects_explicit_empty_kind():
    with pytest.raises(ValidationError, match="task_kind"):
        subtasks.Dispatch(prompt=CODE_HEAVY_PROMPT, task_mode="execute", task_kind="")


@pytest.mark.parametrize(("rules", "expected"), [
    ("代码评审：ollama code-model\n复杂分析：agy analysis-model", ("ollama", "code-model")),
    ("复杂分析：agy analysis-model", ("agy", "analysis-model")),
    ("写代码：ollama code-model", ("ollama", "simple-model")),
    ("", ("ollama", "simple-model")),
])
def test_review_preference_precedence(analysis_routes, monkeypatch, rules, expected):
    monkeypatch.setattr(preferences, "read", lambda: rules)
    assert subtasks.resolve("auto", prompt=CODE_HEAVY_PROMPT, kind="code", task_mode="review") == expected
    assert subtasks.resolve("auto", task_mode="review") == expected
