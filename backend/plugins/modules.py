"""Import relative Python modules from the same snapshot that was approved."""

import ast
import importlib.abc
import importlib.util
import inspect
import sys
from pathlib import PurePosixPath

from backend.plugins.sdk import PluginBase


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
    for channel in package.manifest.get("channels", []):
        resolve_channel(instance, channel["id"])
