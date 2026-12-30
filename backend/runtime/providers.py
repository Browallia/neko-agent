"""Provider diagnostics and short-lived sign-in sessions. Never expose CLI output."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
from contextlib import suppress
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, SecretStr

from backend.core import config, fs_security, process_control
from backend.runtime import quotas, runners
from backend.runtime.adapters import (
    claude_resident,
    codex_resident,
    dsh_acp,
    dsh_config,
)
from backend.runtime.adapters import copilot as copilot_adapter

api = APIRouter(prefix="/api/providers")

Provider = Literal["agy", "codex", "copilot"]
KEY = "DEEPSEEK_API_KEY"
_credentials = Lock()
_LOGIN_TIMEOUT = 180
_COPILOT_PANEL_WAIT = 1.5
_COPILOT_PROBE_TTL = 30.0
_copilot_probe_task: asyncio.Task[dict] | None = None
_copilot_probe_key: tuple | None = None
_copilot_probe_until = 0.0
_copilot_last_check: tuple[tuple, str, float] | None = None
_PROBE_ERRORS = (
    OSError,
    httpx.HTTPError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: SecretStr


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["browser", "api_key", "code"] = "browser"
    api_key: SecretStr | None = None
    code: SecretStr | None = None
    session_id: str | None = None


def checked(value: SecretStr | None):
    key = value.get_secret_value().strip() if value else ""
    if not re.fullmatch(r"sk-[a-zA-Z0-9_-]{12,300}", key):
        raise HTTPException(422, "请检查 API Key 格式")
    return key


def persist(value: str):
    """Serialize only the commit. A failed verification cannot overwrite a working key."""
    with _credentials:
        root = config.ROOT.resolve()
        if root.is_relative_to(config.PROJECT_ROOT):
            raise HTTPException(409, "请将 AGENT_HOME 设在项目目录之外")
        path = root / "secrets.json"
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = config.read_secrets()
            if value:
                data[KEY] = value
            else:
                data.pop(KEY, None)
            if data:
                fs_security.atomic_write_text(path, json.dumps(data), private=True)
            else:
                path.unlink(missing_ok=True)
        except (ValueError, OSError):
            raise HTTPException(500, "无法更新本机凭证文件，请检查权限与格式") from None
        config.activate_deepseek(value)
        quotas.invalidate()
        dsh_acp.retire_main_session()
        codex_resident.retire_main_session()
        claude_resident.retire_main_session()
        return key_status()


def key_status():
    key = config.DEEPSEEK_API_KEY
    return {
        "status": "ready" if key else "unconfigured",
        "masked_key": "sk-••••" + key[-4:] if len(key) > 8 else "••••" if key else "",
        "saved": bool(config.read_secrets().get(KEY)),
    }


def check_deepseek(*, timeout=None):
    with _credentials:
        status = key_status()
        key = config.DEEPSEEK_API_KEY
    if key:
        try:
            status["balance"] = quotas.deepseek(key) if timeout is None else quotas.deepseek(key, timeout=timeout)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                status.update(status="unconfigured", notice="密钥未通过验证，请更换")
            else:
                status["notice"] = "暂时无法验证余额，请稍后重试"
        except _PROBE_ERRORS:
            status["notice"] = "暂时无法验证余额，请稍后重试"
    return status


@api.post("/deepseek/key")
def bind(body: Credentials, response: Response):
    response.headers["Cache-Control"] = "no-store"
    key = checked(body.api_key)
    try:
        balance = quotas.deepseek(key)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise HTTPException(400, "DeepSeek 拒绝了该密钥，原配置未变") from None
        raise HTTPException(502, "暂时无法验证密钥，原配置未变") from None
    except _PROBE_ERRORS:
        raise HTTPException(502, "无法验证余额，请检查网络和服务地址") from None
    return {**persist(key), "balance": balance}


@api.delete("/deepseek/key")
def unbind(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return persist("")


def binary(provider):
    if provider == "agy":
        return config.AGY_BIN
    if provider == "copilot":
        return copilot_adapter.copilot_binary()
    return config.CODEX_BIN


def cli_env():
    env = runners._cli_env()
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY"):
        env.pop(key, None)
    return env


def _copilot_login_command(exe: str, home: Path) -> str:
    if process_control.IS_WINDOWS:
        def quote(value: str) -> str:
            return "'" + value.replace("'", "''") + "'"

        return f"$env:COPILOT_HOME={quote(str(home))}; & {quote(exe)} login"
    return f"COPILOT_HOME={shlex.quote(str(home))} {shlex.quote(exe)} login"


def _copilot_account_key(exe: str, home: Path) -> tuple:
    # Copilot also writes ordinary preferences during session startup. Track
    # account changes without invalidating an attestation on those writes.
    try:
        copilot_adapter.check_isolated_home_path(home)
        auth = _copilot_config_auth(home)
        auth_environment = [os.getenv(name) for name in copilot_adapter._AUTH_ENV_KEYS]
        fingerprint = hashlib.sha256(json.dumps((auth, auth_environment), sort_keys=True).encode()).digest()
    except (OSError, ValueError, RuntimeError):
        fingerprint = None
    return exe, home, fingerprint


def _copilot_config_auth(home: Path) -> dict:
    try:
        with fs_security.open_confined_regular(home, Path("config.json")) as handle:
            fd = handle.fileno()
            info = os.fstat(fd)
            if info.st_nlink != 1 or not fs_security.is_owned_by_current_user(info=info, fd=fd):
                raise ValueError("Untrusted Copilot config")
            config_bytes = handle.read(1024 * 1024 + 1)
        if len(config_bytes) > 1024 * 1024:
            raise ValueError("Copilot config too large")
        settings = json.loads(config_bytes)
        if not isinstance(settings, dict):
            raise ValueError("Invalid Copilot config")
    except FileNotFoundError:
        return {}
    return {
        key: value for key, value in settings.items()
        if key.lower().replace("_", "") in {
            "loggedinusers", "lastloggedinuser", "token", "oauthtoken", "githubtoken",
            # Changes that can make the isolated home unsafe also revoke readiness.
            "installedplugins", "enabledplugins", "plugins", "hooks", "permissions",
        }
    }


async def _invalidate_copilot_probe() -> None:
    global _copilot_probe_task, _copilot_probe_key, _copilot_last_check
    _copilot_last_check = None
    task, _copilot_probe_task = _copilot_probe_task, None
    _copilot_probe_key = None
    if task and not task.done() and task.get_loop() is asyncio.get_running_loop():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _probe_copilot(exe: str, home: Path, budget_sec: float = 25.0) -> dict:
    global _copilot_probe_until, _copilot_last_check
    status = {"command": _copilot_login_command(exe, home)}
    try:
        health = await copilot_adapter.probe_isolated_health(timeout=budget_sec)
        if health.available:
            status["status"] = "ready"
        elif health.status == "not_logged_in":
            status.update(status="logged_out", notice=health.detail)
        else:
            status.update(status="unavailable", notice=health.detail)
    except (OSError, ValueError, RuntimeError, TypeError):
        status.update(status="unavailable", notice="未能完成检测，请稍后重试")
    if _copilot_probe_task is asyncio.current_task():
        key = _copilot_account_key(exe, home)
        if _copilot_probe_key != key or (key[-1] is None and status["status"] == "ready"):
            # Never attest a changed account or one whose config could not be read.
            return {**status, "status": "unavailable"}
        _copilot_probe_until = time.monotonic() + _COPILOT_PROBE_TTL
        _copilot_last_check = (key, status["status"], _copilot_probe_until + _COPILOT_PROBE_TTL)
    return status


def _start_copilot_probe(exe, home, key) -> asyncio.Task[dict]:
    global _copilot_probe_task, _copilot_probe_key
    task = _copilot_probe_task
    loop = asyncio.get_running_loop()
    if (
        task is None or task.cancelled() or _copilot_probe_key != key
        or task.done() and time.monotonic() >= _copilot_probe_until
        or not task.done() and task.get_loop() is not loop
    ):
        if task is not None and not task.done() and task.get_loop() is loop:
            task.cancel()
        _copilot_probe_key = key
        task = _copilot_probe_task = loop.create_task(_probe_copilot(exe, home), context=Context())
    return task


def copilot_ready() -> bool:
    """Use account-scoped readiness without waiting for a subprocess on the hot path."""
    exe = binary("copilot")
    if not exe or "copilot" in _sessions:
        return False
    home = config.resolve_copilot_home()
    key = _copilot_account_key(exe, home)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass  # A synchronous worker can read readiness, not launch an async probe.
    else:
        _start_copilot_probe(exe, home, key)
    # Keep a fresh attestation for the same account during the bounded refresh.
    last = _copilot_last_check
    return bool(last and last[0] == key and last[1] == "ready" and time.monotonic() < last[2])


async def probe_copilot_async(*, budget_sec: float = 25.0) -> dict:
    """Share one probe; a short panel wait must not cancel it for other callers."""
    exe = binary("copilot")
    if not exe:
        return {"status": "not_installed"}
    home = config.resolve_copilot_home()
    if "copilot" in _sessions:
        return {"command": _copilot_login_command(exe, home), "status": "logged_out"}
    task = _start_copilot_probe(exe, home, _copilot_account_key(exe, home))
    if not task.done():
        await asyncio.wait((task,), timeout=budget_sec)
    if not task.done() or task.cancelled() or task is not _copilot_probe_task:
        return {"status": "unavailable", "probing": True}
    return dict(task.result())


def probe(provider, *, timeout=5, check_app_server=True):
    exe = binary(provider)
    status = {"command": f"{provider} login", "status": "not_installed"}
    if not exe:
        return status
    if provider == "copilot":
        try:
            return asyncio.run(_probe_copilot(exe, config.resolve_copilot_home(), min(float(timeout), 30.0)))
        except (OSError, ValueError, RuntimeError):
            status.update(status="unavailable", notice="未能完成检测，请稍后重试")
            return status
    if provider == "codex" and check_app_server:
        from backend.runtime.adapters import get_adapter

        adapter = get_adapter("codex")
        if adapter is not None:
            try:
                health = asyncio.run(adapter.probe_health())
                if health.available:
                    status["status"] = "ready"
                    return status
            except (OSError, ValueError, RuntimeError):
                pass
    try:
        env = cli_env()
        if provider == "codex":
            env["CODEX_HOME"] = str(config.resolve_codex_home())
        check = subprocess.run(
            [exe, "login", "--status" if provider == "agy" else "status"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
            check=False,
        )
        status["status"] = "ready" if check.returncode == 0 else "logged_out"
    except FileNotFoundError:
        pass
    except (OSError, subprocess.SubprocessError):
        status.update(status="logged_out" if check_app_server else "unavailable", notice="未能完成检测，请稍后重试")
    return status


@dataclass
class Session:
    proc: asyncio.subprocess.Process
    session_id: str
    waiter: asyncio.Task | None = None


_sessions: dict[str, Session] = {}
_locks = {name: asyncio.Lock() for name in ("agy", "codex", "copilot")}


async def stop(proc):
    if process_control.IS_WINDOWS:
        job = getattr(proc, "_neko_job", None)
        try:
            if job is not None or proc.returncode is None:
                process_control.terminate_process_tree(proc.pid, job=job, force=True)
        finally:
            if job is not None:
                job.close()
                proc._neko_job = None
            proc._transport.close()
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 1.5)
        return
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def watch(provider, session):
    try:
        async with asyncio.timeout(_LOGIN_TIMEOUT):
            # communicate() would close the stdin used by the code exchange.
            if session.proc.stdout:
                while await session.proc.stdout.read(4096):
                    pass
            await session.proc.wait()
    except (TimeoutError, OSError):
        pass
    finally:
        await stop(session.proc)
        if _sessions.get(provider) is session:
            del _sessions[provider]
            if provider == "copilot":
                await _invalidate_copilot_probe()
                copilot_adapter.retire_main_session()
        await asyncio.to_thread(quotas.invalidate)


async def shutdown():
    await _invalidate_copilot_probe()
    sessions = list(_sessions.values())
    for session in sessions:
        await stop(session.proc)
    await asyncio.gather(
        *(s.waiter for s in sessions if s.waiter), return_exceptions=True
    )
    _sessions.clear()


@api.get("/auth")
async def auth(response: Response):
    response.headers["Cache-Control"] = "no-store"
    agy, codex, copilot, deepseek, dsh = await asyncio.gather(
        asyncio.to_thread(probe, "agy"),
        asyncio.to_thread(probe, "codex"),
        probe_copilot_async(budget_sec=_COPILOT_PANEL_WAIT),
        asyncio.to_thread(check_deepseek),
        dsh_config.probe_health(refresh=True),
    )
    await asyncio.to_thread(quotas.invalidate)
    return {
        "agy": dict(agy, pending="agy" in _sessions),
        "codex": dict(codex, pending="codex" in _sessions),
        "copilot": dict(copilot, pending="copilot" in _sessions),
        "deepseek": deepseek,
        "dsh": {
            "status": dsh.status, "notice": dsh.detail, "command": dsh_config.INSTALL,
            "shares_key_with": "deepseek" if dsh_config.shared_balance() else None,
        },
    }


def codex_key(key):
    try:
        result = subprocess.run(
            [config.CODEX_BIN, "login", "--with-api-key"],
            input=key + "\n",
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=cli_env(),
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(502, "Codex 登录未完成，请检查 CLI") from None
    if result.returncode:
        raise HTTPException(400, "Codex 未接受此密钥，请检查后重试")


async def read_url(proc):
    # AGY writes a URL followed by a prompt that may have no trailing newline.
    async with asyncio.timeout(10):
        for _ in range(40):
            line = await proc.stdout.readline()
            if not line:
                break
            match = re.search(rb"https://[^\s\x00-\x1f<>\"]+", line)
            if match:
                return match[0].decode("ascii")
    raise ValueError("missing sign-in URL")


async def submit_code(session, body):
    if not session or not secrets.compare_digest(
        session.session_id.encode(), (body.session_id or "").encode()
    ):
        raise HTTPException(409, "授权会话已失效，请重新获取链接")
    code = body.code.get_secret_value().strip()
    if not re.fullmatch(r"[!-~]{1,2048}", code):
        raise HTTPException(422, "授权码格式无效")
    try:
        session.proc.stdin.write((code + "\n").encode())
        await session.proc.stdin.drain()
        session.proc.stdin.close()
        await asyncio.wait_for(asyncio.shield(session.waiter), timeout=15)
    except (OSError, TimeoutError):
        await stop(session.proc)
        raise HTTPException(502, "授权未完成，请重新登录") from None
    if session.proc.returncode:
        raise HTTPException(400, "授权码无效或已过期，请重新登录")


@api.post("/{provider}/login")
async def login(provider: Provider, body: Login, response: Response):
    response.headers["Cache-Control"] = "no-store"
    exe = binary(provider)
    if not exe:
        raise HTTPException(409, "请先安装对应 CLI")
    async with _locks[provider]:
        current = _sessions.get(provider)
        if (
            body.mode == "code"
            and provider != "agy"
            or body.mode == "api_key"
            and provider != "codex"
        ):
            raise HTTPException(422, "不支持此登录方式")
        if body.mode == "code" and body.code is not None:
            await submit_code(current, body)
        elif current:
            raise HTTPException(409, "已有登录正在进行，请完成登录或等待三分钟后再试")
        elif body.mode == "api_key":
            await asyncio.to_thread(codex_key, checked(body.api_key))
        else:
            manual = body.mode == "code"
            try:
                command = provider + " login"
                prefix = [exe]
                if provider == "copilot":
                    home = config.resolve_copilot_home()
                    env = await asyncio.to_thread(copilot_adapter.copilot_env, home=home)
                    command = _copilot_login_command(exe, home)
                    prefix = copilot_adapter._copilot_launch_prefix(exe)
                    await _invalidate_copilot_probe()
                else:
                    env = cli_env()
                proc = await asyncio.create_subprocess_exec(
                    *prefix,
                    "login",
                    *(["--no-browser"] if manual else []),
                    stdin=subprocess.PIPE if manual else subprocess.DEVNULL,
                    stdout=subprocess.PIPE if manual else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    env=env,
                    **process_control.subprocess_isolation_kwargs(suspended=process_control.IS_WINDOWS),
                )
                if process_control.IS_WINDOWS:
                    try:
                        proc._neko_job = process_control.ProcessJob()
                        proc._neko_job.start_suspended(proc.pid)
                    except OSError:
                        await stop(proc)
                        raise
            except (OSError, ValueError, copilot_adapter.RuntimeFailure) as exc:
                detail = (
                    exc.user_message()
                    if isinstance(exc, copilot_adapter.CopilotFailure)
                    else "无法启动登录，请检查 CLI"
                )
                raise HTTPException(502, detail) from None
            session = Session(proc, secrets.token_hex(16))
            result = {"pending": True, "command": command}
            if manual:
                try:
                    result.update(
                        auth_url=await read_url(proc), session_id=session.session_id
                    )
                except (
                    TimeoutError,
                    ValueError,
                    OSError,
                    asyncio.CancelledError,
                ) as exc:
                    await stop(proc)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    raise HTTPException(
                        502, "未获取到授权链接，请尝试终端登录"
                    ) from None
            _sessions[provider] = session
            session.waiter = asyncio.create_task(watch(provider, session))
            return result
        await asyncio.to_thread(quotas.invalidate)
        return await asyncio.to_thread(probe, provider)


@api.get('/custom')
def custom_providers():
    from backend.runtime.provider_registry import registry
    return registry.public_providers()


@api.post('/{provider_id}/refresh')
async def refresh_custom_provider(provider_id: str):
    from backend.runtime.provider_registry import registry
    try:
        return await registry.refresh_provider(provider_id, force=True)
    except KeyError as exc:
        raise HTTPException(404, '未知执行器') from exc
