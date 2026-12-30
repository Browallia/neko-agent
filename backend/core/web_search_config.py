"""Portable web-search configuration shared by settings and runtime tools."""

import ipaddress
import os
import re
from dataclasses import dataclass, field, replace
from typing import Literal, get_args
from urllib.parse import urlsplit

from backend.core.config import read_toml_config

SearchMode = Literal["auto", "native", "builtin", "off"]
SearchProvider = Literal["duckduckgo", "searxng", "tavily", "brave"]

DEFAULTS = dict(
    execution_permission_mode="standard",
    intranet_access="",
    intranet_allowlist="",
    web_search_mode="auto",
    web_search_provider="duckduckgo",
    web_search_searxng_base_url="",
    web_search_tavily_api_key="",
    web_search_brave_api_key="",
)


def trusted_hosts(value: str) -> tuple[str, ...]:
    hosts = []
    for item in re.split(r"[,，\s]+", value.strip()):
        if not item:
            continue
        try:
            host = (str(ipaddress.IPv6Address(item[1:-1])) if item.startswith("[") and item.endswith("]")
                    else str(ipaddress.ip_address(item)))
            if "%" in host:
                raise ValueError
        except ValueError:
            host = item.rstrip(".").encode("idna").decode().lower()
            if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                          for part in host.split(".")):
                raise ValueError("请输入完整域名或 IP 地址，不含协议、端口或通配符") from None
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def searxng_url(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or any(char.isspace() or char == "\\" for char in value)
        or url.port == 0
    ):
        raise ValueError("SearXNG base URL 必须是有效的 HTTP(S) 地址")
    return value.rstrip("/")


@dataclass(frozen=True)
class WebSearchConfig:
    mode: str = "auto"
    provider: str = "duckduckgo"
    searxng_base_url: str = ""
    tavily_api_key: str = field(default="", repr=False)
    brave_api_key: str = field(default="", repr=False)

    execution_permission_mode: str = "standard"
    intranet_access: str = "off"
    intranet_allowlist: tuple[str, ...] = ()

    @property
    def full_access(self):
        return self.execution_permission_mode == "full_access"

    def public_review(self):
        """Keep review workers on the managed public-web channel, never raw network or LAN."""
        return replace(self, mode="builtin" if self.mode in ("auto", "builtin") else "off",
                       execution_permission_mode="standard", intranet_access="off", intranet_allowlist=())

    @classmethod
    def parse(cls, settings: dict) -> "WebSearchConfig":
        def string(key: str) -> str:
            value = settings.get(key)
            return value.strip() if isinstance(value, str) else ""

        mode = string("web_search_mode")
        provider = string("web_search_provider")
        full = string("execution_permission_mode") == "full_access"
        access = string("intranet_access") or ("allow_all" if full else "off")
        try:
            hosts = trusted_hosts(string("intranet_allowlist"))
        except ValueError:
            hosts = ()
        return cls(
            execution_permission_mode="full_access" if full else "standard",
            intranet_access=access if access in ("off", "allowlist", "allow_all") else "off",
            intranet_allowlist=hosts,
            mode=mode if mode in get_args(SearchMode) else "auto",
            provider=provider if provider in get_args(SearchProvider) else "duckduckgo",
            searxng_base_url=string("web_search_searxng_base_url"),
            tavily_api_key=string("web_search_tavily_api_key"),
            brave_api_key=string("web_search_brave_api_key"),
        )


def configured_defaults() -> dict:
    table = read_toml_config().get("web_search", {})
    if not isinstance(table, dict):
        table = {}
    fields = {}
    for key, default in DEFAULTS.items():
        candidate = table.get(key.removeprefix("web_search_"), default)
        fields[key] = os.getenv(
            key.upper(), candidate if isinstance(candidate, str) else default
        ).strip()
    parsed = WebSearchConfig.parse(fields)
    return dict(
        fields, web_search_mode=parsed.mode, web_search_provider=parsed.provider
    )


def openai_compat_native_search() -> bool:
    override = os.getenv("WEB_SEARCH_OPENAI_COMPAT_NATIVE")
    if override is not None:
        return override.strip().lower() in ("true", "1")
    table = read_toml_config().get("web_search")
    return isinstance(table, dict) and table.get("openai_compat_native") is True
