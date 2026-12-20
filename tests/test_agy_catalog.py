import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from backend.core import config
from backend.runtime import agy_catalog, codex_catalog, runners, subtasks

_MODEL_OUTPUT = (
    "sample-fast-low\tSample Fast (Low)\n"
    "sample-balanced\tSample Balanced\n"
)


@pytest.fixture
def probe(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(config, "AGY_BIN", "agy-test")
    monkeypatch.setattr(config, "AGY_DEFAULT_MODEL", "default")
    monkeypatch.setattr(config, "CODEX_BIN", "")
    monkeypatch.delenv("AGY_MODELS", raising=False)
    monkeypatch.setattr(agy_catalog, "_catalog", agy_catalog._Catalog(""))

    now = Mock(return_value=100.0)
    monkeypatch.setattr(agy_catalog, "monotonic", now)
    pending = []

    def thread(*, target, args, daemon):
        assert daemon
        return Mock(start=lambda: pending.append((target, args)))

    monkeypatch.setattr(agy_catalog, "Thread", thread)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, _MODEL_OUTPUT))
    monkeypatch.setattr(agy_catalog.subprocess, "run", run)
    return now, pending, run


def test_parse_models_keeps_valid_tsv_slugs_in_order():
    output = (
        "Fetching available models...\n\n"
        f"{_MODEL_OUTPUT}"
        "sample-fast-low\tDuplicate\r\n"
        "invalid slug\tInvalid\n"
        "sample-missing-name\t\n"
        "default\tReserved default alias\n"
        "vendor/model-v2.1\t供应商模型\n"
    )
    assert agy_catalog._parse_models(output) == (
        "sample-fast-low", "sample-balanced", "vendor/model-v2.1",
    )


def test_parse_models_strips_ansi_colors():
    output = (
        "\x1b[1;32msample-fast-low\x1b[0m\t\x1b[34mSample Fast\x1b[0m\n"
        "\x1b[38:5:42msample-balanced\tSample Balanced\x1b[0m\n"
        "sample-missing-name\t\x1b[0m\n"
    )
    assert agy_catalog._parse_models(output) == ("sample-fast-low", "sample-balanced")


def test_parse_models_ignores_tsv_headers():
    output = "SLUG\tNAME\nId\tName\n\x1b[1mMODEL\tDisplay name\x1b[0m\n" + _MODEL_OUTPUT
    assert agy_catalog._parse_models(output) == ("sample-fast-low", "sample-balanced")


