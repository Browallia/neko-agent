"""Start the single-process backend and notify SSE before Uvicorn drains HTTP."""

import argparse
import asyncio
import os
import signal
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

import uvicorn

from backend.core import events
from backend.ops import server_ctl, update_gate
from backend.ops import server_runtime as runtime


class Server(uvicorn.Server):
    def __init__(self, config, control_path, runtime_path, policy):
        super().__init__(config)
        self.control_path = control_path
        self.runtime_path = runtime_path
        self.policy = policy
        self.loop: asyncio.AbstractEventLoop | None = None

    async def serve(self, sockets=None):
        self.loop = asyncio.get_running_loop()
        await super().serve(sockets)

    @contextmanager
    def capture_signals(self):
        # Let the launcher finish cleaning up its Unix socket before process exit.
        handlers = {
            sig: signal.signal(sig, self.handle_exit) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            yield
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)

    def handle_exit(self, sig, frame):
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(events.begin_shutdown)
            except RuntimeError:
                events.begin_shutdown()
        else:
            events.begin_shutdown()
        super().handle_exit(sig, frame)

    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            self.control = await asyncio.start_unix_server(
                self.handle_control, path=self.control_path, limit=4096,
            )
            await server_ctl.resume_external(self.runtime_path)

    async def shutdown(self, sockets=None):
        events.begin_shutdown()
        control = getattr(self, "control", None)
        if control is not None:
            control.close()
            await control.wait_closed()
        await super().shutdown(sockets)

    async def handle_control(self, reader, writer):
        await server_ctl.handle_control(self.runtime_path, self.policy, reader, writer)


def main():
    root = runtime.load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=os.getenv("PORT") or "8000")
    parser.add_argument("--timeout-graceful-shutdown", type=int,
                        default=os.getenv("GRACEFUL_SHUTDOWN_TIMEOUT") or "15")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.timeout_graceful_shutdown < 0:
        parser.error("port must be 1–65535 and the shutdown timeout must be nonnegative")
    path = runtime.runtime_dir(root)
    with ExitStack() as stack:
        while True:
            update_gate.wait_to_boot(path, runtime.PROJECT_ROOT)
            try:
                fd = runtime.lock_file(path / "server.lock")
            except BlockingIOError:
                if not update_gate.transaction(path).get("boot_blocked"):
                    raise
                continue
            if not update_gate.transaction(path).get("boot_blocked"):
                break
            os.close(fd)
        stack.callback(os.close, fd)
        control = path / "control.sock"
        if len(os.fsencode(control)) >= 100:
            control = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="neko-"))) / "ctl"
        control.unlink(missing_ok=True)
        stack.callback(control.unlink, missing_ok=True)
        policy = runtime.launch_policy(root)
        from backend.app import app

        app.state.server_launch = {
            "host": args.host,
            "port": args.port,
            "policy": policy,
            "project_root": str(runtime.PROJECT_ROOT),
            "cwd": os.getcwd(),
            "python_executable": sys.executable,
            "argv": [
                sys.executable, "-m", "backend.ops.server_runner",
                "--host", args.host, "--port", str(args.port),
                "--timeout-graceful-shutdown", str(args.timeout_graceful_shutdown),
            ],
            "log_file": str(root / "server.log"),
            "managed_by": "standalone" if policy[0] == "standalone" else "external",
            "control_socket": str(control),
        }
        server = Server(uvicorn.Config(
            app, host=args.host, port=args.port, proxy_headers=False, workers=1,
            timeout_graceful_shutdown=args.timeout_graceful_shutdown, lifespan="on",
        ), control, path, policy)
        server.run()


if __name__ == "__main__":
    main()
