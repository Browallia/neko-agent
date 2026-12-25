"""Version discovery and authenticated, explicitly requested updates."""

import asyncio
import os
import random
import re
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from backend.core import config, events
from backend.ops import release, server_ctl, update_deploy, update_gate, updater
from backend.ops import server_runtime as runtime
from backend.version import DB_SCHEMA_VERSION, VERSION, build_id

router = APIRouter()
CHECK_INTERVAL = 6 * 3600
CHECK_COOLDOWN = 30
CHECK_WATCH_INTERVAL = 5


class Discovery:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.latest = None
        self.etag = ""
        self.checked_at = float("-inf")
        self.error = None

    async def check(self):
        async with self.lock:
            if not release.discovery_enabled() or time.monotonic() - self.checked_at < CHECK_COOLDOWN:
                return
            try:
                latest, self.etag = await asyncio.to_thread(release.discover, self.etag or "")
                if latest is not None:
                    self.latest = latest
                self.error = None
            except updater.ERRORS as exc:
                self.error = updater.safe_error(exc)
            self.checked_at = time.monotonic()
        events.publish("update_status")

    async def watch_transaction(self):
        path = config.ROOT / "runtime"
        previous = None
        while True:
            delay = CHECK_WATCH_INTERVAL
            try:
                tx = update_gate.transaction(path)
                restart = server_ctl.restart_status(path)
                if events.is_draining() or (restart and restart.get("status") not in runtime.TERMINAL):
                    await asyncio.to_thread(server_ctl.reconcile_status, path)
                    restart = server_ctl.restart_status(path)
                    delay = 1
                marker = (tx.get("id"), tx.get("updated_at"), restart.get("timestamp"), build_id(config.PROJECT_ROOT))
                if previous is not None and marker != previous:
                    events.publish("update_status")
                previous = marker
                if tx and tx.get("status") not in updater.TERMINAL:
                    delay = 1
            except (OSError, ValueError):
                pass
            await asyncio.sleep(delay)

    async def poll(self):
        if not release.discovery_enabled():
            return
        await asyncio.sleep(120 + random.uniform(0, 60))
        while True:
            await self.check()
            await asyncio.sleep(CHECK_INTERVAL + random.uniform(0, 600))


def readonly():
    configured = os.getenv("NEKO_UPDATE_READONLY")
    if configured is None:
        # systemd's default KillMode also terminates detached child processes.
        return bool(os.getenv("INVOCATION_ID"))
    return configured.lower() in {"1", "true", "yes"}


def can_manage(request):
    return request.app.state.authorize_update(request)


def require_manage(request, *, write=False):
    if not can_manage(request):
        raise HTTPException(403, "更新操作需要本机访问或管理员令牌")
    if write and readonly():
        raise HTTPException(403, "当前服务要求从托管器外部使用更新 CLI")


def discover_state(request):
    return request.app.state.update_discovery


DISK_VERSION = re.compile(rf"""^VERSION[ \t]*=[ \t]*(["'])({release.VERSION_PATTERN})\1[ \t]*(?:\#.*)?$""", re.MULTILINE)


def read_disk_version(root: Path) -> str | None:
    try:
        with (root / "backend/version.py").open(encoding="utf-8") as source:
            text = source.read(16 << 10)
        if match := DISK_VERSION.search(text):
            release.version_key(match[2])
            return match[2]
    except (OSError, ValueError):
        pass
    return None