def test_routes_merge_models_and_use_one_background_refresh(probe, monkeypatch):
    now, pending, run = probe
    (config.ROOT / "config.toml").write_text(
        "[runtimes.agy]\n"
        'models = ["manual-env", " sample-balanced ", "manual-toml", 1, " "]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "AGY_DEFAULT_MODEL", "sample-balanced")
    monkeypatch.setenv("AGY_MODELS", "manual-env, sample-fast-low, manual-env")
    monkeypatch.setattr(agy_catalog, "agy_env", lambda: {"NO_COLOR": "1"})

    fallback = ["sample-balanced", "manual-env", "sample-fast-low", "manual-toml"]
    agy_catalog.warmup()
    assert len(pending) == 1
    assert runners.available_routes()["agy"] == fallback
    assert runners.available_routes()["agy"] == fallback
    run.assert_not_called()
    assert len(pending) == 1
    refresh, args = pending.pop()
    refresh(*args)
    run.assert_called_once_with(
        ["agy-test", "models"], env={"NO_COLOR": "1"}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=agy_catalog._TIMEOUT_SECONDS, check=True,
    )

    merged = ["sample-balanced", "sample-fast-low", "manual-env", "manual-toml"]
    now.return_value += agy_catalog._TTL_SECONDS - 1
    assert runners.available_routes()["agy"] == merged
    assert not pending

    now.return_value += 1
    run.return_value = subprocess.CompletedProcess([], 0, "sample-new\tNew Model\n")
    assert runners.available_routes()["agy"] == merged
    refresh, args = pending.pop()
    refresh(*args)
    assert runners.available_routes()["agy"] == [
        "sample-balanced", "sample-new", "manual-env", "sample-fast-low", "manual-toml",
    ]
    assert run.call_count == 2


@pytest.mark.parametrize("error", [
    FileNotFoundError(),
    subprocess.CalledProcessError(1, "agy"),
    subprocess.TimeoutExpired("agy", 10),
    None,
])
def test_failed_refresh_keeps_cached_routes_until_retry_succeeds(probe, monkeypatch, error):
    now, pending, run = probe
    monkeypatch.setenv("AGY_MODELS", "manual-env")
    static = ["default", "manual-env"]
    assert agy_catalog.choices() == static
    refresh, args = pending.pop()
    refresh(*args)
    cached = ["default", "sample-fast-low", "sample-balanced", "manual-env"]
    assert runners.available_routes()["agy"] == cached

    now.return_value += agy_catalog._TTL_SECONDS
    assert runners.available_routes()["agy"] == cached
    run.side_effect = error
    run.return_value = subprocess.CompletedProcess([], 0, "no models available\n")
    refresh, args = pending.pop()
    refresh(*args)
    assert runners.available_routes()["agy"] == cached
    now.return_value += agy_catalog._RETRY_SECONDS - 1
    assert runners.available_routes()["agy"] == cached
    assert not pending

    now.return_value += 1
    run.side_effect = None
    run.return_value = subprocess.CompletedProcess([], 0, "sample-new\tNew Model\n")
    assert runners.available_routes()["agy"] == cached
    refresh, args = pending.pop()
    refresh(*args)
    assert runners.available_routes()["agy"] == ["default", "sample-new", "manual-env"]
    assert run.call_count == 3


def test_concurrent_requests_start_one_probe(probe):
    _, pending, run = probe
    callers = Barrier(8, timeout=5)

    def discover():
        callers.wait()
        return agy_catalog.choices()

    with ThreadPoolExecutor(max_workers=callers.parties) as pool:
        requests = [pool.submit(discover) for _ in range(callers.parties)]
        assert [request.result() for request in requests] == [["default"]] * callers.parties

    assert len(pending) == 1
    refresh, args = pending.pop()
    refresh(*args)
    run.assert_called_once()
    assert agy_catalog.choices() == ["default", "sample-fast-low", "sample-balanced"]


def test_cold_route_uses_configured_models_without_waiting(probe, monkeypatch):
    _, pending, run = probe
    monkeypatch.setattr(config, "AGY_DEFAULT_MODEL", "manual-default")
    monkeypatch.setenv("AGY_MODELS", "manual-env")
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: False)

    assert subtasks.resolve_route("agy") == ("agy", "manual-default", None)
    assert subtasks.resolve_route("agy", "manual-env") == ("agy", "manual-env", None)
    assert len(pending) == 1
    run.assert_not_called()


def test_explicit_discovered_model_shares_in_flight_cold_probe(probe, monkeypatch):
    _, pending, run = probe
    monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _: False)
    agy_catalog.warmup()
    assert len(pending) == 1

    def finish_probe(timeout):
        assert timeout == agy_catalog._TIMEOUT_SECONDS
        refresh, args = pending.pop()
        refresh(*args)
        return True

    wait = Mock(side_effect=finish_probe)
    monkeypatch.setattr(agy_catalog._catalog.pending, "wait", wait)
    assert subtasks.resolve_route("agy", "sample-fast-low") == ("agy", "sample-fast-low", None)
    with pytest.raises(HTTPException) as error:
        subtasks.resolve_route("agy", "unknown")
    assert error.value.status_code == 400
    wait.assert_called_once()
    run.assert_called_once()
    assert not pending


def test_dynamic_routes_work_with_effort_metadata(probe, monkeypatch):
    _, pending, _ = probe
    monkeypatch.setattr(codex_catalog, "cli_effort_levels", lambda provider: ("low", "high"))
    runners.available_routes()
    refresh, args = pending.pop()
    refresh(*args)
    routes = runners.available_routes()
    assert codex_catalog.all_supported_efforts({"agy": routes["agy"]}) == {
        "agy": {"default": ["low", "high"], "sample-fast-low": [], "sample-balanced": ["low", "high"]},
    }
    assert codex_catalog.supported_efforts("agy", "sample-fast-low") == ()
    assert codex_catalog.supported_efforts("agy", "sample-balanced") == ("low", "high")


def test_unconfigured_agy_is_omitted_without_starting_a_probe(probe, monkeypatch):
    _, pending, run = probe
    monkeypatch.setattr(config, "AGY_BIN", "")
    monkeypatch.setenv("AGY_MODELS", "manual-env")
    agy_catalog.warmup()
    assert "agy" not in runners.available_routes()
    assert not pending
    run.assert_not_called()
