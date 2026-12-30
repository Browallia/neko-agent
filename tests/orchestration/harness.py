"""Isolated database and protocol-level runtime for orchestration trajectories."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from dataclasses import dataclass, field

import pytest

from backend import app as web
from backend.agent import tools
from backend.core import config, retrieval, storage
from backend.core.web_search_config import WebSearchConfig
from backend.knowledge.router import SECRET
from backend.runtime import continuations, runners, subtask_review, subtasks
from backend.runtime.adapters import registry
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeIdleTimeout,
    RuntimeTurn,
)


@dataclass
class Script:
    events: list[RuntimeEvent] = field(default_factory=lambda: [
        RuntimeEvent("delta", "已完成。"),
        RuntimeEvent("done", meta={"finish_reason": "stop"}),
    ])
    failure: Exception | None = None
    entered: asyncio.Event | None = None
    release: asyncio.Event | None = None


class ScriptedRuntimeAdapter:
    def __init__(self, name: str):
        self.name = name
        self.turns: list[RuntimeTurn] = []
        self.scripts: deque[Script] = deque()

    def queue(self, *events: RuntimeEvent, failure: Exception | None = None,
              entered: asyncio.Event | None = None, release: asyncio.Event | None = None):
        self.scripts.append(Script(list(events), failure, entered, release))

    def is_configured(self) -> bool:
        return True

    async def probe_health(self) -> RuntimeHealth:
        return RuntimeHealth(True, "ready")

    async def stream(self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None):
        self.turns.append(turn)
        script = self.scripts.popleft() if self.scripts else Script()
        if script.entered:
            script.entered.set()
        if script.release:
            await script.release.wait()
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError
        for event in script.events:
            yield event
        if script.failure:
            raise script.failure


class FakeMainAgent:
    def __init__(self):
        self.prompts: list[str] = []
        self.turns: list[dict] = []
        self.actions: deque[tuple[str, dict]] = deque()

    def run_turn(self, turn, prompt, _provider, _model, **_kwargs):
        self.prompts.append(prompt)
        self.turns.append(turn)
        if self.actions:
            name, args = self.actions.popleft()
            ok, payload, _, _ = tools.execute_tool(name, args, turn)
            assert ok, payload
        yield {"finish": {"reply": "续跑已交付。", "tool_calls": []}}


class InvariantChecker:
    def __init__(self, harness: OrchestrationHarness):
        self.harness = harness

    def delivery_unique(self, tid: int):
        with storage.database() as db:
            row = db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone()
            callbacks = db.execute(
                "SELECT * FROM messages WHERE callback_subtask_id=?", (tid,)
            ).fetchall()
            plans = continuations.active_claims_for_subtask(db, tid)
            meta = subtasks._json_object(row["runner_meta"])
            assert len(callbacks) <= 1
            for callback in callbacks:
                assert "<closeout>" not in (callback["reply"] or "")
                assert not SECRET.search(callback["reply"] or "")
                indexed = db.execute(
                    "SELECT content,reply FROM message_fts WHERE rowid=?", (callback["id"],)
                ).fetchone()
                expected = (
                    " ".join(retrieval.tokenize(callback["content"] or "")),
                    " ".join(retrieval.tokenize(callback["reply"] or "")),
                )
                assert indexed is not None and tuple(indexed) == expected
            if callbacks:
                assert not subtasks.has_deferred_delivery(meta)
            if row["status"] in continuations.TERMINAL and not plans:
                assert not subtasks.has_deferred_delivery(meta)
            return callbacks

    def gate_not_deferred_by_downstream(self, tid: int):
        row = self.harness.row(tid)
        assert row["task_mode"] in ("review", "design")
        assert not metadata(row).get("delivery_deferred_by_downstream")

    def queue_upstream_independent(self, upstream: int, downstream: int):
        row = self.harness.row(downstream)
        assert row["dependency_mode"] == "queue"
        assert upstream in json.loads(row["depends_on_json"])
        callbacks = self.delivery_unique(upstream)
        assert len(callbacks) == 1
        assert not metadata(self.harness.row(upstream)).get("deferred_delivery_completed")
        return callbacks[0]


class OrchestrationHarness:
    def __init__(self, tmp_path, monkeypatch, init_test_db):
        self.root = tmp_path
        self.patch = monkeypatch
        for module in (config, storage):
            monkeypatch.setattr(module, "ROOT", tmp_path)
        monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
        monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(tmp_path))
        monkeypatch.setattr(config, "CODEX_BIN", "fake-codex")
        monkeypatch.setattr(config, "CLAUDE_BIN", "fake-claude", raising=False)
        monkeypatch.setattr(config, "AGY_BIN", "fake-agy")
        monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
        monkeypatch.setattr(config, "CODEX_SANDBOX", "danger-full-access")
        monkeypatch.setattr(runners, "available_routes", lambda: {
            p: ["test"] for p in ("codex", "claude", "agy", "dsh", "deepseek")
        })
        monkeypatch.setattr(subtasks, "is_runner_quota_exhausted", lambda _p: False)
        monkeypatch.setattr(subtasks.codex_catalog, "resolve_effort", lambda *_a, **_k: "")
        monkeypatch.setattr(storage, "web_search_settings", lambda: WebSearchConfig(mode="off"))
        monkeypatch.setattr(runners.plugins, "schemas", lambda: [])

        async def no_mcp(_registry):
            return None

        monkeypatch.setattr(runners.mcp_tools, "mount", no_mcp)
        monkeypatch.setattr(subtask_review, "submit", lambda *_a, **_k: None)
        monkeypatch.setattr("backend.knowledge.organizer.submit", lambda _turn: None)
        monkeypatch.setattr("backend.knowledge.organizer.submit_subtask_wiki", lambda _t: None)
        monkeypatch.setattr(web, "selection", lambda: ("ollama", "test"))
        monkeypatch.setattr(web, "offline", lambda _p: False)
        monkeypatch.setattr(web.compaction, "maybe_auto_compact", lambda **_k: None)
        self.adapters = {}
        for provider in ("codex", "claude", "agy", "dsh", "deepseek"):
            adapter = ScriptedRuntimeAdapter(provider)
            monkeypatch.setitem(registry._ADAPTERS, provider, adapter)
            self.adapters[provider] = adapter
        self.main = FakeMainAgent()
        monkeypatch.setattr(web.agent, "run_turn", self.main.run_turn)
        init_test_db()
        self.source = self.new_source()
        self.check = InvariantChecker(self)

    def close(self):
        for handle in list(subtasks._active_handles.values()):
            if not handle.loop.is_closed():
                handle.loop.call_soon_threadsafe(handle.cancel_event.set)
        for _, loop, event in list(subtasks._cancel_events.values()):
            if not loop.is_closed():
                loop.call_soon_threadsafe(event.set)
        for task in list(subtasks._running_tasks.values()):
            if not task.done() and not task.get_loop().is_closed():
                task.get_loop().call_soon_threadsafe(task.cancel)
        subtasks._running_tasks.clear()
        subtasks._active_handles.clear()
        subtasks._cancel_events.clear()
        with subtasks._waiting_approval_lock:
            subtasks._waiting_approval_counts.clear()
            subtasks._waiting_approval_tids.clear()

    def new_source(self):
        with storage.database() as db:
            return db.execute(
                "INSERT INTO messages(domain,content,reply,created_at,archived) "
                "VALUES('work','编排验证','收到',?,0)", (subtasks.now(),)
            ).lastrowid

    def dispatch(self, *, source=None, **kwargs):
        args = {"title": "测试任务", "prompt": "执行编排验证", "target_provider": "codex",
                "target_model": "test", **kwargs}
        mid = source or self.source
        with storage.database() as db:
            turn = storage.fetch_turn(db, mid)
        ok, payload, _, _ = tools.execute_tool("dispatch_subtask", args, turn)
        assert ok, payload
        return payload["subtask_id"]

    def plan(self, *ids, source=None, mode="all_done", **options):
        mid = source or self.source
        with storage.database() as db:
            turn = storage.fetch_turn(db, mid)
        ok, payload, _, _ = tools.execute_tool("schedule_continuation", {
            "wait_for_subtask_ids": list(ids), "instruction": "汇总前置工作", "trigger_mode": mode, **options,
        }, turn)
        assert ok, payload
        return payload["plan"]["id"]

    def row(self, tid):
        with storage.database() as db:
            return dict(db.execute("SELECT * FROM subtasks WHERE id=?", (tid,)).fetchone())

    def plan_row(self, pid):
        with storage.database() as db:
            return dict(db.execute("SELECT * FROM continuation_plans WHERE id=?", (pid,)).fetchone())

    def callbacks(self, tid):
        with storage.database() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM messages WHERE callback_subtask_id=? ORDER BY id", (tid,)
            )]

    def add_pending_image(self, tid):
        image_id = f"test-image-{tid}"
        with storage.database() as db:
            db.execute(
                """INSERT INTO reply_media(
                     id,subtask_id,name,mime,size_bytes,width,height,sha256,rel_path,created_at
                   ) VALUES(?,?,'result.png','image/png',1,1,1,?,'result.png',?)""",
                (image_id, tid, image_id, subtasks.now()),
            )
        return image_id

    def finish(self, tid, attempt, status, result=None, error=None, **kwargs):
        # Matrix tests bypass the adapter; settle the enqueued initial inbox turn first.
        with storage.database() as db:
            db.execute(
                "UPDATE subtask_messages SET status='done' "
                "WHERE subtask_id=? AND role='user' AND status='pending'", (tid,)
            )
        subtasks.finish(tid, attempt, status, result, error, **kwargs)

    async def step_subtask(self):
        task = subtasks.claim()
        if task:
            await subtasks.execute(task)
        return task

    async def step_continuation(self):
        ready = continuations.next_turn()
        if ready:
            pid, turn = ready
            list(web.continuation_reply(turn))
            continuations.finish_delivery(pid, turn["id"], turn.get("_continuation_error"))
        return ready

    async def run_until_quiescent(self, max_steps=20):
        for _ in range(max_steps):
            if await self.step_subtask():
                continue
            if await self.step_continuation():
                continue
            return
        raise AssertionError("编排未在步数上限内收敛")

    async def dual_claim(self):
        first, second = await asyncio.gather(
            asyncio.to_thread(subtasks.claim), asyncio.to_thread(subtasks.claim)
        )
        return first, second

    async def dual_workers(self, ids):
        settled = threading.Event()
        seen = set()
        original_finish = subtasks.finish

        def tracked_finish(tid, *args, **kwargs):
            result = original_finish(tid, *args, **kwargs)
            seen.add(tid)
            if set(ids) <= seen:
                settled.set()
            return result

        with self.patch.context() as patch:
            patch.setattr(subtasks, "finish", tracked_finish)
            workers = [asyncio.create_task(subtasks.worker()) for _ in range(2)]
            try:
                assert await asyncio.to_thread(settled.wait, 2)
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)


@pytest.fixture
def harness(tmp_path, monkeypatch, init_test_db):
    instance = OrchestrationHarness(tmp_path, monkeypatch, init_test_db)
    try:
        yield instance
        from backend.safety.policy import get_safety_context

        assert get_safety_context().scope_type == "main_chat"
    finally:
        instance.close()


def closeout_text(status="done", risk=""):
    return ("交付内容。\n<closeout>\n" + f"status: {status}\nanswer: 已核查\n"
            + (f"risk: {risk}\n" if risk else "") + "</closeout>")


def metadata(row):
    return json.loads(row["runner_meta"] or "{}")


__all__ = [
    "FakeMainAgent", "InvariantChecker", "OrchestrationHarness", "RuntimeEvent",
    "RuntimeFailure", "RuntimeIdleTimeout", "ScriptedRuntimeAdapter", "closeout_text",
    "harness", "metadata",
]
