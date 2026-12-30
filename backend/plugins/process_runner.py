"""Version 1: one serialized JSON-RPC stream per isolated plugin generation."""

import ast
import asyncio
import base64
import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile
import uuid
from contextlib import aclosing, suppress
from pathlib import Path

from backend.core import fs_security, process_control
from backend.plugins import sdk
from backend.plugins.models import PluginError
from backend.plugins.quotas import MAX_FRAME


def _has_reparse(path):
    return any(fs_security.is_symlink_or_reparse(part) for part in (*reversed(path.parents), path))


def _stage(root, files):
    here = Path(__file__).resolve().parent
    shutil.copyfile(here / "_process_worker.py", root / "worker.py")
    shutil.copyfile(here.parent / "runtime/adapters/base.py", root / "_contracts.py")
    # Package only the public SDK and transport-neutral types, not host modules.
    source = ast.parse((here / "sdk.py").read_text(encoding="utf8"))
    for node in ast.walk(source):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "backend.runtime.adapters.base"
        ):
            node.module = "_contracts"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If)) and any(
            isinstance(stmt, ast.ImportFrom)
            and (stmt.module or "").startswith("backend.")
            for stmt in node.body
        ):
            node.body = ast.parse(
                'raise NotImplementedError("Not available in isolated SDK")'
            ).body
    (root / "neko_plugin_sdk.py").write_text(ast.unparse(source), encoding="utf8")
    package = root / "extension"
    package.mkdir()
    for name, content in files.items():
        path = package / name
        if not path.is_relative_to(package) or ".." in path.parts:
            raise ValueError("Invalid plugin snapshot")
        if sys.platform == "win32" and _has_reparse(path):
            raise ValueError("Invalid plugin snapshot")
        path = path.resolve()
        if not path.is_relative_to(package):
            raise ValueError("Invalid plugin snapshot")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _windows_native_allowed(package):
    return (
        (getattr(package, "official", False) or getattr(package, "approved", False))
        and not getattr(package, "escalation", False)
        and os.environ.get("NEKO_PLUGIN_SANDBOX_REQUIRED") != "1"
    )


def _require_windows_trust(package):
    if not _windows_native_allowed(package):
        raise PermissionError("Windows native process plugins require approval without escalation "
                              "and must not require a filesystem sandbox")


def _windows_plugin_env(scratch):
    return {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"}} | {
        "TEMP": str(scratch), "TMP": str(scratch), "PATH": "", "NO_COLOR": "1",
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
    }


def _command(root, name, package=None):
    # A configured sandbox must work; native mode is not a filesystem sandbox.
    image = os.environ.get("NEKO_PLUGIN_SANDBOX_IMAGE")
    if image is not None:
        engine = shutil.which("podman") or shutil.which("docker")
        reference = (r"(?:(?:[a-zA-Z0-9][\w.-]*|\[[a-fA-F0-9:]+\])(?::[0-9]+)?/)*"
                     r"[a-zA-Z0-9][\w.-]*(?::[\w.-]+)?(?:@[\w.-]+:[0-9a-fA-F]+)?")
        if not re.fullmatch(reference, image, flags=re.ASCII):
            raise RuntimeError("Invalid plugin sandbox image reference")
        if not engine:
            raise RuntimeError("No configured sandbox engine")
        root.chmod(
            0o755
        )  # Staging contains code only; container users may have a different UID.
        return [
            engine,
            "run",
            "--pull=never",
            "--name",
            name,
            "--rm",
            "-i",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=8",
            "--memory=384m",
            "-v",
            f"{root}:/app:ro",
            "--entrypoint",
            "python",
            image,
            "-ISB",
            "/app/worker.py",
        ], [engine, "rm", "-f", name]
    if sys.platform == "win32":
        _require_windows_trust(package)
        python = Path(getattr(sys, "_base_executable", None) or sys.executable)
        if not python.is_absolute() or _has_reparse(python) or not python.is_file():
            raise PermissionError("Windows base Python executable is unavailable")
        return [str(python.resolve(strict=True)), "-ISB", str(root / "worker.py")], None
    sandbox = shutil.which("bwrap") if sys.platform == "linux" else None
    if not sandbox:
        raise RuntimeError("Process plugins require a filesystem sandbox")
    python = Path(sys.executable).resolve()
    cmd = [
        sandbox,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--dev",
        "/dev",
    ]
    # Only runtime libraries, never the interpreter's project/venv or user data.
    for directory in dict.fromkeys(
        (
            "/lib",
            "/lib64",
            "/usr/lib",
            "/usr/lib64",
            sysconfig.get_path("stdlib"),
            sysconfig.get_path("platstdlib"),
        )
    ):
        if Path(directory).is_dir():
            cmd.extend(["--ro-bind", directory, directory])
    lib = sysconfig.get_config_var("LDLIBRARY")
    if lib and (libdir := sysconfig.get_config_var("LIBDIR")):
        library = Path(libdir) / lib
        if library.is_file():
            path = str(library.resolve())
            cmd.extend(["--ro-bind", path, path])
    cmd.extend(
        [
            "--ro-bind",
            str(python),
            str(python),
            "--ro-bind",
            str(root),
            "/app",
            "--chdir",
            "/app",
            "--clearenv",
            "--setenv",
            "LC_ALL",
            "C.UTF-8",
            "--",
            str(python),
            "-ISB",
            "/app/worker.py",
        ]
    )
    return cmd, None


