"""Read-only diagnosis, shared by server_ctl and the authenticated Web API."""

import asyncio
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from functools import partial
from ipaddress import IPv4Interface
from pathlib import Path
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

import httpx

from backend.api import settings
from backend.core import (
    auth_token,
    config,
    fs_security,
    network_addresses,
    process_control,
    storage,
)
from backend.knowledge import dreaming
from backend.ops import server_runtime as runtime
from backend.plugins import manager
from backend.plugins import secrets as plugin_secrets
from backend.runtime import adapters, aux_llm, providers
from backend.runtime.adapters import dsh_config
from backend.runtime.adapters.openai_compat import OllamaAdapter
from backend.runtime.provider_registry import registry
from backend.runtime.tool_output import _EMAIL, _PHONE
from backend.safety.secret_detector import redact_secrets
from backend.version import VERSION

CHECK_TIMEOUT = 1.5
TOTAL_TIMEOUT = 2.8
CACHE_SECONDS = 10
FORCE_COOLDOWN = 3
MIB = 1024 * 1024
CARDS = {
    "system": ("本机服务与资料库", "查看排查信息"),
    "models": ("对话账号与模型", "去账号设置"),
    "memory": ("记忆整理与搜索", "查看记忆整理"),
    "network": ("手机扫码与访问", "打开设备与连接"),
    "plugins": ("已装扩展状态", "前往插件管理"),
}


@dataclass(frozen=True)
class ServerView:
    launch: dict | None
    token: bool
    lan: IPv4Interface | None
    healthy: bool


def _open_local(path):
    fd = fs_security.open_regular_nofollow(Path(path), os.O_RDONLY)
    handle = os.fdopen(fd, "rb")
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or not fs_security.is_owned_by_current_user(
        fd=handle.fileno(), info=info
    ):
        handle.close()
        raise ValueError("not a local regular file")
    return handle


def _read_registration(root):
    try:
        with _open_local(root / "runtime/server.json") as stream:
            record = json.loads(stream.read(16384))
        if runtime.has_identity(record) and process_control.process_alive(record["pid"]):
            return record
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    return None


def _local_server(root):
    token = bool(auth_token.read_probe_token(root))
    lan = None
    if not token and (raw_lan := os.getenv("AGENT_LAN", "")):
        try:
            lan = IPv4Interface(raw_lan)
        except ValueError:
            pass
    return ServerView(_read_registration(root), token, lan, False)


async def _health(root, view):
    launch = view.launch or {}
    host = launch.get("host", "")
    if not isinstance(host, str):
        return False
    host = host.strip("[]").lower().rstrip(".")
    host = {"0.0.0.0": "127.0.0.1", "localhost": "127.0.0.1", "::": "::1"}.get(
        host, host
    )
    port = launch.get("port")
    # A stale file must never send the host token to a remote server.
    ip = network_addresses.ip_address(host)
    if type(port) is not int or not 0 < port < 65536 or ip is None:
        return False
    if not auth_token.is_loopback_host(host) and not any(
        address == ip for _, address in network_addresses.interface_addresses()
    ):
        return False
    address = f"[{host}]" if ":" in host else host
    token = auth_token.read_probe_token(root)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        reply = await client.get(f"http://{address}:{port}/api/health", headers=headers)
        if reply.status_code == 200 and isinstance(body := reply.json(), dict):
            return body.get("status") == "ok" and (
                (not token and "pid" not in body) or runtime.same_instance(body, launch)
            )
    return False


def _readonly_database(root, *, cli, timeout=0.05):
    # A normally stopped WAL DB has no sidecars. In that case inspect the
    # checkpointed snapshot in CLI mode without SQLite creating WAL/SHM files.
    immutable = cli and not any(
        (root / f"agent.sqlite3-{suffix}").exists() for suffix in ("wal", "shm")
    )
    return storage.readonly_database(root, timeout=timeout, immutable=immutable)


