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
from concurrent.futures import Future
from contextlib import AsyncExitStack, suppress
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, Thread
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, SecretStr

from backend.core import config, events, fs_security, process_control
from backend.runtime import copilot_catalog, quotas, runners
from backend.runtime.adapters import (
    claude_resident,
    codex_resident,
    dsh_acp,
    dsh_config,
)
from backend.runtime.adapters import copilot as copilot_adapter
from backend.runtime.adapters.process import managed_process

api = APIRouter(prefix="/api/providers")

Provider = Literal["agy", "codex", "copilot"]
KEY = "DEEPSEEK_API_KEY"
_credentials = Lock()
_LOGIN_TIMEOUT = 180
_COPILOT_PANEL_WAIT = 1.5
_COPILOT_PROBE_TTL = 30.0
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


def binary(provider, *, refresh=False):
    if provider == "agy":
        return config.AGY_BIN
    if provider == "copilot":
        if refresh:
            copilot_adapter.invalidate_copilot_binary_cache()
        return copilot_adapter.copilot_binary()
    return config.CODEX_BIN


def cli_env():
    env = runners._cli_env()
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY"):
        env.pop(key, None)
    return env


def _copilot_login_command(prefix: list[str], home: Path) -> str:
    if process_control.IS_WINDOWS:
        def quote(value: str) -> str:
            return "'" + value.replace("'", "''") + "'"

        return f"$env:COPILOT_HOME={quote(str(home))}; & {' '.join(map(quote, prefix))} login"
    return f"COPILOT_HOME={shlex.quote(str(home))} {shlex.join(prefix)} login"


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


@dataclass
class _CopilotProbe:
    key: tuple
    loop: asyncio.AbstractEventLoop | None
    forced: bool = False
    notify_ready: bool = False
    future: Future[dict] = field(default_factory=Future)
    task: asyncio.Task | None = None

    def reusable(self, key: tuple) -> bool:
        if key != self.key:
            return False
        if self.future.done():
            return not self.future.cancelled() and time.monotonic() < _copilot_probe_until
        # A temporary CLI loop may have closed before its callback ran.
        return self.loop is None or self.loop.is_running()

    def cancel(self) -> None:
        self.future.cancel()
        task = self.task
        if task and not task.done():
            with suppress(RuntimeError):
                task.get_loop().call_soon_threadsafe(task.cancel)


_copilot_probe_lock = Lock()
_copilot_probe: _CopilotProbe | None = None
_copilot_probe_until = 0.0
_copilot_last_check: tuple[tuple, str, float] | None = None


def _current_copilot_key(*, refresh=False) -> tuple | None:
    exe = binary("copilot", refresh=refresh)
    return _copilot_account_key(exe, config.resolve_copilot_home()) if exe else None


def _attested_copilot_key(now: float) -> tuple | None:
    last = _copilot_last_check
    return last[0] if last and last[1] == "ready" and last[2] > now else None


async def _invalidate_copilot_probe(*, refresh: bool = False) -> None:
    global _copilot_probe, _copilot_last_check, _copilot_probe_until
    with _copilot_probe_lock:
        # Refresh bypasses the cache but keeps the last status, even after attestation expires.
        if not refresh:
            _copilot_last_check = None
        _copilot_probe_until = 0.0
        probe = _copilot_probe
        if refresh and probe and not probe.future.done():
            # Keep the shared future. An older automatic probe gets one fresh pass.
            probe.forced = True
            return
        _copilot_probe = None
    if probe:
        probe.cancel()
        if probe.task and probe.task.get_loop() is asyncio.get_running_loop():
            await asyncio.gather(probe.task, return_exceptions=True)


async def _copilot_status(exe: str, home: Path, *, dedicated_thread: bool) -> dict:
    status = {}
    try:
        async with asyncio.timeout(30):
            resolve = copilot_adapter._copilot_launch_prefix
            prefix = resolve(exe) if dedicated_thread else await asyncio.to_thread(resolve, exe)
            status["command"] = _copilot_login_command(prefix, home)
            health = await copilot_adapter.probe_isolated_health(
                timeout=25, dedicated_thread=dedicated_thread, publish_catalog=False,
            )
        if health.available:
            status["status"] = "ready"
        elif health.status == "not_logged_in":
            status.update(status="logged_out", notice=health.detail)
        else:
            status.update(status="unavailable", notice=health.detail)
    except copilot_adapter.CopilotFailure as exc:
        status.update(status="unavailable", notice=exc.user_message())
        if exc.message_key == "copilot.wrapper":
            status["requires_native_cli"] = True
    except (*_PROBE_ERRORS, RuntimeError):
        status.update(status="unavailable", notice="未能完成检测，请稍后重试")
    return status


