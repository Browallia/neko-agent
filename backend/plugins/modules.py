"""Load the approved snapshot and bind capabilities to its active generation."""

import ast
import asyncio
import importlib.abc
import importlib.util
import inspect
import sys
from collections import OrderedDict
from pathlib import PurePosixPath
from threading import Lock
from types import MappingProxyType
from uuid import uuid4
from weakref import WeakValueDictionary

from backend.plugins import secrets
from backend.plugins.daemon import ServiceSupervisor
from backend.plugins.models import FAILURE_LIMIT
from backend.plugins.sdk import (
    DeliveryResult,
    PluginBase,
    PluginContext,
    RuntimeExecutionPort,
)
from backend.runtime.provider_registry import registry as runtime_registry


class PackageModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, namespace, directory, files):
        self.namespace = namespace
        self.directory = directory
        self.files = files

    def load_entry(self, module, cls):
        sys.meta_path.insert(0, self)
        entry = importlib.import_module(f"{self.namespace}.{module}")
        plugin_class = getattr(entry, cls)
        if not issubclass(plugin_class, PluginBase):
            raise TypeError("插件入口必须继承 PluginBase")
        return plugin_class

    def close(self):
        for name in list(sys.modules):
            if name == self.namespace or name.startswith(self.namespace + "."):
                sys.modules.pop(name, None)
        if self in sys.meta_path:
            sys.meta_path.remove(self)

    def resolve(self, fullname):
        if fullname == self.namespace:
            return None, True
        relative = fullname.removeprefix(self.namespace + ".").replace(".", "/")
        init = relative + "/__init__.py"
        if init in self.files:
            return init, True
        module = relative + ".py"
        if module in self.files:
            return module, False
        if any(
            PurePosixPath(relative) in PurePosixPath(file).parents
            for file in self.files
        ):
            return None, True
        raise ModuleNotFoundError(fullname, name=fullname)

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.namespace or fullname.startswith(self.namespace + "."):
            _, is_package = self.resolve(fullname)
            return importlib.util.spec_from_loader(
                fullname, self, is_package=is_package
            )
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path, _ = self.resolve(module.__name__)
        if path is not None:
            module.__file__ = str(self.directory / path)
            exec(compile(self.files[path], module.__file__, "exec"), vars(module))


_DIRECT_IMPORTS = ("httpx", "http.client", "urllib.request", "requests", "aiohttp")
_DIRECT_CALLS = {
    "socket.create_connection",
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
}


def _import_violation(name):
    if name == "backend" or (
        name.startswith("backend.") and name != "backend.plugins.sdk"
    ):
        return "宿主私有导入；请使用 neko_plugin_sdk"
    if any(
        name == module or name.startswith(module + ".") for module in _DIRECT_IMPORTS
    ):
        return "直连 HTTP 导入；请使用 ctx.http"
    if name in _DIRECT_CALLS:
        return "未托管的网络或子进程调用；请使用 SDK 能力端口"
    return None


def audit_package_imports(files) -> tuple[str, ...]:
    """Report common legacy imports from the approved snapshot, without executing it.

    This is migration guidance, not isolation or a substitute for reviewing in-process code.
    """
    findings = []
    for path, source in sorted(files.items()):
        if not path.endswith(".py"):
            continue
        try:
            nodes = list(ast.walk(ast.parse(source, filename=path)))
        except (SyntaxError, ValueError, RecursionError):
            # Unused or platform-specific source did not block legacy loading.
            continue
        aliases = {}
        warnings = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                for item in node.names:
                    aliases[item.asname or item.name.split(".")[0]] = (
                        item.name if item.asname else item.name.split(".")[0]
                    )
                    if reason := _import_violation(item.name):
                        warnings.add((node.lineno, reason))
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                for item in node.names:
                    name = f"{node.module}.{item.name}"
                    aliases[item.asname or item.name] = name
                    # `from backend.plugins import sdk` is also a legacy SDK import.
                    if (
                        node.module == "backend.plugins.sdk"
                        or name == "backend.plugins.sdk"
                    ):
                        continue
                    if reason := _import_violation(name) or _import_violation(
                        node.module
                    ):
                        warnings.add((node.lineno, reason))
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            expression = node.func
            attrs = []
            while isinstance(expression, ast.Attribute):
                attrs.append(expression.attr)
                expression = expression.value
            if not isinstance(expression, ast.Name):
                continue
            name = ".".join(
                [aliases.get(expression.id, expression.id), *reversed(attrs)]
            )
            if name in {"__import__", "importlib.import_module"}:
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    if reason := _import_violation(node.args[0].value):
                        warnings.add((node.lineno, reason))
            elif name in _DIRECT_CALLS:
                warnings.add((node.lineno, _import_violation(name)))
        for line, reason in sorted(warnings):
            if len(findings) == 20:
                return (*findings, "更多兼容性提示已省略")
            findings.append(f"{path}:{line}: {reason}")
    return tuple(findings)