def _library(root, *, cli=False):
    path = root / "agent.sqlite3"
    size = path.stat().st_size
    with _readonly_database(root, cli=cli, timeout=0.12) as db:
        if size <= 50 * MIB:
            try:
                deadline = time.monotonic() + 0.95
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
                integrity = db.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
                check = "quick_check"
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
                    raise
                integrity, check = None, "quick_check_timeout"
            finally:
                db.set_progress_handler(None, 0)
        else:
            db.execute("PRAGMA schema_version").fetchone()
            integrity, check = None, "light_large_database"
        fts = True
        for table in ("message_fts", "wiki_fts_v2"):
            try:
                db.execute(
                    f"SELECT rowid FROM {table} WHERE {table} MATCH ? LIMIT 1",
                    ("nekodoctorprobe",),
                ).fetchone()
            except sqlite3.Error:
                fts = False
        last = dreaming.status(db).get("last_status")
        values = {
            k: v
            for k, v in db.execute(
                "SELECT key,value FROM settings WHERE key GLOB '*_model'"
            )
        }
    return integrity, check, fts, last == "error", values


def _disk(root):
    folder = next(path for path in (root, *root.parents) if path.is_dir())
    return shutil.disk_usage(folder).free // MIB


def _permissions(root):
    insecure = []
    for name in (auth_token.TOKEN_FILENAME, "secrets.json"):
        try:
            path = root / name
            auth_token._validate_token_stat(path, path.lstat())
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            insecure.append(name)
    return insecure


def _selection():
    return settings.selection()


def _codex():
    status = providers.probe("codex", timeout=1.1, check_app_server=False)["status"]
    # login status only attests the native account, not a local custom channel.
    if status != "ready" and config.CODEX_BIN and config.codex_provider():
        return "configured"
    return status


def _dsh():
    if not (exe := dsh_config.binary()):
        return "not_installed"
    check = partial(dsh_config._check, timeout=0.55)
    return dsh_config._probe(exe, *dsh_config.credentials(), check=check).status


async def _claude():
    return (await adapters.get_adapter("claude").probe_health()).status


async def _copilot():
    if not adapters.get_adapter("copilot").is_configured():
        return "not_installed"
    return (await adapters.get_adapter("copilot").probe_health()).status


def _deepseek(offline):
    if not config.DEEPSEEK_API_KEY:
        return "unconfigured"
    if offline:
        return "configured"
    result = providers.check_deepseek(timeout=1)
    if result.get("status") != "ready":
        return "unconfigured"
    if "balance" in result:
        return "ready" if result["balance"].get("is_available") else "unavailable"
    return "unknown"


async def _ollama(wanted):
    if not wanted:
        return "unconfigured"
    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        response = await client.get(OllamaAdapter()._base_url() + "/api/version")
    return "ready" if response.status_code == 200 else "unavailable"


def _network(view):
    endpoints = network_addresses.pairing_addresses(
        view.launch, token=view.token, lan=view.lan
    )["endpoints"]
    urls = [
        raw.strip()
        for raw in os.getenv("NEKO_PUBLIC_URL", "").split(",")
        if raw.strip()
    ]
    return (
        bool(endpoints),
        any(urlsplit(item["url"]).scheme == "https" for item in endpoints),
        any(not network_addresses.remote_url(raw) for raw in urls),
    )


def _plugins():
    host = manager.host()
    packages = [p for p in tuple(host.packages.values()) if p.enabled] if host else []
    return len(packages), sum(
        p.broken or (not p.is_static_theme and p.instance is None) for p in packages
    )