async def _probe_copilot(probe: _CopilotProbe, *, dedicated_thread: bool = False) -> None:
    global _copilot_probe_until, _copilot_last_check
    exe, home, _ = probe.key
    probe.task = asyncio.current_task()
    # A forced second pass must also publish any catalog changes deferred by the first.
    revision = copilot_catalog.revision()
    while not probe.future.cancelled() and not events.is_shutting_down() and "copilot" not in _sessions:
        forced = probe.forced
        status = await _copilot_status(exe, home, dedicated_thread=dedicated_thread)
        key = _current_copilot_key() if dedicated_thread else await asyncio.to_thread(_current_copilot_key)
        with _copilot_probe_lock:
            if _copilot_probe is not probe:
                return
            now = time.monotonic()
            # Logout can change the account key before the probe observes it.
            prev_ready = bool(_copilot_last_check and _copilot_last_check[1] == "ready")
            still_ready = key is not None and key == _attested_copilot_key(now)
            if key is None or probe.key != key or (key[-1] is None and status["status"] == "ready"):
                # Never attest a changed account or one whose config could not be read.
                status["status"] = "unavailable"
                _copilot_probe_until = 0
                _copilot_last_check = None
            elif probe.forced and not forced:
                # The old CLI is closed. Only this transition can schedule a second pass.
                continue
            else:
                _copilot_probe_until = now + _COPILOT_PROBE_TTL
                _copilot_last_check = (key, status["status"], _copilot_probe_until + _COPILOT_PROBE_TTL)
            ready = status["status"] == "ready"
            catalog_changed = copilot_catalog.revision() != revision
            readiness_changed = (probe.notify_ready or not still_ready) if ready else prev_ready
            should_publish = catalog_changed or readiness_changed
            probe.future.set_result(status)
        if should_publish:
            events.publish("providers")
        return


def _start_copilot_probe(key: tuple, *, force: bool = False) -> _CopilotProbe:
    global _copilot_probe
    loop = copilot_adapter.main_loop()
    if loop is None or not loop.is_running():
        loop = None
        with suppress(RuntimeError):
            loop = asyncio.get_running_loop()
    # Reserve before posting to the server loop so a burst of worker calls
    # shares one refresh, even before the first callback starts.
    with _copilot_probe_lock:
        previous = _copilot_probe
        if previous and previous.reusable(key):
            return previous
        _copilot_probe = probe = _CopilotProbe(key, loop, forced=force)
    if previous:
        previous.cancel()

    def start():
        if not probe.future.cancelled():
            probe.task = asyncio.create_task(_probe_copilot(probe), context=Context())
            probe.task.add_done_callback(lambda _: probe.future.cancel())

    def worker():
        try:
            with suppress(asyncio.CancelledError):
                asyncio.run(_probe_copilot(probe, dedicated_thread=True))
        finally:
            probe.future.cancel()

    try:
        if loop is not None:
            loop.call_soon_threadsafe(start, context=Context())
        else:
            Thread(target=worker, name="copilot-probe", daemon=True).start()
    except RuntimeError:
        probe.future.cancel()
    return probe


def _mark_copilot_uninstalled() -> None:
    global _copilot_probe, _copilot_last_check, _copilot_probe_until
    with _copilot_probe_lock:
        last = _copilot_last_check
        _copilot_last_check = None
        _copilot_probe_until = 0.0
        probe, _copilot_probe = _copilot_probe, None
    if probe is not None:
        probe.cancel()
    if last and last[1] == "ready":
        events.publish("providers")


def copilot_ready() -> bool:
    """Use account-scoped readiness without waiting for a subprocess on the hot path."""
    if "copilot" in _sessions or events.is_shutting_down():
        return False
    key = _current_copilot_key()
    if not key:
        _mark_copilot_uninstalled()
        return False
    _start_copilot_probe(key)
    # Keep a fresh attestation for the same account during the bounded refresh.
    return key == _attested_copilot_key(time.monotonic())


def refresh_copilot_catalog_if_due() -> None:
    # Explicitly selected models bypass automatic routing, but the server still lists them.
    if copilot_adapter.main_loop() is not None and time.monotonic() >= _copilot_probe_until:
        copilot_ready()


