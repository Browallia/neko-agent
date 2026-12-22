"""Host-owned services with an EOF watchdog for abrupt host termination."""

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from backend.core import auth_token
from backend.runtime.adapters.process import cli_env

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
UNSAFE_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON")
HOST_TOKEN_NAMES = {"AGENT_TOKEN", "PERSONAL_AGENT_TOKEN"}
SERVICE_CLOSE_TIMEOUT = 5
WATCHDOG_REAP_TIMEOUT = 2
logger = logging.getLogger(__name__)


def resolve_binary_override(binary, binary_path):
    path = Path(binary_path)
    if not path.is_absolute() or path.name != binary:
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

    async def wait(self):
        return await self._process.wait()

    async def stop(self):
        self._process.stdin.close()
        await self.wait()


class ServiceSupervisor:
    def __init__(self, allowed, data_dir, get_secrets, changed, *, host_credentials=None):
        self.allowed = frozenset(allowed)
        self.data_dir = data_dir
        self.get_secrets = get_secrets
        self.changed = changed
        self.host_credentials = host_credentials
        self.closed = False
        self.lock = asyncio.Lock()
        self.processes = {}

    async def spawn(
        self, binary, args=(), *, secret_env=None, binary_path: str | None = None
    ):
        async with self.lock:
            if self.closed or binary not in self.allowed:
                raise ValueError("插件无权启动该程序")
            env = cli_env()
            # Proxy URLs may carry host credentials.
            env = {
                key: value
                for key, value in env.items()
                if not key.lower().endswith("_proxy")
            }
            if binary_path is None:
                executable = shutil.which(binary, path=env.get("PATH"))
                if not executable:
                    raise ValueError("找不到已声明的服务程序")
            else:
                executable = await asyncio.to_thread(
                    resolve_binary_override, binary, binary_path
                )
            values = self.get_secrets()
            extra_credentials = (
                tuple(self.host_credentials())
                if callable(self.host_credentials)
                else ()
            )
            probe_token = auth_token.read_probe_token()
            active_credentials = (
                tuple(values.values())
                + tuple(os.environ.get(key, "") for key in HOST_TOKEN_NAMES)
                + extra_credentials
                + ((probe_token,) if probe_token else ())
            )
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
            executable = os.path.abspath(executable)  # noqa: ASYNC240
            launch = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    sys.executable,
                    "-I",
                    str(Path(__file__).with_name("_service_watchdog.py")),
                    executable,
                    *args,
                    cwd=self.data_dir,
                    env=env,
                    start_new_session=True,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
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
            processes = tuple(self.processes.items())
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
            self.processes.clear()
