import pytest

from backend.core import config


@pytest.fixture(autouse=True)
def isolate_local_runtimes(monkeypatch, tmp_path):
    for name in ("CODEX_BIN", "CLAUDE_BIN", "AGY_BIN", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setattr(config, name, "")
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(config, "USE_DEEPSEEK", False)
    monkeypatch.setenv("PERSONAL_AGENT_CODEX_HOME", str(tmp_path / "codex-home"))
