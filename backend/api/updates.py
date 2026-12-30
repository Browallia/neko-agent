"""Version discovery and authenticated, explicitly requested updates."""

import asyncio
import logging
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
PAIRED_RESTART_COOLDOWN = 60
RESTART_POLICIES = {"standalone", "hook", "supervised"}
logger = logging.getLogger("uvicorn.error")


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
                marker = (
                    tx.get("id"), tx.get("updated_at"), restart.get("timestamp"),
                    build_id(config.PROJECT_ROOT, disk=True), read_disk_versions(config.PROJECT_ROOT),
                )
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
    if write:
        action(update_deploy.require_managed_update, config.PROJECT_ROOT)


def discover_state(request):
    return request.app.state.update_discovery


DISK_VERSION = re.compile(rf"""^VERSION[ \t]*=[ \t]*(["'])({release.VERSION_PATTERN})\1[ \t]*(?:\#.*)?$""", re.MULTILINE)
DISK_SCHEMA_VERSION = re.compile(r"^DB_SCHEMA_VERSION[ \t]*=[ \t]*([0-9]{1,10})[ \t]*(?:#.*)?$", re.MULTILINE)


def read_disk_versions(root: Path) -> tuple[str | None, int | None]:
    try:
        with (root / "backend/version.py").open(encoding="utf-8") as source:
            metadata = source.read(16 << 10)
    except (OSError, ValueError):
        return None, None
    version = DISK_VERSION.search(metadata)
    schema = DISK_SCHEMA_VERSION.search(metadata)
    return (version[2] if version and len(version[2]) <= 40 else None,
            int(schema[1]) if schema else None)


def restart_info(request):
    root = config.PROJECT_ROOT
    disk_version, disk_schema = read_disk_versions(root)
    disk_build = build_id(root, disk=True)
    build_drift = disk_build != request.app.state.build_id
    schema_drift = disk_schema is not None and disk_schema > DB_SCHEMA_VERSION
    restart_required = bool(disk_version and not updater.version_not_newer(disk_version, VERSION))
    try:
        restart = server_ctl.restart_status(config.ROOT / "runtime")
    except (OSError, ValueError):
        restart = {}
    # A replacement may show verification progress, but must not expose the
    # previous server's cancellable handle or revive a completed notice.
    replacement_phase = restart.get("phase") if restart.get("new_pid") == os.getpid() else None
    if not runtime.same_instance(
        {"pid": restart.get("old_pid"), "started_at": restart.get("old_started_at")},
        {"pid": os.getpid(), "started_at": getattr(request.app.state, "started_at", None)},
    ):
        restart = {}
    if restart and update_gate.paused(config.ROOT / "runtime"):
        restart["phase"] = "CHECKPOINT_WAIT"
    pending = build_drift or schema_drift or restart_required or restart.get("status") in {"deferred_busy", "failed"}
    waiting = restart.get("status") in server_ctl.CANCELLABLE
    device_id = getattr(request.state, "device_id", None)
    paired_restart = waiting and device_id
    authorize_restart = request.app.state.authorize_restart
    current = getattr(request.app.state, "server_launch", None) or {}
    policy_block = None
    if readonly():
        policy_block = "readonly"
    elif current.get("policy", (None,))[0] not in RESTART_POLICIES:
        policy_block = "requires_policy"
    reason = policy_block if authorize_restart(request, pending_restart=pending) else "auth"
    cancel_reason = reason
    if paired_restart and not pending and authorize_restart(request, pending_restart=True):
        cancel_reason = policy_block
    return {
        "build_drift": build_drift,
        "disk_build_id": disk_build,
        "disk_version": disk_version,
        "disk_schema_version": disk_schema,
        "schema_drift": schema_drift,
        "restart_phase": replacement_phase or restart.get("phase", "IDLE"),
        "restart_required": restart_required,
        "restart_status": {key: restart[key] for key in (
            "id", "status", "phase", "active_subtasks", "busy_reasons", "deadline_at", "error",
        ) if key in restart} if restart else None,
        "can_restart": reason is None,
        "can_cancel_restart": waiting and cancel_reason is None,
        "restart_block_reason": reason,
    }, cancel_reason