class ProcessPlugin(sdk.PluginBase):
    def __init__(self, ctx, package, on_crash):
        super().__init__(ctx)
        self.package = package
        self.on_crash = on_crash
        self.lock = asyncio.Lock()
        self.proc = self.monitor = self.cleanup = None
        self.staging = tempfile.TemporaryDirectory(prefix="neko-proc-plugin-")
        self.closed = False
        self.shutdown = None
        self.handlers = {h["handler"] for h in package.manifest.get("hooks", [])} | set(
            package.actions()
        )

        if any(
            name.startswith("_") or name in vars(self) or hasattr(type(self), name)
            for name in self.handlers
        ):
            raise ValueError("Reserved RPC handler")

    def __getattr__(self, name):
        if name not in self.handlers:
            raise AttributeError(name)

        async def route(*args):
            return await self.rpc(name, *args)

        return route

    async def on_load(self):
        try:
            await self._start()
        except BaseException:
            await self.stop()
            raise

    async def _start(self):
        native = sys.platform == "win32" and "NEKO_PLUGIN_SANDBOX_IMAGE" not in os.environ
        root = Path(self.staging.name)
        launch = {}
        if native:
            _require_windows_trust(self.package)
            if _has_reparse(root):
                raise PermissionError("Windows plugin staging must not be a reparse point")
        root = await asyncio.to_thread(root.resolve, strict=True)
        if native:
            fs_security.protect_private_path(root, is_dir=True)
            fs_security.verify_private_path(root, secret=True, is_dir=True)
            scratch = root / "_tmp"
            scratch.mkdir()
            launch = {"cwd": str(root), "env": _windows_plugin_env(scratch),
                      **process_control.subprocess_isolation_kwargs(suspended=True)}
        await asyncio.to_thread(_stage, root, self.package.files)
        launch_args = (root, "neko-" + uuid.uuid4().hex)
        if native:
            launch_args += (self.package,)
        command, self.cleanup = await asyncio.to_thread(_command, *launch_args)
        self.proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=MAX_FRAME,
            **launch,
        )
        if native:
            self.proc._neko_job = process_control.ProcessJob(
                memory_limit_bytes=384 << 20, active_process_limit=1, ui_restricted=True,
            )
            self.proc._neko_job.start_suspended(self.proc.pid)
        self.monitor = asyncio.create_task(self._watch())
        if (
            await self.rpc(
                "initialize",
                1,
                self.package.id,
                self.package.manifest["runtime"]["entry"],
                dict(self.ctx.config),
                self.ctx.http is not None,
            )
            != 1
        ):
            raise RuntimeError("Unsupported SDK RPC version")

    async def _watch(self):
        await self.proc.wait()
        # The active exchange owns stdout until it finishes or sees EOF.
        async with self.lock:
            if not self.closed:
                await self.stop(crash=True)

    async def stop(self, *, crash=False):
        if not self.shutdown:
            self.closed = True
            if crash:
                self.on_crash(self)
            self.shutdown = asyncio.create_task(self._cleanup())
        await asyncio.shield(self.shutdown)

    async def _cleanup(self):
        try:
            if self.proc and sys.platform == "win32":
                from backend.runtime.adapters.process import terminate_process_group

                await terminate_process_group(self.proc, grace=0.2)
            elif self.proc:
                with suppress(ProcessLookupError):
                    self.proc.kill()
                # A paused reader after an oversized frame must be drained before wait().
                await self.proc.communicate()
            if self.cleanup:
                remove = await asyncio.create_subprocess_exec(
                    *self.cleanup,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(remove.wait(), 5)
                except TimeoutError:
                    remove.kill()
                    await remove.wait()
        finally:
            for delay in (0.05, 0.1, 0.2, None):
                try:
                    await asyncio.to_thread(self.staging.cleanup)
                    break
                except PermissionError:
                    if sys.platform != "win32" or delay is None:
                        raise
                    await asyncio.sleep(delay)

    async def on_unload(self):
        try:
            if self.proc and not self.closed:
                await self.rpc("on_unload")
        finally:
            await self.stop()

    async def _wait(self, operation, cancel):
        if cancel is None:
            return await operation
        work = asyncio.create_task(operation)
        interrupted = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait((work, interrupted), return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                raise asyncio.CancelledError
            return work.result()
        finally:
            work.cancel()
            interrupted.cancel()
            await asyncio.gather(work, interrupted, return_exceptions=True)

    def _http_cancelled(self, rid):
        error = dict(code=-32800, message="Cancelled")
        self.proc.stdin.write(
            json.dumps(dict(jsonrpc="2.0", id=rid, error=error)).encode() + b"\n"
        )

    async def _http(self, rid, params):
        # Never proxy arbitrary host methods or inherit host credentials. DNS and
        # permission checks stay in the same PluginHttpClient used by the SDK.
        reply = dict(jsonrpc="2.0", id=rid)
        try:
            method, url, options = params
            if not self.ctx.http or not options.keys() <= {
                "params",
                "headers",
                "content",
                "json",
                "timeout",
            }:
                raise ValueError
            response = await self.ctx.http.request(
                method, url, max_response_bytes=MAX_FRAME // 2, **options
            )
            reply["result"] = dict(
                status_code=response.status_code,
                headers=dict(response.headers),
                content=base64.b64encode(response.content).decode(),
                url=str(response.url),
            )
        except asyncio.CancelledError:
            self._http_cancelled(rid)
            raise
        except Exception:
            reply["error"] = {"code": -32001, "message": "HTTP request failed"}
        self.proc.stdin.write(json.dumps(reply).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _cancel_inference(self, rid):
        # Drain the old request before another request can acquire the stream.
        try:
            async with asyncio.timeout(1):
                self.proc.stdin.write(
                    json.dumps(dict(id=rid, method="cancel", jsonrpc="2.0")).encode()
                    + b"\n"
                )
                await self.proc.stdin.drain()
                while True:
                    packet = json.loads(await self.proc.stdout.readline())
                    if packet["id"] != rid:
                        raise ValueError("Invalid reply")
                    if packet.get("method") == "http.request":
                        self._http_cancelled(rid)
                        await self.proc.stdin.drain()
                    elif "method" not in packet:
                        break
        except BaseException:
            # Never reuse a desynchronized stream. Only a real child exit is a crash.
            await self.stop(crash=self.proc.returncode is not None)

    async def _exchange(self, method, *args, cancel=None):
        rid = uuid.uuid4().hex
        packet = (
            await asyncio.to_thread(
                json.dumps,
                dict(jsonrpc="2.0", id=rid, method=method, params=args),
                allow_nan=False,
            )
        ).encode()
        if len(packet) + 1 > MAX_FRAME:
            raise ValueError("Plugin request too large")
        async with self.lock:
            if self.closed:
                raise RuntimeError("Plugin offline")
            if cancel and cancel.is_set():
                return
            try:
                infer = method == "infer"
                idle = self.package.timeout if infer else None
                # Inference is bounded by idle time, not total generation or consumer time.
                async with asyncio.timeout(None if infer else self.package.timeout):
                    self.proc.stdin.write(packet + b"\n")
                    async with asyncio.timeout(idle):
                        await self.proc.stdin.drain()
                    while True:
                        async with asyncio.timeout(idle):
                            line = await self._wait(self.proc.stdout.readline(), cancel)
                        reply = await asyncio.to_thread(json.loads, line)
                        if reply["jsonrpc"] != "2.0" or reply["id"] != rid:
                            raise ValueError("Invalid plugin response")
                        if reply.get("method") == "http.request":
                            async with asyncio.timeout(idle):
                                await self._wait(
                                    self._http(rid, reply["params"]), cancel
                                )
                            continue
                        if infer and reply.get("method") == "event":
                            yield sdk.RuntimeEvent(**reply["params"])
                            continue
                        if "method" in reply or ("result" in reply) == (
                            "error" in reply
                        ):
                            raise ValueError("Invalid plugin response")
                        break
            except (GeneratorExit, asyncio.CancelledError, TimeoutError):
                if method == "infer":
                    await self._cancel_inference(rid)
                else:
                    await self.stop(crash=True)
                raise
            except BaseException:
                await self.stop(crash=True)
                raise
            if "error" in reply:
                if method == "validate_config":
                    raise PluginError("插件配置无效", 400)
                raise RuntimeError("Plugin call failed")
            yield reply["result"]

    async def rpc(self, method, *args):
        async with aclosing(self._exchange(method, *args)) as stream:
            return await anext(stream)

    async def on_config_changed(self, old, new):
        await self.rpc("on_config_changed", dict(old), dict(new))

    async def invoke_tool(self, name, args):
        return await self.rpc("invoke_tool", name, args)

    async def get_runtime_providers(self):
        return [RemoteProvider(self, desc) for desc in await self.rpc("providers")]


class RemoteProvider:
    def __init__(self, plugin, descriptor):
        self.plugin = plugin
        caps = sdk.ProviderCapabilities(**descriptor.pop("capabilities"))
        if caps.execution_kind != "api":
            raise ValueError("Process provider cannot construct native profiles")
        self.desc = sdk.ProviderDescriptor(**descriptor, capabilities=caps)
        self.name = self.desc.provider_id

    def descriptor(self):
        return self.desc

    async def health_check(self):
        return sdk.ProviderHealth(
            **await self.plugin.rpc("provider", self.name, "health_check")
        )

    async def list_models(self):
        return [
            sdk.ModelDescriptor(**m)
            for m in await self.plugin.rpc("provider", self.name, "list_models")
        ]

    def create_runner(self):
        return sdk.FunctionRuntimeAdapter(self.name, self.stream, self.health_check)

    async def stream(self, turn, cancel):
        # Do not serialize the entire turn: it contains host paths, hooks and credentials.
        fields = (
            "messages",
            "model",
            "system_static",
            "system_dynamic",
            "tools",
            "effort",
            "auxiliary",
            "json_mode",
            "stream_response",
            "max_output_tokens",
        )
        payload = {key: getattr(turn, key) for key in fields}
        async with aclosing(
            self.plugin._exchange("infer", self.name, payload, cancel=cancel)
        ) as replies:
            async for event in replies:
                if event is not None:
                    yield event

    async def aclose(self):
        if not self.plugin.closed:
            await self.plugin.rpc("provider", self.name, "aclose")
