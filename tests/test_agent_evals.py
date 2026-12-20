"""Deterministic golden cases for routing, preferences, Echo and tokenization."""

from datetime import date, timedelta

import pytest

from backend.agent import decisions, preferences
from backend.core.retrieval import tokenize
from backend.knowledge import echoes, router


@pytest.mark.parametrize(("text", "expected"), [
    ("提醒我交房租", "daily"), ("别忘了明天交材料", "daily"),
    ("今天睡眠 8 小时", "life"), ("午饭花了 38 元", "life"),
    ("宁德时代 300750 放观察池", "stock"), ("股票市场止损", "stock"),
    ("项目架构评审", "work"), ("部署服务", "work"),
    ("你好", None), ("普通随记", None), ("不是吧 是浙大博士生 你不能联网搜吗", None),
])
def test_route_golden(text, expected):
    assert router.classify(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("主 Agent：codex", {"main": ("codex", "")}),
    ("主会话改用 ollama", {"main": ("ollama", "")}),
    ("写代码交给 codex", {"code": ("codex", "")}),
    ("复杂任务使用 deepseek", {"complex": ("deepseek", "")}),
    ("简单任务用 local", {"simple": ("local", "")}),
    ("我记得以前主 Agent 用 codex", {}),
    ("「主 Agent：codex」", {}),
    ("主 Agent：不存在的模型", {}),
])
def test_routing_preference_golden(text, expected):
    assert preferences.parse(text) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("止损纪律", {"止损", "损纪", "纪律"}),
    ("项目 预算", {"项目", "预算"}),
    ("Ｒｕｎｎｉｎｇ", {"run"}),
    ("TestCases", {"testcases", "test", "case"}),
    ("libraries", {"library"}),
    ("已", {"已"}),
    ('" / %', set()),
    ("风险-control", {"风险", "control"}),
])
def test_retrieval_token_golden(text, expected):
    assert set(tokenize(text)) == expected


@pytest.mark.parametrize("days", [1, 7, 30, 365])
def test_echo_due_date_golden(days):
    fixed = date(2024, 2, 28)
    assert echoes.due_on(fixed, days, None) == fixed + timedelta(days=days)
    assert echoes.due_on(fixed, days, date(2025, 1, 1)) == date(2025, 1, 1)


@pytest.mark.parametrize(("mode", "answers"), [
    ("unknown", []), ("option", []), ("delegate", []),
    ("option", [{"question_id": "q", "option_id": "unlisted"}]),
])
def test_invalid_preference_confirmation_golden(mode, answers):
    card = {"status": "pending", "allow_delegate": False, "questions": [
        {"id": "q", "prompt": "偏好冲突", "options": [{"id": "once", "label": "仅本次"}]},
    ]}
    with pytest.raises(ValueError):
        decisions.validate_and_resolve(
            card, {"mode": mode, "answers": answers},
            reply_message_id=None, resolved_at="2026-12-16T00:00:00",
        )
