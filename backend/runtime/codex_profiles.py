"""Construct isolated Codex homes from typed, validated profile settings only."""

import json
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from backend.plugins import secrets
from backend.plugins.manifest import PLUGIN_ID
from backend.plugins.sdk import PROVIDER_ID_RE, CodexProfileSpec, ModelDescriptor
from backend.plugins.sdk import atomic_write_text as atomic_text
from backend.runtime.codex_catalog import valid_input_modalities
from backend.runtime.provider_security import catalog, credential_env, endpoint, header


@dataclass(frozen=True)
class CodexProfileRuntimeConfig:
    codex_home: Path
    provider_id: str
    display_name: str
    secret_env_resolver: Callable[[], dict[str, str]]
    models: tuple[ModelDescriptor, ...]
    supports_web_search: bool
    model_vision: Mapping[str, bool] = field(default_factory=lambda: MappingProxyType({}))


class HostCodexProfileFactory:
    def __init__(self, root, plugin_id, vault=None):
        if not PLUGIN_ID.fullmatch(plugin_id):
            raise ValueError("invalid plugin ID")
        self.root, self.plugin_id, self.vault = Path(root).resolve(), plugin_id, vault

    def _home(self, pid, create=False):
        if not PROVIDER_ID_RE.fullmatch(pid):
            raise ValueError("invalid profile ID")
        home = self._safe_directory(
            self.root / "runtime" / "codex_profiles" / self.plugin_id / pid
        )
        if create:
            path = self.root
            for segment in home.relative_to(self.root).parts:
                path /= segment
                path.mkdir(mode=0o700, exist_ok=True)
            home.chmod(0o700)
        return home

    @staticmethod
    def _safe_directory(path):
        if path.resolve() != path or path.is_relative_to(
            (Path.home() / ".codex").resolve()
        ):
            raise ValueError("unsafe profile directory")
        return path

    def _materialize(self, profile_id, files, *, missing_only=False):
        home = self._home(profile_id)
        for name in ("config.toml", "models_catalog.json"):
            path = home / name
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError("unsafe profile files")
        if missing_only and all((home / name).is_file() for name in files):
            return
        self._home(profile_id, create=True)
        for name, contents in files.items():
            path = home / name
            if not missing_only or not path.is_file():
                atomic_text(path, contents)

    def create_adapter(self, spec: CodexProfileSpec):
        from backend.runtime.adapters.codex import CodexAppServerAdapter

        url = endpoint(spec.base_url)
        if spec.wire_api not in ("chat", "responses") or spec.auth_mode not in (
            "api_key",
            "none",
        ):
            raise ValueError("unsupported profile")
        if any(
            type(v) is not int or not 0 <= v <= 10
            for v in (spec.stream_max_retries, spec.request_max_retries)
        ):
            raise ValueError("invalid retry limit")
        if (
            not isinstance(spec.display_name, str)
            or len(spec.display_name) > 160
            or re.search(r"[\x00-\x1f\x7f]", spec.display_name)
            or spec.default_model
            and not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,159}", spec.default_model
            )
        ):
            raise ValueError("invalid profile description or model")
        if spec.api_key_env_var:
            credential_env(spec.api_key_env_var)
        for k, v in spec.custom_headers.items():
            header(k, v, public=True)
        names = {name.lower() for name in spec.custom_headers}
        if len(names) != len(spec.custom_headers):
            raise ValueError("duplicate header")
        refs = {}
        for index, (name, ref) in enumerate(spec.header_secret_refs.items()):
            header(name, ref)
            if name.lower() in names:
                raise ValueError("duplicate header")
            names.add(name.lower())
            secrets.ScopedVault.validate_key(ref)
            refs[name] = f"NEKO_CODEX_HDR_{index}"
        if spec.api_key_secret_name is not None:
            secrets.ScopedVault.validate_key(spec.api_key_secret_name)
        key = "NEKO_CODEX_PROFILE_KEY"
        excluded = list(refs.values()) + ([key] if spec.auth_mode == "api_key" else [])

        def resolve():
            env = {
                var: self.vault.get(spec.header_secret_refs[name])
                if self.vault
                else None
                for name, var in refs.items()
            }
            if spec.auth_mode == "api_key":
                env[key] = (
                    self.vault.get(spec.api_key_secret_name)
                    if self.vault and spec.api_key_secret_name
                    else None
                ) or (
                    credential_env(spec.api_key_env_var)
                    if spec.api_key_env_var
                    else None
                )
            if not all(env.values()):
                raise ValueError("profile credential missing")
            for value in env.values():
                header("value", value)
            secrets.register(
                self.plugin_id + ":profile:" + spec.profile_id, env.values()
            )
            self._materialize(spec.profile_id, files, missing_only=True)
            return env

        data = catalog(spec.model_catalog_path) if spec.model_catalog_path else None
        home = self._home(spec.profile_id)
        files = {}
        models = spec.models
        model_vision = {}

        def q(s):
            return json.dumps(s, ensure_ascii=False)

        lines = ['model_provider = "custom"', "check_for_update_on_startup = false"]
        if spec.default_model:
            lines.append("model = " + q(spec.default_model))
        if data is not None or spec.models:
            raw = data.get("models") if isinstance(data, dict) else data or []
            if not isinstance(raw, list):
                raise ValueError("invalid catalog")
            indexed = {
                m.get("slug") or m.get("id"): m for m in raw if isinstance(m, dict)
            }
            models = models or tuple(
                ModelDescriptor(k)
                for k in indexed
                if k and indexed[k].get("visibility") != "hidden"
            )
            items = []
            for m in models:
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,159}", m.id):
                    raise ValueError("invalid model ID")
                item = dict(
                    slug=m.id,
                    display_name=m.display_name or m.id,
                    shell_type="unified_exec",
                    visibility="list",
                    supported_in_api=True,
                    priority=len(items),
                    base_instructions="You are a helpful assistant.",
                    truncation_policy={"mode": "tokens", "limit": 10000},
                    supports_parallel_tool_calls=False,
                    supports_reasoning_summaries=False,
                    support_verbosity=False,
                    experimental_supported_tools=[],
                    context_window=m.context_window,
                    supported_reasoning_levels=[
                        {"effort": e, "description": e} for e in m.reasoning_efforts
                    ],
                )
                # Retain standard Codex catalog metadata but not another model's identity.
                source = indexed.get(m.id, {})
                item.update({k: v for k, v in source.items() if k in item})
                if modalities := valid_input_modalities(source.get("input_modalities")):
                    item["input_modalities"] = modalities
                    model_vision[m.id] = "image" in modalities
                items.append(item)
            data = {"models": items}
        if data is not None:
            files["models_catalog.json"] = q(data)
            lines.append("model_catalog_json = " + q(str(home / "models_catalog.json")))
        lines += [
            "[analytics]",
            "enabled = false",
            "[feedback]",
            "enabled = false",
            "[shell_environment_policy]",
            "exclude = " + q(excluded),
            "[model_providers.custom]",
            "name = " + q(spec.display_name),
            "base_url = " + q(url),
            "wire_api = " + q(spec.wire_api),
            "requires_openai_auth = false",
            f"request_max_retries = {spec.request_max_retries}",
            f"stream_max_retries = {spec.stream_max_retries}",
        ]
        if spec.auth_mode == "api_key":
            lines.append("env_key = " + q(key))
        for group, fields in [
            ("http_headers", spec.custom_headers),
            ("env_http_headers", refs),
        ]:
            if fields:
                lines.append("[model_providers.custom." + group + "]")
                lines.extend(q(k) + " = " + q(v) for k, v in fields.items())
        # Publish the catalog before the config that references it.
        files["config.toml"] = "\n".join(lines) + "\n"
        self._materialize(spec.profile_id, files)
        return CodexAppServerAdapter(
            profile=CodexProfileRuntimeConfig(
                home,
                spec.profile_id,
                spec.display_name,
                resolve,
                models,
                spec.supports_web_search,
                model_vision=MappingProxyType(model_vision),
            )
        )

    def _remove_directory(self, path):
        self._safe_directory(path.parent)
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(self._safe_directory(path))

    def cleanup_all(self):
        self._remove_directory(
            self.root / "runtime" / "codex_profiles" / self.plugin_id
        )

    async def cleanup_profile(self, profile_id):
        if not PROVIDER_ID_RE.fullmatch(profile_id):
            raise ValueError("invalid profile ID")
        parent = self.root / "runtime" / "codex_profiles" / self.plugin_id
        self._safe_directory(parent.parent)
        if not parent.is_symlink():
            self._remove_directory(parent / profile_id)
        secrets.register(self.plugin_id + ":profile:" + profile_id, ())
