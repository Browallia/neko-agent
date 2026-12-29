import runpy

import dotenv
import pytest

from backend.core import config


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 16), ("", 16), ("0", 1), ("6", 6), ("16", 16), ("17", 16)],
)
def test_subtask_concurrency_default_and_clamp(monkeypatch, tmp_path, value, expected):
    monkeypatch.setenv("PERSONAL_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    if value is None:
        monkeypatch.delenv("SUBTASK_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("SUBTASK_CONCURRENCY", value)

    # Evaluate config in a fresh namespace without mutating the shared module.
    assert runpy.run_path(config.__file__)["SUBTASK_CONCURRENCY"] == expected
