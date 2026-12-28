import asyncio
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from backend.core import config
from backend.core.web_search_config import WebSearchConfig
from backend.runtime.adapters import RuntimeTurn
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeIdleTimeout,
)
from backend.runtime.adapters.codex import CodexAppServerAdapter
from backend.runtime.adapters.process import (
    STDOUT_LINE_LIMIT,
    RuntimeOutputTooLarge,
    managed_process,
    read_jsonl,
)
from backend.runtime.web_routing import stream_with_web


def test_managed_process_reads_a_ten_mib_json_event(tmp_path):
    async def scenario():
        size = 10 * 1024 * 1024
        script = r"""
import sys

sys.stdout.buffer.write(b'{"image":"' + b'A' * int(sys.argv[1]) + b'"}\n')
sys.stdout.buffer.write(b'{"done":true}\n')
"""
        async with (
            asyncio.timeout(10),
            managed_process([sys.executable, "-c", script, str(size)], str(tmp_path)) as proc,
        ):
            assert (await read_jsonl(proc, allow_eof=True)) == {"image": "A" * size}
            assert await read_jsonl(proc, allow_eof=True) == {"done": True}
            assert await read_jsonl(proc, allow_eof=True) is None

    asyncio.run(scenario())


def test_managed_process_reaps_a_child_after_an_oversized_json_event(tmp_path):
    async def scenario():
        script = """
import signal
import sys

signal.signal(signal.SIGTERM, signal.SIG_IGN)
chunk = b'A' * (1024 * 1024)
while True:
    sys.stdout.buffer.write(chunk)
"""
        with pytest.raises(RuntimeOutputTooLarge, match="单条输出超过安全上限"):
            async with (
                asyncio.timeout(10),
                managed_process([sys.executable, "-c", script], str(tmp_path)) as proc,
            ):
                await read_jsonl(proc)
        assert proc.returncode is not None
        assert proc.stdout.at_eof()
        assert 10 * 1024 * 1024 < STDOUT_LINE_LIMIT <= 80 * 1024 * 1024

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_by", ["task", "event", "timeout"])
def test_cancelled_jsonl_read_releases_stdout(cancel_by):
    async def scenario():
        reading = asyncio.Event()
        loop = asyncio.get_running_loop()
        deadline = asyncio.timeout(None)

        class Stdout(asyncio.StreamReader):
            async def readline(self):
                if reading.is_set():
                    # Keep the stream empty until this reader tries to acquire it.
                    loop.call_soon(self.feed_data, b'{"next": true}\n')
                else:
                    reading.set()
                return await super().readline()

        proc = SimpleNamespace(stdout=Stdout())
        cancel_event = asyncio.Event()

        async def read():
            async with deadline:
                return await read_jsonl(proc, cancel_event)

        pending = asyncio.create_task(read())
        await reading.wait()
        if cancel_by == "timeout":
            deadline.reschedule(loop.time())
        elif cancel_by == "event":
            cancel_event.set()
        else:
            pending.cancel()
        error = TimeoutError if cancel_by == "timeout" else asyncio.CancelledError
        with pytest.raises(error):
            await pending

        assert await read_jsonl(proc) == {"next": True}

    asyncio.run(scenario())


def test_jsonl_idle_timeout_releases_stdout():
    async def scenario():
        stdout = asyncio.StreamReader()
        proc = SimpleNamespace(stdout=stdout)
        with pytest.raises(RuntimeIdleTimeout, match="模型长时间无响应"):
            await read_jsonl(proc, idle_timeout=0.02)
        stdout.feed_data(b'{"next": true}\n')
        assert await read_jsonl(proc, idle_timeout=0.1) == {"next": True}

    asyncio.run(scenario())


def test_jsonl_idle_timeout_resets_on_every_line():
    async def scenario():
        stdout = asyncio.StreamReader()
        proc = SimpleNamespace(stdout=stdout)

        async def feed():
            for data in (b"not json\n", b"\n", b'{"done": true}\n'):
                await asyncio.sleep(0.04)
                stdout.feed_data(data)

        producer = asyncio.create_task(feed())
        assert await read_jsonl(proc, idle_timeout=0.1) == {"done": True}
        await producer

    asyncio.run(scenario())