# Raw server logs are not a diagnostic data source. Only recognized startup events
# can contribute a line, and even then no arbitrary message/traceback text passes.
_LOG_EVENTS = (
    (
        r"Neko listening on [^\s]+ \(auth=(?:auto|explicit|lan_legacy|none)(?:, token_file=[^\n]+)?, lan_reachable=(true|false)\)",
        "Neko listener started",
    ),
    (r"INFO:\s+Started server process \[\d+\]", "Server process started"),
    (r"INFO:\s+Application startup complete\.", "Application startup complete"),
    (r"INFO:\s+Waiting for application startup\.", "Waiting for application startup"),
    (r"ERROR:\s+Application startup failed\. Exiting\.", "Application startup failed"),
    (r"ERROR:\s+Error loading ASGI app\..*", "Application import failed"),
    (r"ERROR:\s+.*address already in use.*", "Listener could not bind: address in use"),
    (r"ERROR:\s+Exception in ASGI application", "Server reported a request error"),
)
_URL = re.compile(r"\b(https?)://[^\s<>\"']+", re.IGNORECASE)
# Keep the known local credential basename, not hosts containing that name.
_DOMAIN = re.compile(
    r"(?<![\w.])(?!secrets\.json(?![\w.-]))"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?![\w.])",
    re.IGNORECASE,
)
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
_IPV6 = re.compile(
    r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,}[0-9a-f:.]*(?:%[\w.-]+)?", re.IGNORECASE
)


def _exact_values(root, *, cli=False):
    result = auth_token.known_secret_values(root)
    try:
        with _open_local(root / "secrets.json") as stream:
            raw = json.loads(stream.read(65536))
        if isinstance(raw, dict):
            result.update(
                value for value in raw.values() if isinstance(value, str) and value
            )
    except (OSError, ValueError, RecursionError):
        pass
    try:
        with _readonly_database(root, cli=cli) as db:
            result.update(
                row[0]
                for row in db.execute(
                    "SELECT value FROM settings WHERE lower(key) GLOB '*_api_key'"
                )
                if row[0]
            )
    except sqlite3.Error:
        pass
    return result


def _redact(text, root, exact):
    # 1: known secrets, 2: credential patterns, 3: personal data, 4: environment identity.
    text = redact_secrets(
        plugin_secrets.redact(text, exact, preserve_lines=True), preserve_lines=True
    )
    text = _PHONE.sub("[已脱敏]", _EMAIL.sub("[已脱敏]", text))
    paths = {
        str(Path.home()): "~",
        str(config.PROJECT_ROOT): "$NEKO_REPO",
        str(root): "$AGENT_HOME",
    }
    for path in sorted(paths, key=len, reverse=True):
        text = text.replace(path, paths[path])
    text = _URL.sub(lambda match: match[1] + "://[已隐藏]", text)
    text = _DOMAIN.sub("[域名已隐藏]", text)
    # Keep a redacted listener address as one token for the log allowlist.
    text = _IPV6.sub("[IPv6已隐藏]", text)
    return _IPV4.sub(lambda m: ".".join(m[0].split(".")[:2]) + ".x.x", text)


def _diagnostic_material(root, *, cli=False):
    exact = _exact_values(root, cli=cli)
    try:
        with _open_local(root / "server.log") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 16384))
            tail = stream.read(16384).decode("utf8", errors="replace")
    except (OSError, ValueError):
        tail = ""
    safe_tail = _redact(tail, root, exact)
    # 5: strict allowlist. Never forward unstructured logs or business data.
    lines = [
        event
        for line in safe_tail.splitlines()
        for pattern, event in _LOG_EVENTS
        if re.fullmatch(pattern, line)
    ]
    try:
        with _readonly_database(root, cli=cli) as db:
            for name, count in db.execute("""SELECT event,sum(count) FROM runtime_event_counts
                    WHERE day>=date('now','-29 days') AND (event='proposal_missing'
                    OR event GLOB 'card_validation_failed*') GROUP BY event"""):
                if re.fullmatch(r"proposal_missing|card_validation_failed(?:_[a-z_]{1,32})?", name):
                    lines.append(f"{name}: {int(count)}")
    except (sqlite3.Error, OSError, ValueError):
        pass
    return exact, lines[-15:]


