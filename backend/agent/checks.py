"""Host-approved CLI probes. Never derive executables or argv from conversation text."""

import asyncio
import json
import os
import re
import shlex
import tempfile
from pathlib import Path

from backend.agent.cli_chat import run_sync
from backend.core import config, i18n, process_control
from backend.knowledge.router import SECRET
from backend.runtime import _windows_command
from backend.runtime.adapters.process import cli_env, managed_process
from backend.runtime.local_tools import LocalTools

PROBES = {
    "version": ("--version",),
    "help": ("--help",),
    "status": ("status",),
    "auth_status": ("auth", "status"),
}
WAITING = re.compile(
    r"waiting for (?:authorization|approval)|authorization[_ ]pending|"
    r"not (?:logged in|authenticated|authorized)|unauthenticated|unauthorized|expired|invalid credentials|"
    r"status[\"']?\s*[:=]\s*[\"']?not found|"
    r"(?:等待|尚未|需要|未)(?:用户)?(?:登录|授权)|(?:authenticated|logged_in)[\"']?\s*[:=]\s*false",
    re.IGNORECASE,
)
POSITIVE = re.compile(
    r"\b(?:logged in|authenticated|authorized)\b(?![\"']?\s*[:=]\s*false)|"
    r"\bstatus\s*:\s*(?:valid|active|connected|ok|found)\b|已登录|已授权|登录成功",
    re.IGNORECASE,
)
SENSITIVE = re.compile(
    r"://|(?:device|user|auth|verification)[_ -]?code|验证码|授权码|设备码|"
    r"token|cookie|password|secret|api[_ -]?key|bearer|authorization:|"
    r"[\w.-]+@[\w.-]+|[A-Za-z0-9_-]{32,}|/(?:home|Users)/|\d{8,}",
    re.IGNORECASE,
)


def configured():
    # HUB_CLI_CHECKS maps absolute executable paths to approved probe names.
    if config.CODEX_SANDBOX != "danger-full-access":
        return {}
    try:
        spec = json.loads(os.getenv("HUB_CLI_CHECKS", "{}"))
    except ValueError:
        return {}
    from backend.core import fs_security

    approved = {}
    if isinstance(spec, dict):
        for raw, names in spec.items():
            path = Path(raw)
            if (
                not path.is_absolute()
                or not isinstance(names, list)
                or (fs_security.IS_WINDOWS and path.suffix.lower() != ".exe")
                or not path.is_file()
                or not os.access(path, os.X_OK)
                or fs_security.is_symlink_or_reparse(path)
            ):
                continue
            try:
                if fs_security.IS_WINDOWS:
                    fs_security.verify_private_path(path, secret=False, is_dir=False)
                elif path.stat().st_mode & 0o022:
                    continue
            except (OSError, ValueError):
                continue
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,79}", path.name):
                continue
            for probe in PROBES:
                if probe in names:
                    approved[path.name, probe] = str(path)
    return approved


def check_cli(program, probe):
    if process_control.IS_WINDOWS:
        try:
            return run_sync(watch_probe(program, probe))
        except TimeoutError:
            return _receipt(probe, None, "")
    path = configured().get((program, probe))
    if not path:
        raise ValueError("当前权限或本机检查清单不允许此操作")
    with tempfile.TemporaryDirectory(prefix="hub-check-") as cwd:
        env = {
            "HOME": str(Path.home()),
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
        }
        local = LocalTools(cwd, env)
        command = shlex.join([path, *PROBES[probe]])
        code, output = run_sync(local.run_command_result(command, timeout_sec=10))
    return _receipt(probe, code, local.clean(output))


async def watch_probe(program, probe):
    """Execute only the host allowlisted binary and fixed argv, never a shell."""
    path = configured().get((program, probe))
    if not path:
        raise ValueError("当前权限或本机检查清单不允许此操作")
    env = {"HOME": str(Path.home()), "PATH": os.defpath, "LANG": "C.UTF-8", "NO_COLOR": "1"}
    windows = process_control.IS_WINDOWS
    scratch = _windows_command.private_scratch() if windows else tempfile.TemporaryDirectory(prefix="hub-watch-")
    with scratch as root:
        cwd = str(root)
        argv = [path, *PROBES[probe]]
        if windows:
            env = _windows_command.build_windows_env(cli_env(), Path(cwd))
        local = LocalTools(cwd, env)
        if not windows:
            sandbox = await asyncio.to_thread(local._command_sandbox)
            argv = [*sandbox, "--chdir", cwd, "--", *argv]
        async with asyncio.timeout(10), managed_process(
            argv, cwd, env,
            stderr=asyncio.subprocess.STDOUT, limit=65536,
        ) as proc:
            proc.stdin.close()
            data = bytearray()
            while chunk := await proc.stdout.read(16384):
                data.extend(chunk)
                if len(data) > 65536:
                    raise ValueError("探针输出超过上限")
            code = await proc.wait()
        return _receipt(probe, code, local.clean(data.decode("utf8", errors="replace")))


def _receipt(probe, code, output):
    login = probe == "auth_status"
    waiting = probe in ("status", "auth_status") and bool(WAITING.search(output))
    if login:
        # Never expose identity, raw credentials, URLs or device codes from auth output.
        confirmed = (
            code == 0 and not waiting and bool(POSITIVE.search(output))
        )
        safe = i18n.t("check.login") if confirmed else ""
    else:
        safe = (
            "\n".join(
                line
                for line in output.splitlines()
                if not SECRET.search(line) and not SENSITIVE.search(line)
            ).strip()
            if "PRIVATE KEY" not in output
            else ""
        )
    ok = code == 0 and bool(safe) and not waiting
    state = i18n.t("check.waiting") if waiting else "检查已返回" if ok else i18n.t("check.failed")
    return {
        "ok": ok,
        "probe": probe,
        "state": state,
        "exit_code": code,
        "exit": f"退出码 {code}" if code is not None else "命令超时",
        "output": safe,
        "waiting": waiting,
    }


PLEDGE = re.compile(
    r"(?:我(?:会|将|来|先|这就|马上|现在|接着|立即)|现在|接下来|马上|稍后|这就|立即)"
    r"(?:帮你|为你|再|去)?(?:核对|核实|检查|查询|验证|查看)(?!了|过|完)"
)


def final_answer(draft, results, needs_login, *, language=i18n.DEFAULT_LANGUAGE):
    """Use the latest receipt for each probe. None means one in-loop correction."""
    if not results:
        return draft if draft.strip() else None
    lines = []
    has_login = False
    for (program, probe), receipt in results.items():
        if probe == "auth_status":
            has_login = True
        if not receipt["ok"]:
            value = i18n.t("check.waiting" if receipt["waiting"] else "check.failed", language)
        else:
            value = i18n.t("check.login", language) if probe == "auth_status" else receipt["output"]
        if language == "en":
            code = receipt["exit_code"]
            exit_label = f"exit {code}" if code is not None else "timed out"
            lines.append(f"{program} · {probe}: {value} ({exit_label})")
        else:
            lines.append(f"{program} · {probe}：{value}（{receipt['exit']}）")
    if needs_login and not has_login:
        lines.append(i18n.t("check.unverified", language))
    if (
        not draft.strip()
        or PLEDGE.search(draft)
        or needs_login
        and not has_login
        or any(not v["ok"] for v in results.values())
    ):
        return "\n".join(lines)
    if has_login:
        if len(results) == 1:
            return lines[0]
        confirmed = i18n.t("check.login", language)
        if confirmed not in draft:
            return confirmed + (". " if language == "en" else "。") + draft
    return draft