def validate_entry(package, instance, resolve_channel):
    instance.validate_config(instance.ctx.config)
    for hook in package.manifest.get("hooks", []):
        if not callable(getattr(instance, hook["handler"], None)):
            raise ValueError("缺少 Hook")
    for webhook in package.manifest.get("webhooks", []):
        if not inspect.iscoroutinefunction(getattr(instance, webhook["handler"], None)):
            raise ValueError("缺少异步 Webhook 处理器")
    if package.manifest.get("tools") and not callable(
        getattr(instance, "invoke_tool", None)
    ):
        raise ValueError("缺少工具入口")
    if "briefing" in package.manifest.get(
        "capabilities", []
    ) and not inspect.iscoroutinefunction(
        getattr(instance, "build_briefing_section", None)
    ):
        raise ValueError("缺少异步简报构建入口")
    if "digest" in package.manifest.get("capabilities", []) and not inspect.iscoroutinefunction(
        getattr(instance, "collect_digest", None)
    ):
        raise ValueError("缺少异步摘要采集入口")
    for channel in package.manifest.get("channels", []):
        resolve_channel(instance, channel["id"])


class AccessEpochs:
    """Per generation. Eviction expires old turns and queued inputs, never revives them."""

    def __init__(self):
        self._lock = Lock()
        self._epochs = OrderedDict()

    def issue(self, project, sid):
        key = project, sid
        with self._lock:
            if key not in self._epochs:
                if len(self._epochs) >= 128:
                    self._epochs.popitem(last=False)
                self._epochs[key] = uuid4().hex
            self._epochs.move_to_end(key)
            return self._epochs[key]

    def current(self, project, sid):
        with self._lock:
            return self._epochs.get((project, sid))

    def invalidate(self, project, sid):
        with self._lock:
            self._epochs.pop((project, sid), None)


class PluginGeneration:
    """Bind callbacks to this instance, never to the plugin ID alone on reload."""

    def __init__(self, package, *, deliver, perform, note_result):
        self.package = package
        self.codex_epochs = AccessEpochs()
        self.permissions = frozenset(package.manifest["permissions"])
        self.instance = None
        self.loading = True
        self.owner_ready = asyncio.Event()
        self._deliver = deliver
        self._perform = perform
        self._note_result = note_result
        # Long model calls (including approvals) are independent of plugin RPCs.
        self.turn_slots = asyncio.Semaphore(4)
        self.owner_locks = WeakValueDictionary()

    def current(self):
        package = self.package
        return package.generation is self and (
            self.loading
            or (package.instance is self.instance and package.failures < FAILURE_LIMIT)
        )

    def result(self, ok):
        if not self.loading and self.current():
            self._note_result(self.package, ok)

    async def refresh(self, pid):
        entry = runtime_registry.get(pid)
        if not self.current() or not entry or entry.plugin_id != self.package.id:
            raise ValueError("provider is not active")
        return await runtime_registry.refresh_provider(pid, force=True)

    async def sync(self):
        if self.current() and "runtime:provider" in self.permissions:
            await runtime_registry.sync_plugin(
                self.package, self.instance, self.result, self.current
            )

    async def deliver(self, channel, message):
        package = self.package
        if package.instance is not self.instance:
            return DeliveryResult(False, channel.channel_id, skipped_reason="disabled")
        task = asyncio.current_task()
        if task is package.worker or task in package.calls:
            return await self._deliver(package, channel, message)
        return await self._perform(
            package, self.instance, self._deliver, package, channel, message
        )

    def context(
        self,
        *,
        root,
        data_dir,
        secret_store,
        runtime_executor,
        host_info,
        host_credentials,
        changed,
        badge,
        invalidate_digest_cache,
        emit_domain_event=None,
        continuations=None,
        owners=None,
    ):
        from backend.core.attention import AttentionInbox
        from backend.runtime.codex_profiles import HostCodexProfileFactory

        package, permissions = self.package, self.permissions
        if "service" in package.manifest["capabilities"]:
            package.services = ServiceSupervisor(
                (
                    p.removeprefix("process:spawn:")
                    for p in permissions
                    if p.startswith("process:spawn:")
                ),
                data_dir,
                lambda: package.secrets,
                changed,
                host_credentials=host_credentials,
            )
        vault = (
            secrets.ScopedVault(secret_store, package.id)
            if "secrets:own" in permissions
            else None
        )
        has_publish = any(p.startswith("events:publish:") for p in permissions)
        return PluginContext(
            package.id,
            MappingProxyType(package.config),
            MappingProxyType(package.secrets),
            self.deliver,
            runtime=RuntimeExecutionPort(
                runtime_executor, _owners=owners,
                _authorized=lambda key: key in self.permissions and self.current() and not self.loading,
            )
            if "runtime:invoke" in permissions
            else None,
            attention=AttentionInbox(package.id)
            if "attention:publish" in permissions
            else None,
            update_badge=badge,
            host_info=host_info if "host:info" in permissions else None,
            secret_vault=vault,
            codex_profiles=HostCodexProfileFactory(root, package.id, vault)
            if "runtime:codex_profile" in permissions
            else None,
            notify_providers_changed=self.sync,
            refresh_runtime_provider=self.refresh
            if "runtime:provider" in permissions
            else None,
            data_dir=data_dir if "storage:own" in permissions else None,
            services=package.services,
            http=package.http_client,
            _invalidate_digest_cache=invalidate_digest_cache,
            continuations=continuations,
            _emit_domain_event=emit_domain_event if has_publish else None,
            notify_state_changed=changed,
            spawn_allowed=package.services.allowed if package.services else frozenset(),
        )