def _report(root, view, data, *, mode, duration):
    human, tech = [], []
    exact, logs = data.get("diagnostics") or (set(), [])

    def card(key, state, message, reason):
        title, action = CARDS[key]
        human.append(
            {
                "id": key,
                "status": state,
                "title": title,
                "message": message,
                "action": action if state != "ok" else None,
            }
        )
        tech.append(
            {"id": key, "status": state, "reason": _redact(reason, root, exact)}
        )

    library = data.get("library")
    integrity, check, fts, dreaming_failed, saved_models = library or (
        None,
        "unavailable",
        False,
        False,
        {},
    )
    free = data.get("disk")
    insecure = data.get("permissions")
    running = view.healthy or data.get("health") is True
    system_reason = (
        f"service={'online' if running else mode}; registration={'live' if view.launch else 'missing'}; "
        f"SQLite={check}/{integrity}; FTS={'ready' if fts else 'unavailable'}; "
        f"disk_free_MiB={free}; credentials={','.join(insecure or []) or ('unchecked' if insecure is None else 'private')}"
    )
    if free is not None and free < 100:
        card(
            "system", "error", "本机存储空间不足，新的记录可能无法保存。", system_reason
        )
    elif not library or integrity is False:
        card(
            "system",
            "error",
            "资料库暂时读不到或需要检查，请先保留备份。",
            system_reason,
        )
    elif (
        not fts
        or insecure
        or free is None
        or free < 500
        or not running
        or check == "quick_check_timeout"
    ):
        message = (
            "访问凭证文件权限偏宽，建议收紧保护。"
            if insecure
            else "当前只检查了本机文件，没有连到运行中的服务。"
            if not running
            else "资料库已连通，但有项目需要留意。"
        )
        card("system", "warn", message, system_reason)
    else:
        card("system", "ok", "服务运行稳定，资料库可正常读写。", system_reason)

    selected = data.get("selection")
    provider_status = data.get("plugins_providers") or {}
    builtin = {
        key: data.get(key) or "unknown"
        for key in ("agy", "codex", "claude", "copilot", "dsh", "deepseek", "ollama")
    }
    provider, override = selected or ("unknown", "")
    if provider == "auto":
        provider = _auto_provider(builtin, data.get("preferred_runtime"))
    active = builtin.get(provider, "unknown")
    if provider not in builtin and provider in provider_status:
        active = (
            "ready"
            if provider_status[provider]["health"]["available"]
            else "unavailable"
        )
    if provider == "ollama" and not _ollama_main_configured():
        active = "unconfigured"
    # The technical payload accepts only normalized statuses and known provider identifiers.
    states = {
        "ready",
        "unconfigured",
        "unavailable",
        "not_logged_in",
        "logged_out",
        "not_installed",
        "configured",
    }
    reason = "; ".join(
        f"{key}={value if value in states else 'unknown'}"
        for key, value in builtin.items()
    )
    reason += f"; selected={provider if provider in (*builtin, 'local', 'unknown') else 'extension'}"
    reason += f"; active={active if active in states else 'unknown'}"
    if provider == "local" or active in ("unknown", "configured"):
        card("models", "warn", "当前只能使用本地规则，或还未确认对话模型可用。", reason)
    elif active != "ready":
        card(
            "models", "error", "当前选用的对话模型暂不可用，请检查账号或服务。", reason
        )
    elif any(
        builtin[key] in {"logged_out", "not_logged_in"}
        for key in builtin
        if key != provider
    ):
        card("models", "warn", "当前对话模型可用，但有备用账号尚未登录。", reason)
    else:
        card("models", "ok", "当前对话模型已就绪，可以聊天。", reason)

    embed = bool(os.getenv("OLLAMA_EMBED_MODEL", "").strip())
    available = {
        key: [saved_models.get(f"{key}_model") or "default"]
        for key, value in builtin.items()
        if value in ("ready", "configured")
        and (key != "ollama" or _ollama_main_configured())
    }
    available.update(
        {
            key: ["default"]
            for key, value in provider_status.items()
            if value.get("health", {}).get("available") and value.get("models")
        }
    )
    auxiliary = bool(
        aux_llm.routes(
            available=available, selection=(provider, override), settings=saved_models
        )
    )
    reason = f"FTS={fts}; embedding={'configured' if embed else 'off'}; auxiliary_route={auxiliary}; last_dreaming_error={dreaming_failed}"
    if not fts:
        card("memory", "error", "资料搜索暂不可用，请先检查资料库。", reason)
    elif dreaming_failed or not auxiliary or (embed and builtin["ollama"] != "ready"):
        card(
            "memory", "warn", "关键词搜索正常，记忆整理或可选搜索功能需要检查。", reason
        )
    else:
        card("memory", "ok", "记忆整理可用，资料可用关键词搜索。", reason)

    network = data.get("network")
    reachable, https, invalid = network or (False, False, False)
    reason = f"pairing_endpoint={reachable}; HTTPS={https}; invalid_public_url={invalid}; legacy_LAN={view.lan is not None}"
    if view.lan is not None and not view.token:
        card(
            "network", "warn", "当前使用旧的局域网免密方式，建议开启设备配对。", reason
        )
    elif invalid:
        card("network", "warn", "有远程连接地址格式不正确，请检查设置。", reason)
    elif not reachable:
        card("network", "warn", "暂未发现可供手机扫码的连接地址。", reason)
    elif not https:
        card(
            "network",
            "warn",
            "手机可在同一网络访问，但普通连接会限制网页听写。",
            reason,
        )
    else:
        card("network", "ok", "已发现可用于手机扫码的加密连接地址。", reason)

    if (plugins := data.get("plugins")) and plugins[0]:
        card(
            "plugins",
            "warn" if plugins[1] else "ok",
            f"有 {plugins[1]} 个扩展未就绪，不影响主功能。"
            if plugins[1]
            else "已启用的扩展均正常。",
            f"enabled={plugins[0]}; not_ready={plugins[1]}",
        )
    status = max((item["status"] for item in human), key=("ok", "warn", "error").index)
    meta = {
        "neko": VERSION,
        "os": platform.system(),
        "python": platform.python_version(),
    }
    prompt = "请协助排查 Neko。以下是只读诊断，请先建议核验步骤，不要直接修改服务。\n"
    prompt += (
        _redact(
            " · ".join(f"{key}={value}" for key, value in meta.items()), root, exact
        )
        + "\n"
    )
    prompt += "\n".join(
        f"- {item['id']} [{item['status']}]: {item['reason']}" for item in tech
    )
    if logs:
        prompt += "\n最近启动/错误事件（白名单）：\n" + "\n".join(
            f"- {line}" for line in logs
        )
    return {
        "status": status,
        "mode": mode,
        "duration_ms": duration,
        "human": human,
        "tech": tech,
        "assistant_prompt": prompt,
    }


