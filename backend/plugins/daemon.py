"""Host-owned services with an EOF watchdog for abrupt host termination."""

import asyncio
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

from backend.core import auth_token, fs_security, process_control
from backend.plugins import secrets
from backend.runtime.adapters.process import cli_env, terminate_process_group
from backend.safety.secret_detector import redact_secrets

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
UNSAFE_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON")
HOST_TOKEN_NAMES = {"AGENT_TOKEN", "PERSONAL_AGENT_TOKEN"}
SERVICE_CLOSE_TIMEOUT = 5
WATCHDOG_REAP_TIMEOUT = 2
logger = logging.getLogger(__name__)


def resolve_binary_override(binary, binary_path):
    path = Path(binary_path)
    valid_names = {binary}
    if process_control.IS_WINDOWS and not binary.lower().endswith(".exe"):
        valid_names.add(f"{binary}.exe")
    matched = path.name.lower() in {n.lower() for n in valid_names} if process_control.IS_WINDOWS else path.name in valid_names
    if not path.is_absolute() or not matched:
        raise ValueError("服务程序路径必须为绝对路径，且文件名与声明一致")
    error = "服务程序路径必须指向存在的普通可执行文件"
    try:
        executable = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(error) from exc
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(error)
    return str(executable)


class ServiceProcess:
    def __init__(self, process):
        self._process = process

    @property
    def returncode(self):
        return self._process.returncode

    @property
    def stdout(self):
        return self._process.stdout

    @property
    def stderr(self):
        return self._process.stderr

    async def wait(self):
        return await self._process.wait()

    async def stop(self):
        if not process_control.IS_WINDOWS:
            self._process.stdin.close()
            await self.wait()
            return
        try:
            self._process.stdin.close()
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wait(), SERVICE_CLOSE_TIMEOUT)
        finally:
            # Captured pipes can stay paused after the watchdog exits.
            self._process._transport.close()


