import asyncio
import sys
import time

import pytest

from backend.runtime.adapters.base import RuntimeFailure, RuntimeIdleTimeout
from backend.runtime.adapters.process import managed_process, read_jsonl


def test_staged_idle_progress_and_hard_limit(tmp_path):
    probes = []

    async def run():
        async with managed_process(
            [sys.executable, "-c", "import time; time.sleep(1)"], str(tmp_path)
        ) as proc:
            async def on_idle(elapsed):
                probes.append(elapsed)

            with pytest.raises(RuntimeIdleTimeout, match="已自动终止，可点击重试续接"):
                await read_jsonl(proc, idle_timeout=0.15, on_idle=on_idle, idle_interval=0.04)

    asyncio.run(run())
    assert len(probes) >= 2
    assert probes == sorted(probes)


def test_exited_process_reports_stderr_without_waiting_for_limit(tmp_path):
    async def run():
        async with managed_process(
            [sys.executable, "-c", "import sys; sys.stderr.write('诊断信息\\n'); sys.exit(7)"],
            str(tmp_path),
            capture_stderr=True,
        ) as proc:
            with pytest.raises(RuntimeFailure, match="退出码 7.*诊断信息"):
                await read_jsonl(proc, idle_timeout=2)

    start = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - start < 1