async def probe_copilot_async(*, budget_sec: float = 25.0, force: bool = False) -> dict:
    """Bypass completed checks on demand, without cancelling shared work or its waiters."""
    if login := _sessions.get("copilot"):
        return {"command": login.command, "status": "logged_out"}
    if force:
        await _invalidate_copilot_probe(refresh=True)
    key = await asyncio.to_thread(_current_copilot_key, refresh=force)
    if not key:
        _mark_copilot_uninstalled()
        return {"status": "not_installed"}
    probe = _start_copilot_probe(key, force=force)
    if not probe.future.done():
        await asyncio.wait((asyncio.wrap_future(probe.future),), timeout=budget_sec)
    with _copilot_probe_lock:
        if not probe.future.done() or probe.future.cancelled() or probe is not _copilot_probe:
            # A late sign-in can change auto-routing even when the catalog is identical.
            if key != _attested_copilot_key(time.monotonic()):
                probe.notify_ready = True
            return {"status": "unavailable", "probing": True}
        return dict(probe.future.result())


def probe(provider, *, timeout=5, check_app_server=True):
    exe = binary(provider)
    status = {"command": f"{provider} login", "status": "not_installed"}
    if not exe:
        return status
    if provider == "copilot":
        try:
            return asyncio.run(probe_copilot_async(budget_sec=min(float(timeout), 30.0)))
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
    command: str
    stack: AsyncExitStack
    waiter: asyncio.Task | None = None


_sessions: dict[str, Session] = {}
_locks = {name: asyncio.Lock() for name in ("agy", "codex", "copilot")}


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
        await session.stack.aclose()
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
        if session.waiter:
            session.waiter.cancel()
    await asyncio.gather(
        *(s.waiter for s in sessions if s.waiter), return_exceptions=True
    )
    # A watcher cancelled before its first instruction never enters finally.
    for session in sessions:
        await session.stack.aclose()
    _sessions.clear()


@api.get("/auth")
async def auth(response: Response, refresh: bool = False):
    response.headers["Cache-Control"] = "no-store"
    agy, codex, copilot, deepseek, dsh = await asyncio.gather(
        asyncio.to_thread(probe, "agy"),
        asyncio.to_thread(probe, "codex"),
        probe_copilot_async(budget_sec=_COPILOT_PANEL_WAIT, force=refresh),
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
        await session.stack.aclose()
        raise HTTPException(502, "授权未完成，请重新登录") from None
    if session.proc.returncode:
        raise HTTPException(400, "授权码无效或已过期，请重新登录")


async def _launch_login(provider: Provider, exe: str, *, manual: bool) -> dict:
    async with AsyncExitStack() as stack:
        command = provider + " login"
        prefix = [exe]
        try:
            if provider == "copilot":
                home = await asyncio.to_thread(config.resolve_copilot_home)
                prefix = await asyncio.to_thread(copilot_adapter._copilot_launch_prefix, exe)
                env = await asyncio.to_thread(copilot_adapter.copilot_env, home=home, interactive_auth=True)
                command = _copilot_login_command(prefix, home)
                await _invalidate_copilot_probe()
            else:
                env = cli_env()
            proc = await stack.enter_async_context(managed_process(
                [*prefix, "login", *(["--no-browser"] if manual else [])],
                os.getcwd(), env,
                stdin=subprocess.PIPE if manual else subprocess.DEVNULL,
                stdout=subprocess.PIPE if manual else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            ))
        except (OSError, ValueError) as exc:
            detail = exc.user_message() if isinstance(exc, copilot_adapter.CopilotFailure) else "无法启动登录，请检查 CLI"
            raise HTTPException(502, detail) from None
        session_id = secrets.token_hex(16)
        result = {"pending": True, "command": command}
        if manual:
            try:
                result.update(auth_url=await read_url(proc), session_id=session_id)
            except (TimeoutError, ValueError, OSError):
                raise HTTPException(502, "未获取到授权链接，请尝试终端登录") from None
        session = _sessions[provider] = Session(proc, session_id, command, stack.pop_all())
        session.waiter = asyncio.create_task(watch(provider, session))
        return result


@api.post("/{provider}/login")
async def login(provider: Provider, body: Login, response: Response):
    response.headers["Cache-Control"] = "no-store"
    exe = await asyncio.to_thread(binary, provider, refresh=True)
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
            return await _launch_login(provider, exe, manual=body.mode == "code")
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