def version_info(request):
    mode = update_deploy.deployment(config.PROJECT_ROOT)
    state = discover_state(request)
    manifest = state.latest or {}
    current = getattr(request.app.state, "server_launch", None) or {}
    tx = updater.status(config.ROOT / "runtime")
    allowed = can_manage(request)
    disk_version = read_disk_version(config.PROJECT_ROOT)
    disk_build = build_id(config.PROJECT_ROOT)
    try:
        restart = server_ctl.restart_status(config.ROOT / "runtime")
    except (OSError, ValueError):
        restart = {}
    if not runtime.same_instance(
        {"pid": restart.get("old_pid"), "started_at": restart.get("old_started_at")},
        {"pid": os.getpid(), "started_at": getattr(request.app.state, "started_at", None)},
    ):
        restart = {}
    return {
        "current_version": VERSION,
        "build_id": request.app.state.build_id,
        "build_drift": disk_build != request.app.state.build_id,
        "disk_build_id": disk_build,
        "restart_status": {key: restart[key] for key in (
            "id", "status", "active_subtasks", "busy_reasons", "deadline_at", "error",
        ) if key in restart} if restart else None,
        "can_restart": allowed and not readonly() and current.get("policy", (None,))[0] in {
            "standalone", "hook", "supervised",
        },
        "db_schema_version": DB_SCHEMA_VERSION,
        "deploy_mode": mode,
        "latest_version": manifest.get("version"),
        "latest_release": {
            "version": manifest["version"],
            "published_at": manifest.get("published_at"),
            "highlights": manifest.get("highlights", []),
            "highlights_truncated": manifest.get("highlights_truncated", False),
            "notes_url": manifest.get("release_notes_url"),
            "breaking": bool(manifest.get("breaking")),
            "requires_manual_upgrade": bool(manifest.get("requires_manual_upgrade")),
        } if manifest else None,
        "disk_version": disk_version,
        "restart_required": bool(disk_version and not updater.version_not_newer(disk_version, VERSION)),
        "policy": {"mode": "notify" if release.discovery_enabled() else "off"},
        "update_available": bool(manifest) and not updater.version_not_newer(manifest["version"], VERSION),
        "can_check": allowed and release.discovery_enabled(),
        "can_apply": (
            allowed and not readonly() and release.discovery_enabled()
            and mode != "external" and current.get("policy", (None,))[0] in {"standalone", "hook", "supervised"}
            and not manifest.get("breaking") and not manifest.get("requires_manual_upgrade")
        ),
        "pending_update": {key: tx[key] for key in ("status", "target_version", "error", "rollback_error") if key in tx},
        "last_error": state.error,
    }


@router.get("/api/version")
def version(request: Request):
    return version_info(request)


@router.post("/api/system/update/check")
async def check(request: Request):
    require_manage(request)
    await discover_state(request).check()
    return version_info(request)


def action(operation: Callable, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except updater.ERRORS as exc:
        raise HTTPException(409, updater.safe_error(exc)) from None


@router.post("/api/system/update/apply", status_code=202)
def apply(request: Request):
    require_manage(request, write=True)
    state = discover_state(request)
    if not version_info(request)["can_apply"]:
        raise HTTPException(409, "当前安装不支持网页更新")
    if state.error:
        raise HTTPException(409, "最近一次版本检查失败，请重新检查")
    if not state.latest or updater.version_not_newer(state.latest["version"], VERSION):
        raise HTTPException(409, "请先检查是否有新版本")
    tx = action(
        updater.launch, config.ROOT / "runtime", config.PROJECT_ROOT, "apply",
        expected=state.latest["version"],
    )
    events.publish("update_status")
    return {"status": tx["status"], "target_version": state.latest["version"]}


@router.post("/api/system/update/cancel", status_code=202)
def cancel(request: Request):
    require_manage(request, write=True)
    result = action(updater.cancel, config.ROOT / "runtime")
    events.publish("update_status")
    return result


@router.post("/api/system/restart", status_code=202)
async def restart(request: Request):
    require_manage(request, write=True)
    if not version_info(request)["can_restart"]:
        raise HTTPException(409, "当前服务需通过托管器重启")
    path = config.ROOT / "runtime"
    try:
        server = runtime.read_json(path / "server.json")
        if not runtime.same_instance(server, {"pid": os.getpid(), "started_at": request.app.state.started_at}):
            raise server_ctl.RestartError("server registration changed")
        result = await server_ctl.schedule(path, server, tuple(server["policy"]), {
            "wait_idle": server_ctl.WAIT_IDLE, "delay": 0, "timeout": 30, "force": False, "force_kill": False,
        })
    except updater.ERRORS:
        raise HTTPException(409, "暂时无法发起重启，请稍后再试") from None
    return {"status": result["status"], "id": result["id"]}


@router.post("/api/system/restart/cancel", status_code=202)
async def cancel_restart(request: Request):
    require_manage(request, write=True)
    path = config.ROOT / "runtime"
    try:
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise ValueError("missing restart id")
        return server_ctl.cancel_restart(path, {
            "pid": os.getpid(), "started_at": request.app.state.started_at,
        }, data["id"])
    except updater.ERRORS:
        raise HTTPException(409, "这次重启已结束或正在进行，无法取消") from None