class ServiceSupervisor:
    def __init__(
        self, allowed, data_dir, get_secrets, changed, *, host_credentials=None
    ):
        self.allowed = frozenset(allowed)
        self.data_dir = data_dir
        self.get_secrets = get_secrets
        self.changed = changed
        self.host_credentials = host_credentials
        self.closed = False
        self.lock = asyncio.Lock()
        self.processes = {}
        self._probes = set()

    @staticmethod
    def _environment():
        # Proxy URLs may carry host credentials.
        return {
            key: value
            for key, value in cli_env().items()
            if not key.lower().endswith("_proxy")
        }

    def resolve_binary(self, binary, *, binary_path=None):
        if self.closed or binary not in self.allowed:
            raise ValueError("插件无权启动该程序")
        if binary_path is not None:
            return resolve_binary_override(binary, binary_path)
        executable = shutil.which(binary, path=self._environment().get("PATH"))
        if not executable:
            raise ValueError("找不到已声明的服务程序")
        return os.path.abspath(executable)

    def _credentials(self, values):
        extra = (
            tuple(self.host_credentials()) if callable(self.host_credentials) else ()
        )
        probe_token = auth_token.read_probe_token()
        return (
            tuple(values.values())
            + tuple(os.environ.get(key, "") for key in HOST_TOKEN_NAMES)
            + extra
            + ((probe_token,) if probe_token else ())
        )

    async def probe(
        self,
        binary,
        args=(),
        *,
        binary_path=None,
        timeout=5.0,  # noqa: ASYNC109 - deadline encompasses execution and output
        max_output_bytes=256 * 1024,
    ):
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or not 0 < timeout <= 30
            or type(max_output_bytes) is not int
            or not 0 <= max_output_bytes <= 256 * 1024
        ):
            raise ValueError("无效的服务探测上限")
        if self.closed or binary not in self.allowed:
            raise ValueError("插件无权启动该程序")
        if (
            isinstance(args, (bytes, str))
            or len(args) > 64
            or any(
                not isinstance(arg, str) or len(arg) > 4096 or "\0" in arg
                for arg in args
            )
        ):
            raise ValueError("无效的服务探测参数")
        args = tuple(args)
        credentials = tuple(
            value for value in self._credentials(self.get_secrets()) if value
        )
        if any(secrets.redact(redact_secrets(arg), credentials) != arg for arg in args):
            raise ValueError("进程参数禁止包含凭证")
        if len(self._probes) >= 4:
            raise ValueError("服务探测并发数超限")
        task = asyncio.current_task()
        self._probes.add(task)
        launch = process = None
        try:
            async with asyncio.timeout(timeout):
                executable = await asyncio.to_thread(
                    self.resolve_binary, binary, binary_path=binary_path
                )
                launch = asyncio.create_task(
                    asyncio.create_subprocess_exec(
                        executable,
                        *args,
                        env=self._environment(),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        **process_control.subprocess_isolation_kwargs(suspended=True),
                    )
                )
                process = await asyncio.shield(launch)
                if process_control.IS_WINDOWS:
                    process._neko_job = process_control.ProcessJob()
                    process._neko_job.start_suspended(process.pid)
                try:
                    await process.stdout.readexactly(max_output_bytes + 1)
                except asyncio.IncompleteReadError as exc:
                    if await process.wait() == 0:
                        return secrets.redact(
                            redact_secrets(exc.partial.decode(errors="replace")),
                            credentials,
                        )
                    raise ValueError("服务探测失败") from None
                raise ValueError("服务探测输出超限")
        except (TimeoutError, OSError):
            raise ValueError("服务探测超时或无法启动") from None
        finally:
            try:
                if process is None and launch is not None:
                    with suppress(OSError):
                        process = await launch
                if process is not None and process_control.IS_WINDOWS:
                    await terminate_process_group(process, grace=0)
                elif process is not None and process.returncode is None:
                    # Never signal a process group after its leader has been
                    # reaped: its PID may already refer to an unrelated group.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        # macOS can return EPERM while the child is exiting.
                        # Never ignore failure to stop a still-running probe.
                        try:
                            await asyncio.wait_for(process.wait(), 0.2)
                        except TimeoutError:
                            raise PermissionError("无法停止探测进程") from None
                    # Drain the pipe after kill to allow asyncio's transport to reap.
                    while await process.stdout.read(65536):
                        pass
                    await process.wait()
            finally:
                self._probes.discard(task)

    async def spawn(
        self,
        binary,
        args=(),
        *,
        secret_env=None,
        binary_path: str | None = None,
        capture_output: bool = False,
    ):
        async with self.lock:
            if self.closed or binary not in self.allowed:
                raise ValueError("插件无权启动该程序")
            env = self._environment()
            executable = await asyncio.to_thread(
                self.resolve_binary, binary, binary_path=binary_path
            )
            values = self.get_secrets()
            active_credentials = self._credentials(values)
            if any(
                value and any(value in arg for arg in args)
                for value in active_credentials
            ):
                raise ValueError("进程参数禁止包含凭证")
            for key, field in (secret_env or {}).items():
                if (
                    not ENV_NAME.fullmatch(key)
                    or key in env
                    or key in HOST_TOKEN_NAMES
                    or key.startswith(UNSAFE_ENV_PREFIXES)
                    or field not in values
                ):
                    raise ValueError("无效的进程凭证映射")
                env[key] = values[field]
            self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if fs_security.IS_WINDOWS:
                fs_security.protect_private_path(self.data_dir, is_dir=True)
            executable = os.path.abspath(executable)  # noqa: ASYNC240
            out_pipe = subprocess.PIPE if capture_output else subprocess.DEVNULL
            launch = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    sys.executable,
                    "-I",
                    str(Path(__file__).with_name("_service_watchdog.py")),
                    executable,
                    *args,
                    cwd=self.data_dir,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=out_pipe,
                    stderr=out_pipe,
                    **process_control.subprocess_isolation_kwargs(),
                )
            )
            try:
                process = ServiceProcess(await asyncio.shield(launch))
            except asyncio.CancelledError:
                process = ServiceProcess(await launch)
                await process.stop()
                raise
            self.processes[process] = asyncio.create_task(self.watch(process))
            self.changed()
            return process

    async def watch(self, process):
        await process.wait()
        self.processes.pop(process, None)
        self.changed()

    async def close(self):
        async with self.lock:
            self.closed = True
            probes = tuple(self._probes)
            for probe in probes:
                probe.cancel()
            await asyncio.gather(*probes, return_exceptions=True)
            processes = tuple(self.processes.items())
            try:
                for process, _ in processes:
                    try:
                        process._process.stdin.close()
                    except OSError:
                        logger.warning("关闭服务看门狗输入管道失败")
                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            *(watch for _, watch in processes), return_exceptions=True
                        ),
                        timeout=SERVICE_CLOSE_TIMEOUT,
                    )
                except TimeoutError:
                    logger.warning("等待服务看门狗退出超时")

                remaining = [
                    process for process, _ in processes if process.returncode is None
                ]
                for process in remaining:
                    try:
                        process._process.kill()
                    except ProcessLookupError:
                        pass
                    except OSError:
                        logger.warning("强制终止服务看门狗失败")
                if remaining:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(
                                *(process.wait() for process in remaining),
                                return_exceptions=True,
                            ),
                            timeout=WATCHDOG_REAP_TIMEOUT,
                        )
                    except TimeoutError:
                        logger.warning("等待强制终止的服务看门狗超时")
            finally:
                if process_control.IS_WINDOWS:
                    for process, _ in processes:
                        process._process._transport.close()
                self.processes.clear()