def version_info(request):
    mode = update_deploy.deployment(config.PROJECT_ROOT)
    manual = update_deploy.manual_update_commands(config.PROJECT_ROOT, mode=mode)
    state = discover_state(request)
    manifest = state.latest or {}
    current = getattr(request.app.state, "server_launch", None) or {}
    tx = updater.status(config.ROOT / "runtime", current_version=VERSION)
    allowed = can_manage(request)
    restart, _ = restart_info(request)
    return {
        "current_version": VERSION,
        "build_id": request.app.state.build_id,
        **restart,
        "db_schema_version": DB_SCHEMA_VERSION,
        "deploy_mode": mode,
        **({"update_block_reason": "windows_manual", "manual_update_commands": manual} if manual else {}),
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
        "policy": {"mode": "notify" if release.discovery_enabled() else "off"},
        "update_available": bool(manifest) and not updater.version_not_newer(manifest["version"], VERSION),
        "can_check": allowed and release.discovery_enabled(),
        "can_apply": (
            allowed and not manual and not readonly() and release.discovery_enabled()
            and mode != "external" and current.get("policy", (None,))[0] in RESTART_POLICIES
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


def require_restart(request, *, cancelling=False):
    restart, cancel_reason = restart_info(request)
    reason = cancel_reason if cancelling else restart["restart_block_reason"]
    if reason == "auth":
        raise HTTPException(403, "这台设备目前没有重启权限")
    if reason == "readonly":
        raise HTTPException(403, "当前服务需在网页之外重启")
    if reason == "requires_policy":
        raise HTTPException(409, "当前服务需通过托管器重启")


@router.post("/api/system/restart", status_code=202)
async def restart(request: Request):
    body = await request.body()
    if body:
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(422, "重启请求格式无效") from None
        if not isinstance(data, dict) or data.get("force", False) is not False or data.get("force_kill", False) is not False:
            raise HTTPException(403, "网页仅支持平滑重启")
    require_restart(request)
    state = request.app.state
    device_id = getattr(request.state, "device_id", None)
    triggered_by = f"device:{device_id}" if device_id else "host"
    now = time.monotonic()
    last = getattr(state, "last_paired_restart", float("-inf"))
    if device_id and now - last < PAIRED_RESTART_COOLDOWN:
        raise HTTPException(429, "请等一分钟再尝试重启")
    path = config.ROOT / "runtime"
    reserved = scheduled = False
    try:
        server = runtime.read_json(path / "server.json")
        if not runtime.same_instance(server, {"pid": os.getpid(), "started_at": state.started_at}):
            raise server_ctl.RestartError("server registration changed")
        if device_id:
            state.last_paired_restart = now
            reserved = True
        result = await server_ctl.schedule(path, server, tuple(server["policy"]), {
            "wait_idle": server_ctl.WAIT_IDLE, "delay": 0, "timeout": 30, "force": False, "force_kill": False,
            "triggered_by": triggered_by,
        }, app=request.app)
        scheduled = True
    except updater.ERRORS:
        raise HTTPException(409, "暂时无法发起重启，请稍后再试") from None
    finally:
        if reserved and not scheduled and state.last_paired_restart == now:
            state.last_paired_restart = last
    logger.info("Web restart scheduled id=%s triggered_by=%s", result["id"], triggered_by)
    return {"status": result["status"], "id": result["id"]}


@router.post("/api/system/restart/cancel", status_code=202)
async def cancel_restart(request: Request):
    path = config.ROOT / "runtime"
    try:
        data = await request.json()
    except ValueError:
        data = None
    require_restart(request, cancelling=True)
    try:
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise ValueError("missing restart id")
        result = server_ctl.cancel_restart(path, {
            "pid": os.getpid(), "started_at": request.app.state.started_at,
        }, data["id"], "new_chat" if data.get("defer") else None)
        if scheduler := getattr(request.app.state, "chat_scheduler", None):
            scheduler.kick()
    except updater.ERRORS:
        raise HTTPException(409, "这次重启已结束或正在进行，无法取消") from None
    device_id = getattr(request.state, "device_id", None)
    logger.info("Web restart cancelled id=%s triggered_by=%s", data["id"], f"device:{device_id}" if device_id else "host")
    return result


@router.post("/api/system/restart/checkpoint", status_code=202)
async def checkpoint_restart(request: Request):
    require_restart(request, cancelling=True)
    try:
        data = await request.json()
        if not isinstance(data, dict) or data.get("confirmed") is not True:
            raise ValueError("confirmation required")
        update_gate.pause_at_checkpoint(config.ROOT / "runtime", data.get("id"))
    except (ValueError, OSError, KeyError):
        raise HTTPException(409, "请重新确认当前重启窗口") from None
    events.publish("update_status")
    return {"status": "checkpoint_wait"}


@router.post("/api/system/restart/grant", status_code=201)
def grant_worker_restart(request: Request, task_id: int, proposal_id: str):
    """Exchange an explicit option receipt for one short-lived worker restart."""
    from backend.core import storage

    require_restart(request)
    if not request.app.state.authorize_update(request):
        raise HTTPException(403, "仅主机可授权子任务重启")
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT m.id FROM messages m JOIN subtasks t ON (
              m.id IN (t.message_id,t.anchor_message_id) OR m.callback_subtask_id=t.id OR
              CASE WHEN json_valid(m.decision) THEN json_extract(m.decision,'$.resolution.reply_message_id')
                   IN (t.message_id,t.anchor_message_id) END)
          WHERE t.id=? AND t.owner='main' AND json_valid(m.decision)
          AND json_extract(m.decision,'$.proposal_id')=?
          AND json_extract(m.decision,'$.intent')='restart'
          AND json_extract(m.decision,'$.resource_key')='deploy:neko-agent'
          AND json_extract(m.decision,'$.status')='resolved'
          AND json_extract(m.decision,'$.resolution.mode')='option'
          AND EXISTS (SELECT 1 FROM json_each(m.decision,'$.questions') q,
               json_each(q.value,'$.options') opt, json_each(m.decision,'$.resolution.answers') a
            WHERE json_extract(a.value,'$.question_id')=json_extract(q.value,'$.id')
              AND json_extract(a.value,'$.mode')='option'
              AND json_extract(opt.value,'$.id')=json_extract(a.value,'$.option_id')
              AND json_extract(opt.value,'$.action_id')='confirm')""",
            (task_id, proposal_id),
        ).fetchone()
        if (
            not row
            or not db.execute(
                """INSERT OR IGNORE INTO approved_changes VALUES(?,?,unixepoch()+120)
                RETURNING proposal_id""",
                (proposal_id, task_id),
            ).fetchone()
        ):
            raise HTTPException(409, "需要尚未使用的重启确认提案")
    return {"proposal_id": proposal_id, "expires_in": 120}