@pytest.mark.parametrize("expired", [False, True])
def test_codex_interrupt_error_preserves_cancellation(monkeypatch, expired):
    async def scenario():
        original = asyncio.CancelledError("original cancellation")
        methods = []
        deadline = asyncio.timeout(None)

        class Rpc:
            async def request(self, method, params, **kwargs):
                methods.append(method)
                if method == "thread/start":
                    return {"thread": {"id": "thread-1"}}
                if method == "turn/start":
                    return {"turn": {"id": "turn-1"}}
                assert method == "turn/interrupt"
                raise RuntimeError("stdout is already being read")

            async def next_notification(self, cancel_event):
                if expired:
                    deadline.reschedule(asyncio.get_running_loop().time())
                    await asyncio.sleep(0)
                raise original

        @asynccontextmanager
        async def process(*args, **kwargs):
            yield object()

        async def initialize(*args):
            return Rpc(), False

        monkeypatch.setattr(config, "CODEX_BIN", "codex")
        monkeypatch.setattr("backend.runtime.adapters.codex.managed_process", process)
        monkeypatch.setattr(CodexAppServerAdapter, "_env", lambda self: {})
        monkeypatch.setattr(CodexAppServerAdapter, "_initialize", initialize)
        error = TimeoutError if expired else asyncio.CancelledError
        with pytest.raises(error) as caught:
            async with deadline:
                turn = RuntimeTurn(messages=[], timeout=0)
                async for _ in CodexAppServerAdapter().stream(turn, asyncio.Event()):
                    pass
        if not expired:
            assert caught.value is original
        assert methods == ["thread/start", "turn/start", "turn/interrupt"]

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [None, 0, -1, 0.001])
def test_runtime_turn_deadline_only_for_positive_timeout(timeout):
    async def scenario():
        turn = RuntimeTurn(messages=[], timeout=timeout)
        if timeout is not None and timeout > 0:
            with pytest.raises(TimeoutError):
                async with turn.timeout_context():
                    await asyncio.sleep(0.02)
        else:
            assert turn.timeout_seconds is None
            async with turn.timeout_context():
                await asyncio.sleep(0.02)

    asyncio.run(scenario())


@pytest.mark.parametrize(("native", "auxiliary", "web", "mode"), [
    (True, False, True, "live"),
    (True, False, False, "disabled"),
    (False, False, True, None),
    (True, True, True, "disabled"),
])
def test_codex_web_search_arguments(monkeypatch, native, auxiliary, web, mode):
    monkeypatch.setattr(config, "CODEX_BIN", "codex")
    adapter = CodexAppServerAdapter()
    argv = adapter._command(allow_native_tools=native, auxiliary=auxiliary, web_search=web)
    expected = [f'web_search="{mode}"'] if mode else []
    assert [arg for arg in argv if arg.startswith("web_search=")] == expected
    assert ("shell_tool" in argv) == (auxiliary or not native)
    assert not any("web_search_request" in arg for arg in argv)


@pytest.mark.parametrize(("prior_output", "error", "retry"), [
    (False, "400 Unsupported tool type: web_search", True),
    (False, "400 This model does not support tools", True),
    (True, "400 Unsupported tool type: web_search", False),
    (False, "401 model no longer available on this endpoint", False),
])
@pytest.mark.parametrize(("capability", "backend"), [("yes", "native"), ("unknown", "hybrid")])
def test_codex_retries_rejected_web_search_before_output(
    monkeypatch, prior_output, error, retry, capability, backend,
):
    calls = []
    adapter = CodexAppServerAdapter()
    monkeypatch.setattr(adapter, "native_web_capability", lambda _: capability)

    async def stream(turn, cancel_event):
        calls.append(turn.web_backend)
        if turn.web_backend == "builtin":
            assert turn.web_mcp
            yield RuntimeEvent("done")
            return
        yield RuntimeEvent("progress", "ready")
        if prior_output:
            yield RuntimeEvent("step", {"kind": "command"})
        raise RuntimeFailure(error)

    monkeypatch.setattr(adapter, "stream", stream)

    async def collect():
        return [event.kind async for event in stream_with_web(
            adapter, RuntimeTurn(
                messages=[], model=f"{capability}:{error}:{prior_output}", allow_native_tools=True,
            ),
            WebSearchConfig()
        )]

    if retry:
        assert asyncio.run(collect()) == ["progress", "progress", "done"]
    else:
        with pytest.raises(RuntimeFailure, match=error):
            asyncio.run(collect())
    assert calls == ([backend, "builtin"] if retry else [backend])