def _preferred_runtime():
    section = config.read_toml_config().get("server")
    return section.get("runtime") if isinstance(section, dict) else None


def _ollama_main_configured():
    return bool(
        os.getenv("OLLAMA_FAST_MODEL", "").strip()
        or os.getenv("OLLAMA_STRONG_MODEL", "").strip()
    )


def _auto_provider(statuses, preferred):
    # Apply the same priority without invoking a second DSH CLI health probe.
    if config.USE_DEEPSEEK and config.DEEPSEEK_API_KEY:
        return "deepseek"
    if _ollama_main_configured():
        return "ollama"
    if (
        preferred == "codex"
        and config.CODEX_BIN
        or preferred == "copilot"
        and statuses.get("copilot") == "ready"
        or preferred == "claude"
        and statuses["claude"] == "ready"
        or preferred == "dsh"
        and statuses["dsh"] == "ready"
    ):
        return preferred
    return (
        "codex"
        if config.CODEX_BIN
        else "copilot"
        if statuses.get("copilot") == "ready"
        else "claude"
        if statuses["claude"] == "ready"
        else "agy"
        if config.AGY_BIN
        else "local"
    )


class Doctor:
    """A cancelled HTTP waiter does not cancel the shared inspection."""

    def __init__(self, root=None):
        self.root = root
        self.lock = asyncio.Lock()
        self.task = None
        self.cached = None
        self.finished = float("-inf")
        self.workers = BoundedSemaphore(16)

    async def _sync_probe(self, fn):
        # A timed-out file or CLI check may still be unwinding. Keep counting it
        # against the worker cap until it actually stops, even after a refresh.
        if not self.workers.acquire(blocking=False):
            return None
        loop = asyncio.get_running_loop()
        result = loop.create_future()

        def finish(value):
            if not result.done():
                result.set_result(value)

        def run():
            try:
                value = fn()
            except Exception:
                value = None
            finally:
                self.workers.release()
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(finish, value)
                except RuntimeError:
                    pass

        try:
            Thread(target=run, name="neko-doctor-probe", daemon=True).start()
        except RuntimeError:
            self.workers.release()
            return None
        return await result

    async def _bounded(self, fn, *, async_fn=False):
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                if async_fn:
                    return await fn()
                return await self._sync_probe(fn)
        except Exception:
            # Never make exception text, provider payloads or file contents public.
            return None

    async def inspect(self, *, view=None, offline=False):
        start = time.monotonic()
        root = self.root or config.ROOT
        data = {}
        web = view is not None
        view = view or ServerView(None, False, None, False)

        async def runtime_checks():
            nonlocal view
            if not web:
                view = await self._bounded(partial(_local_server, root)) or view
            await asyncio.gather(
                probe("network", partial(_network, view)),
                *(
                    [probe("health", partial(_health, root, view), async_fn=True)]
                    if not (web or offline) and view.launch
                    else []
                ),
            )

        async def probe(key, fn, *, async_fn=False):
            data[key] = await self._bounded(fn, async_fn=async_fn)

        jobs = {
            "library": partial(_library, root, cli=not web),
            "disk": partial(_disk, root),
            "permissions": partial(_permissions, root),
            "selection": _selection,
            "preferred_runtime": _preferred_runtime,
            "agy": lambda: providers.probe("agy", timeout=1.1, check_app_server=False)[
                "status"
            ],
            "codex": _codex,
            "dsh": _dsh,
            "deepseek": partial(_deepseek, offline),
            "plugins": _plugins,
            "plugins_providers": registry.public_providers,
            "diagnostics": partial(_diagnostic_material, root, cli=not web),
        }
        wanted = _ollama_main_configured() or bool(
            os.getenv("OLLAMA_EMBED_MODEL", "").strip()
        )
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT):
                await asyncio.gather(
                    runtime_checks(),
                    *(probe(key, fn) for key, fn in jobs.items()),
                    probe("claude", _claude, async_fn=True),
                    probe("copilot", _copilot, async_fn=True),
                    probe("ollama", partial(_ollama, wanted), async_fn=True),
                )
        except TimeoutError:
            pass
        return _report(
            root,
            view,
            data,
            mode="online" if web or data.get("health") is True else "offline",
            duration=round((time.monotonic() - start) * 1000),
        )

    async def _refresh(self, view):
        self.cached = await self.inspect(view=view)
        self.finished = time.monotonic()
        return self.cached

    async def get(self, *, view, force=False):
        async with self.lock:
            if self.task is None or self.task.done():
                ttl = FORCE_COOLDOWN if force else CACHE_SECONDS
                if self.cached is not None and time.monotonic() - self.finished < ttl:
                    return self.cached
                self.task = asyncio.create_task(self._refresh(view))
            active = self.task
        return await asyncio.shield(active)


def cli(args, root):
    async def inspect():
        return await Doctor(root).inspect(offline=args.offline)

    result = asyncio.run(inspect())
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.copy_prompt:
        print(result["assistant_prompt"])
    else:
        labels = {
            "ok": ("32", "正常"),
            "warn": ("33", "提醒"),
            "error": ("31", "需处理"),
        }
        for item in result["human"]:
            color, label = labels[item["status"]]
            marker = (
                f"\033[{color}m{label}\033[0m"
                if sys.stdout.isatty() and "NO_COLOR" not in os.environ
                else label
            )
            action = f" 建议：{item['action']}。" if item["action"] else ""
            print(f"[{marker}] {item['title']}：{item['message']}{action}")
    return int(result["status"] == "error")
