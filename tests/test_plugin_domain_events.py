"""Tests for permissioned cross-plugin domain event publishing (EventBus + PluginGeneration)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import MappingProxyType

import pytest

from backend.core import config, events, storage
from backend.plugins.manager import PluginManager
from backend.plugins.manifest import load_manifest
from backend.plugins.models import FAILURE_LIMIT


def _write_plugin(
    root: Path,
    plugin_id: str,
    *,
    min_pa_version: str = "1.5.0",
    capabilities: list[str] | None = None,
    permissions: list[str] | None = None,
    hooks: list[dict] | None = None,
    code: str = "",
) -> Path:
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "id": plugin_id,
        "name": plugin_id,
        "version": "0.1.0",
        "description": "test plugin",
        "author": {"name": "test"},
        "license": "MIT",
        "min_pa_version": min_pa_version,
        "runtime": {"type": "python_inproc", "entry": "plugin:DemoPlugin", "timeout_sec": 5},
        "capabilities": capabilities or [],
        "permissions": permissions or [],
    }
    if hooks is not None:
        manifest["hooks"] = hooks
    (pkg / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (pkg / "plugin.py").write_text(
        code
        or (
            "from neko_plugin_sdk import PluginBase\n"
            "class DemoPlugin(PluginBase):\n"
            "    received = []\n"
            "    async def on_event(self, event, data):\n"
            "        self.received.append((event, data))\n"
        ),
        encoding="utf-8",
    )
    return pkg


@pytest.fixture
def host_root(tmp_path, monkeypatch, init_test_db):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "ROOT", tmp_path)
    monkeypatch.setattr(storage, "MEM", tmp_path / "memory")
    init_test_db()
    return tmp_path


def test_manifest_rejects_reserved_cross_plugin_and_low_version_publish(tmp_path: Path):
    # Low min_pa_version (< 1.5.0) rejected
    p_low = _write_plugin(
        tmp_path,
        "neko-plugin-alpha",
        min_pa_version="1.4.0",
        permissions=["events:publish:alpha.ready"],
    )
    with pytest.raises(ValueError, match="1.5.0"):
        load_manifest(p_low)

    # Reserved host namespace rejected
    p_reserved = _write_plugin(
        tmp_path,
        "neko-plugin-host",
        permissions=["events:publish:host.shutdown"],
    )
    with pytest.raises(ValueError, match="非保留命名空间"):
        load_manifest(p_reserved)

    # Cross-plugin namespace spoofing rejected
    p_spoof = _write_plugin(
        tmp_path,
        "neko-plugin-alpha",
        permissions=["events:publish:beta.ready"],
    )
    with pytest.raises(ValueError, match="非保留命名空间"):
        load_manifest(p_spoof)

    # Own namespace allowed at 1.5.0
    p_ok = _write_plugin(
        tmp_path,
        "neko-plugin-alpha",
        permissions=["events:publish:alpha.ready"],
    )
    loaded = load_manifest(p_ok)
    assert "events:publish:alpha.ready" in loaded["permissions"]


@pytest.mark.anyio
@pytest.mark.parametrize("receipt", [False, True])
async def test_domain_event_delivery_redaction_generation_queue_full_and_ping_pong(
    host_root: Path, tmp_path: Path, receipt
):
    src_dir = tmp_path / "src"
    _write_plugin(
        src_dir,
        "neko-plugin-alpha",
        capabilities=["hooks"],
        permissions=[
            "events:publish:alpha.ping",
            "events:subscribe:beta.pong",
        ],
        min_pa_version="1.7.0",
        hooks=[{"event": "beta.pong", "handler": "on_pong",
                **({"receipt_for": ["alpha.ping"]} if receipt else {})},
               {"event": "beta.pong", "handler": "ordinary_pong"}],
        code=(
            "from neko_plugin_sdk import PluginBase\n"
            "class DemoPlugin(PluginBase):\n"
            "    def __init__(self, ctx):\n"
            "        super().__init__(ctx)\n"
            "        self.pongs = []\n"
            "    async def ordinary_pong(self, event, data):\n        self.pongs.append(None)\n    async def on_pong(self, event, data):\n"
            "        self.pongs.append((event, data))\n"
            "        import asyncio\n        self.bounce = await asyncio.to_thread(self.ctx.emit_domain_event, 'alpha.ping', {'loop': True})\n"
        ),
    )
    _write_plugin(
        src_dir,
        "neko-plugin-beta",
        capabilities=["hooks"],
        permissions=[
            "events:subscribe:alpha.ping",
            "events:publish:beta.pong",
        ],
        hooks=[{"event": "alpha.ping", "handler": "on_ping"}],
        code=(
            "from neko_plugin_sdk import PluginBase\n"
            "class DemoPlugin(PluginBase):\n"
            "    def __init__(self, ctx):\n"
            "        super().__init__(ctx)\n"
            "        self.received = []\n"
            "        self.echo_result = None\n"
            "    async def on_ping(self, event, data):\n"
            "        self.received.append((event, data))\n"
            "        # Attempting to bounce back to alpha in the same causal chain must be blocked.\n"
            "        import asyncio\n        self.echo_result = await asyncio.to_thread(self.ctx.emit_domain_event, 'beta.pong', {'ok': True})\n"
        ),
    )

    mgr = PluginManager(host_root, builtins=host_root / "empty-builtin")
    await mgr.start()
    try:
        for pid in ("neko-plugin-alpha", "neko-plugin-beta"):
            st = await mgr.external("local", str(src_dir / pid), pid)
            await mgr.enable(pid, True, st["fingerprint"], confirm=True)

        alpha = mgr.get("neko-plugin-alpha")
        beta = mgr.get("neko-plugin-beta")

        # Unauthorized event returns False
        assert alpha.instance.ctx.emit_domain_event("alpha.other", {"x": 1}) is False
        assert alpha.instance.ctx.emit_domain_event("subtask.completed", {"x": 1}) is False

        # Invalid payload types (non-str key, cycle) raise ValueError
        with pytest.raises(ValueError):
            alpha.instance.ctx.emit_domain_event("alpha.ping", {1: "bad"})  # type: ignore[dict-item]
        cyclic: dict = {}
        cyclic["self"] = cyclic
        with pytest.raises(ValueError, match="循环引用"):
            alpha.instance.ctx.emit_domain_event("alpha.ping", cyclic)

        # Tuple + MappingProxyType normalized and secret redacted before dispatch
        ok = alpha.instance.ctx.emit_domain_event(
            "alpha.ping",
            MappingProxyType(
                {
                    "items": ("ok", "sk-1234567890abcdefghijklmnop"),
                    "nested": MappingProxyType({"token": "ghp_1234567890abcdefghijklmnopqrstuvwxyz"}),
                }
            ),
        )
        assert ok is True
        for _ in range(30):
            if beta.instance.received:
                break
            await asyncio.sleep(0.02)
        assert len(beta.instance.received) == 1
        _, payload = beta.instance.received[0]
        assert payload["items"][0] == "ok"
        assert "sk-1234567890" not in json.dumps(payload)
        assert "ghp_1234567890" not in json.dumps(payload)
        await beta.queue.join()
        await alpha.queue.join()
        assert beta.instance.echo_result is receipt
        if receipt:
            assert alpha.instance.pongs == [("beta.pong", {"ok": True})]
            assert alpha.instance.bounce is False
        else:
            assert alpha.instance.pongs == []

        # Tripped subscriber (failures >= FAILURE_LIMIT) -> returns False
        beta.failures = FAILURE_LIMIT
        assert alpha.instance.ctx.emit_domain_event("alpha.ping", {"k": "v"}) is False
        beta.failures = 0

        # Full queue -> returns False
        beta.worker.cancel()
        await asyncio.gather(beta.worker, return_exceptions=True)
        beta.queue = asyncio.Queue(maxsize=1)
        assert alpha.instance.ctx.emit_domain_event("alpha.ping", {"n": 1}) is True
        assert alpha.instance.ctx.emit_domain_event("alpha.ping", {"n": 2}) is False

        # Retired generation cannot emit after disable/unload
        old_ctx = alpha.instance.ctx
        await mgr.enable("neko-plugin-alpha", False)
        assert old_ctx.emit_domain_event("alpha.ping", {"after": "disable"}) is False
    finally:
        await mgr.close()


@pytest.mark.anyio
async def test_domain_event_rate_limit(host_root: Path, tmp_path: Path):
    src_dir = tmp_path / "src"
    _write_plugin(
        src_dir,
        "neko-plugin-alpha",
        permissions=["events:publish:alpha.tick"],
    )
    _write_plugin(
        src_dir,
        "neko-plugin-beta",
        capabilities=["hooks"],
        permissions=["events:subscribe:alpha.tick"],
        hooks=[{"event": "alpha.tick", "handler": "on_event"}],
    )
    mgr = PluginManager(host_root, builtins=host_root / "empty-builtin")
    await mgr.start()
    try:
        for pid in ("neko-plugin-alpha", "neko-plugin-beta"):
            st = await mgr.external("local", str(src_dir / pid), pid)
            await mgr.enable(pid, True, st["fingerprint"], confirm=True)
        alpha = mgr.get("neko-plugin-alpha")
        beta = mgr.get("neko-plugin-beta")
        beta.queue = asyncio.Queue(maxsize=100)
        accepted = sum(
            1
            for i in range(65)
            if alpha.instance.ctx.emit_domain_event("alpha.tick", {"i": i})
        )
        assert accepted == 60
    finally:
        await mgr.close()


@pytest.mark.anyio
async def test_domain_event_dag_budget_self_trigger_filter_hops_worker_thread_and_namespace_collision(
    host_root: Path, tmp_path: Path
):
    src_dir = tmp_path / "src"
    # Chain A -> B -> C -> D -> E (4 hops max: D->E is the 4th hop, E->F must be blocked)
    chain_ids = ("neko-plugin-hop1", "neko-plugin-hop2", "neko-plugin-hop3", "neko-plugin-hop4", "neko-plugin-hop5")
    for idx, pid in enumerate(chain_ids):
        ns = pid.removeprefix("neko-plugin-")
        next_ns = chain_ids[idx + 1].removeprefix("neko-plugin-") if idx + 1 < len(chain_ids) else ""
        perms = [f"events:publish:{ns}.step"]
        hooks = []
        if idx == 0:
            # Self-subscription to test self-trigger suppression.
            perms.append(f"events:subscribe:{ns}.step")
            hooks.append({"event": f"{ns}.step", "handler": "on_self"})
        if idx > 0:
            prev_ns = chain_ids[idx - 1].removeprefix("neko-plugin-")
            perms.append(f"events:subscribe:{prev_ns}.step")
            hook: dict = {"event": f"{prev_ns}.step", "handler": "on_step"}
            if idx == 1:
                hook["filter"] = {"kind": "go"}
            hooks.append(hook)
        code = (
            "from neko_plugin_sdk import PluginBase\n"
            "class DemoPlugin(PluginBase):\n"
            "    def __init__(self, ctx):\n"
            "        super().__init__(ctx)\n"
            "        self.received = []\n"
            "        self.self_hits = []\n"
            "        self.forwarded = None\n"
            "    async def on_self(self, event, data):\n"
            "        self.self_hits.append((event, data))\n"
            "    async def on_step(self, event, data):\n"
            "        self.received.append((event, data))\n"
            + (
                f"        self.forwarded = self.ctx.emit_domain_event('{ns}.step', {{'kind': 'go'}})\n"
                if next_ns
                else "        self.forwarded = self.ctx.emit_domain_event('hop5.step', {'kind': 'go'})\n"
            )
        )
        _write_plugin(src_dir, pid, capabilities=["hooks"], permissions=perms, hooks=hooks, code=code)

    # Add p6 subscribing to p5.step to verify 5th hop is blocked.
    _write_plugin(
        src_dir,
        "neko-plugin-hop6",
        capabilities=["hooks"],
        permissions=["events:subscribe:hop5.step"],
        hooks=[{"event": "hop5.step", "handler": "on_event"}],
    )
    # Add colliding namespace plugin "hop1" vs "neko-plugin-hop1"
    _write_plugin(src_dir, "hop1", permissions=["events:publish:hop1.step"])

    mgr = PluginManager(host_root, builtins=host_root / "empty-builtin")
    await mgr.start()
    try:
        for pid in (*chain_ids, "neko-plugin-hop6"):
            st = await mgr.external("local", str(src_dir / pid), pid)
            await mgr.enable(pid, True, st["fingerprint"], confirm=True)

        p1 = mgr.get("neko-plugin-hop1")
        p2 = mgr.get("neko-plugin-hop2")
        p5 = mgr.get("neko-plugin-hop5")
        p6 = mgr.get("neko-plugin-hop6")

        # DAG explosion rejected during recursive normalization (before json.dumps)
        leaf = {"s": "x" * 100}
        dag = leaf
        for _ in range(12):
            dag = {"a": dag, "b": dag}
        with pytest.raises(ValueError, match="超限|上限"):
            p1.instance.ctx.emit_domain_event("hop1.step", dag)

        # hook.filter mismatch -> returns False (no matching subscriber) and self-trigger suppressed
        assert p1.instance.ctx.emit_domain_event("hop1.step", {"kind": "skip"}) is False
        assert p1.instance.self_hits == []

        # Worker thread emission succeeds safely via host event loop and propagates 4 hops (p1->p2->p3->p4->p5), blocking p5->p6
        ok = await asyncio.to_thread(p1.instance.ctx.emit_domain_event, "hop1.step", {"kind": "go"})
        assert ok is True
        for _ in range(50):
            if p5.instance.forwarded is not None:
                break
            await asyncio.sleep(0.02)
        assert len(p2.instance.received) == 1
        assert len(p5.instance.received) == 1
        assert p5.instance.forwarded is False
        assert p6.instance.received == []
        assert p1.instance.self_hits == []

        # Broken subscriber skipped by is_package_ready
        p2.broken = True
        assert p1.instance.ctx.emit_domain_event("hop1.step", {"kind": "go"}) is False
        p2.broken = False

        # Namespace collision between neko-plugin-hop1 and hop1 blocks publishing
        st_col = await mgr.external("local", str(src_dir / "hop1"), "hop1")
        await mgr.enable("hop1", True, st_col["fingerprint"], confirm=True)
        assert p1.instance.ctx.emit_domain_event("hop1.step", {"kind": "go"}) is False

        # Uninstall clears publish rate-limit buckets
        await mgr.uninstall("hop1")
        assert "hop1" not in mgr._event_bus.publish_buckets
    finally:
        await mgr.close()


@pytest.mark.anyio
async def test_domain_hook_notifications_use_host_gate(
    host_root, tmp_path, monkeypatch
):
    from datetime import UTC, datetime

    from backend.core import delivery_gate

    monkeypatch.setattr(
        delivery_gate, "local_now", lambda: datetime(2026, 1, 2, 2, tzinfo=UTC)
    )
    src_dir = tmp_path / "src"
    publisher = "neko-plugin-alpha"
    subscriber = "neko-plugin-beta"
    _write_plugin(src_dir, publisher, permissions=["events:publish:alpha.ready"])
    _write_plugin(
        src_dir,
        subscriber,
        capabilities=["hooks"],
        permissions=[
            "events:subscribe:alpha.ready",
            "events:subscribe:approval.required",
        ],
        hooks=[
            {"event": "alpha.ready", "handler": "on_event"},
            {"event": "approval.required", "handler": "on_event"},
        ],
        code=(
            "from neko_plugin_sdk import DeliveryResult, NotificationMessage, PluginBase\n"
            "class DemoPlugin(PluginBase):\n"
            "    channel_id = 'test'\n"
            "    def __init__(self, ctx):\n"
            "        super().__init__(ctx)\n"
            "        self.sent = []\n"
            "        self.results = []\n"
            "    async def send(self, message):\n"
            "        self.sent.append(message)\n"
            "        return DeliveryResult(True, self.channel_id)\n"
            "    async def on_event(self, event, data):\n"
            "        message = NotificationMessage(event, data.get('category', ''), category=data.get('category', 'general'))\n"
            "        result = await self.ctx.deliver_with_dedup(self, message)\n"
            "        self.results.append(result)\n"
            "        return result\n"
        ),
    )
    mgr = PluginManager(host_root, builtins=host_root / "empty-builtin")
    await mgr.start()
    try:
        for pid in (publisher, subscriber):
            st = await mgr.external("local", str(src_dir / pid), pid)
            await mgr.enable(pid, True, st["fingerprint"], confirm=True)
        ctx = mgr.get(publisher).instance.ctx
        beta = mgr.get(subscriber)
        for category in ("approval", "manual"):
            assert ctx.emit_domain_event("alpha.ready", {"category": category})
            await asyncio.wait_for(beta.queue.join(), 5)
        assert [r.skipped_reason for r in beta.instance.results] == [
            "gate:quiet_hours"
        ] * 2
        assert beta.instance.sent == [] and beta.failures == 0

        assert events.emit_domain_event("approval.required", {"approval_id": "host-1"})
        await asyncio.sleep(0)  # Let the host callback enqueue the event.
        await asyncio.wait_for(beta.queue.join(), 5)
        [sent] = beta.instance.sent
        assert sent.title == "approval.required" and sent.bypass_quiet_hours
    finally:
        await mgr.close()
