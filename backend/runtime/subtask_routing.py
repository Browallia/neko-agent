"""Task classification for subtask routing, independent of queue and runner selection."""

import re

from backend.agent import preferences
from backend.runtime.closeout import ANALYSIS_TASK_MODES

TASK_MODES = ("execute", "design", "review", "research")
TASK_KINDS = ("simple", "complex", "code")


def normalize_task_mode(raw: str | None) -> str:
    mode = (raw or "execute").strip().lower()
    return mode if mode in TASK_MODES else "execute"


def default_task_kind(kind: str | None, task_mode: str | None) -> str | None:
    """Keep read-only tasks on the analysis route even when they mention code."""
    if kind in (None, "") and normalize_task_mode(task_mode) in ANALYSIS_TASK_MODES:
        return "complex"
    return kind


def normalize_task_kind(raw: str | None, *, task_mode: str | None = None) -> str:
    kind = default_task_kind((raw or "").strip().lower(), task_mode)
    return kind if kind in TASK_KINDS else ""


def dispatch_preference(prompt, kind=None, *, task_mode=None):
    """Resolve only an already requested subtask, never a main chat message."""
    rules = preferences.parse(preferences.read())
    if normalize_task_mode(task_mode) == "review":
        return rules.get("review") or rules.get("complex")
    kind = default_task_kind(kind, task_mode)
    if kind in TASK_KINDS:
        return rules.get(kind)
    if re.search(
        r"写代码|编程|代码|重构|修复|实现|脚本|开发|单元测试|python|typescript|bug|sql",
        prompt,
        re.IGNORECASE,
    ):
        key = "code"
    elif re.search("简单|简短|轻量", prompt):
        key = "simple"
    elif len(prompt) > 240 or re.search(
        "复杂|深度|深入|分析|调研|架构|研究|评估|复盘", prompt
    ):
        key = "complex"
    else:
        key = "simple"
    return rules.get(key)
