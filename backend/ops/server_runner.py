"""Start the single-process backend and notify SSE before Uvicorn drains HTTP."""

import argparse
import asyncio
import logging
import os
import secrets
import signal
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

import uvicorn

from backend.core import auth_token, devices, events, fs_security, network_addresses
from backend.ops import server_ctl, update_gate
from backend.ops import server_runtime as runtime
from backend.ops.terminal_qr import render_terminal_qr

logger = logging.getLogger(__name__)


def _display_path(path: Path) -> str:
    home = Path.home()
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


def format_startup_output(
    app_obj,
    *,
    host: str,
    port: int,
    token_cfg: auth_token.TokenConfig,
    lan=None,
    interactive: bool,
) -> str:
    addresses = network_addresses.pairing_addresses(
        {"host": host, "port": port}, token=bool(token_cfg.value), lan=lan,
    )
    lan_reachable = addresses["lan_reachable"]
    token_file_part = f", token_file={_display_path(token_cfg.path)}" if token_cfg.path else ""
    if not interactive:
        return (
            f"Neko listening on {host}:{port} "
            f"(auth={token_cfg.source}{token_file_part}, lan_reachable={str(lan_reachable).lower()})"
        )

    lines = ["", f"Neko is running on {host}:{port}"]
    local_note = (
        " (local loopback bypass enabled)"
        if token_cfg.source == "auto" and not auth_token.local_no_auth_enabled()
        else ""
    )
    lines.append(f"  Local:      http://127.0.0.1:{port}/{local_note}")
    if token_cfg.path:
        lines.append(f"  Token file: {_display_path(token_cfg.path)} (0600, never printed)")
    elif token_cfg.source == "explicit":
        lines.append("  Auth:       explicit AGENT_TOKEN")

    if token_cfg.source == "lan_legacy":
        if addresses["endpoints"]:
            lines.append(f"  LAN:        {addresses['endpoints'][0]['url']}")
        lines.append(
            "  Notice:     Legacy AGENT_LAN mode is active. Remove AGENT_LAN to enable "
            "auto strong token and QR pairing."
        )
        return "\n".join(lines) + "\n"

    endpoints = addresses["endpoints"]
    devices_service = getattr(app_obj.state, "devices", None)
    if endpoints and token_cfg.value and devices_service is not None:
        try:
            issued = devices_service.issue()
        except devices.DeviceError as exc:
            lines.append(f"  Notice:     Could not issue startup pairing code: {exc}")
        else:
            primary_url = server_ctl.format_pair_url(endpoints[0]["url"], issued["code"])
            minutes = max(1, int(issued["ttl_seconds"]) // 60)
            lines.append("")
            try:
                lines.append(render_terminal_qr(primary_url))
            except Exception as exc:
                logger.warning("终端二维码渲染失败，已降级为文本配对链接: %s", exc)
                lines.append("  QR Code:    (unavailable; install `segno` or open Pair URL directly)")
            lines.append(f"  Pair URL:   {primary_url}")
            lines.append(f"  Pair Code:  {issued['code']} (one-time, expires in {minutes} min)")
            lines.append(
                "  Refresh:    Open 'Devices' in the sidebar or run "
                "`python -m backend.ops.server_ctl pair`"
            )
    elif addresses["listen_restricted"]:
        lines.append(
            f"  Notice:     Bound to loopback ({host}:{port}); no LAN QR code generated. "
            "Unset HOST=127.0.0.1 or set HOST=0.0.0.0 for LAN QR pairing."
        )
    return "\n".join(lines) + "\n"


def emit_startup_output(app_obj, *, host: str, port: int, token_cfg: auth_token.TokenConfig, lan=None) -> None:
    no_banner = os.getenv("NEKO_NO_BANNER", "").strip().lower() in {"1", "true", "yes", "on"}
    interactive = sys.stdout.isatty() and not no_banner
    text = format_startup_output(
        app_obj, host=host, port=port, token_cfg=token_cfg, lan=lan, interactive=interactive,
    )
    print(text, flush=True)


class Server(uvicorn.Server):
    def __init__(
        self,
        config,
        control_path,
        runtime_path,
        policy,
        *,
        on_started=None,
        app_obj=None,
        control_secret: str | None = None,
    ):
        super().__init__(config)
        self.control_path = control_path
        self.runtime_path = runtime_path
        self.policy = policy
        self.on_started = on_started
        self.app_obj = app_obj
        self.control_secret = control_secret
        self.loop: asyncio.AbstractEventLoop | None = None

    def request_graceful_stop(self) -> None:
        events.begin_shutdown()
        self.should_exit = True

    async def serve(self, sockets=None):
        self.loop = asyncio.get_running_loop()
        try:
            await super().serve(sockets)
        finally:
            await self.close_control()
            self.loop = None

    async def close_control(self):
        control = getattr(self, "control", None)
        if control is not None:
            self.control = None
            control.close()
            await control.wait_closed()

    @contextmanager
    def capture_signals(self):
        # Let the launcher finish cleaning up its control endpoint before process exit.
        sigs = [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGBREAK"):
            sigs.append(signal.SIGBREAK)
        handlers = {sig: signal.signal(sig, self.handle_exit) for sig in sigs}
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
        use_tcp_control = self.control_path is None or fs_security.IS_WINDOWS
        if use_tcp_control:
            self.control = await asyncio.start_server(
                self.handle_control, host="127.0.0.1", port=0, limit=4096,
            )
            port = self.control.sockets[0].getsockname()[1]
            if self.app_obj is not None and isinstance(
                getattr(self.app_obj.state, "server_launch", None), dict
            ):
                self.app_obj.state.server_launch["control_port"] = port
            try:
                await super().startup(sockets)
            except BaseException:
                await self.close_control()
                raise
            if not self.started:
                await self.close_control()
                return
        else:
            await super().startup(sockets)
            if not self.started:
                return
            self.control = await asyncio.start_unix_server(
                self.handle_control, path=self.control_path, limit=4096,
            )
        await server_ctl.resume_external(self.runtime_path)
        if self.on_started is not None:
            try:
                self.on_started()
            except Exception:
                logger.warning("启动横幅输出失败，将继续运行服务", exc_info=True)

    async def shutdown(self, sockets=None):
        events.begin_shutdown()
        await self.close_control()
        await super().shutdown(sockets)

    async def handle_control(self, reader, writer):
        await server_ctl.handle_control(
            self.runtime_path,
            self.policy,
            reader,
            writer,
            app=self.app_obj,
            control_secret=self.control_secret,
            on_stop=self.request_graceful_stop if fs_security.IS_WINDOWS else None,
        )


def main():
    root = runtime.load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("HOST") or runtime.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=os.getenv("PORT") or str(runtime.DEFAULT_PORT))
    parser.add_argument("--timeout-graceful-shutdown", type=int,
                        default=os.getenv("GRACEFUL_SHUTDOWN_TIMEOUT") or "15")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.timeout_graceful_shutdown < 0:
        parser.error("port must be 1–65535 and the shutdown timeout must be nonnegative")
    os.environ["PORT"] = str(args.port)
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
            with ExitStack() as attempt:
                attempt.callback(os.close, fd)
                if not update_gate.transaction(path).get("boot_blocked"):
                    stack.enter_context(attempt.pop_all())
                    break
        control_secret: str | None = None
        control_launch: dict[str, object]
        if fs_security.IS_WINDOWS:
            control = None
            control_secret = secrets.token_hex(32)
            secret_path = path / "control.secret"
            fs_security.atomic_write_text(secret_path, control_secret + "\n", private=True)
            stack.callback(fs_security.unlink_force, secret_path)
            control_launch = {
                "control_host": "127.0.0.1",
                "control_secret_file": str(secret_path),
            }
        else:
            control = path / "control.sock"
            if len(os.fsencode(control)) >= 100:
                control = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="neko-"))) / "ctl"
            control.unlink(missing_ok=True)
            stack.callback(control.unlink, missing_ok=True)
            control_launch = {"control_socket": str(control)}
        policy = runtime.launch_policy(root)
        import backend.app as app_module

        app = app_module.app
        lan = getattr(app_module, "LAN", None)
        token_cfg = auth_token.resolve_master_token(root, lan=lan)
        auth_token.assert_bind_security(args.host, token_cfg, lan=lan)
        setter = getattr(app_module, "set_auth_token", None)
        if callable(setter):
            setter(token_cfg, app)
        else:
            app.state.auth_token = token_cfg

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
            **control_launch,
        }
        server = Server(uvicorn.Config(
            app, host=args.host, port=args.port, proxy_headers=False, workers=1,
            timeout_graceful_shutdown=args.timeout_graceful_shutdown, lifespan="on",
        ), control, path, policy,
            app_obj=app,
            control_secret=control_secret,
            on_started=lambda: emit_startup_output(
                app, host=args.host, port=args.port, token_cfg=token_cfg, lan=lan,
            ),
        )
        server.run()


if __name__ == "__main__":
    main()
