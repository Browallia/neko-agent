"""Validation for local Neko plugin packages."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlsplit

import idna
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from backend.version import VERSION as HOST_VERSION

WEBHOOK_DEFAULT_BODY_BYTES = 2 * 1024 * 1024
WEBHOOK_MAX_BODY_BYTES = 10 * 1024 * 1024
WEBHOOK_DEFAULT_RATE = 60
WEBHOOK_MAX_RATE = 600
MAX_BUNDLED_SKILLS = 4
MAX_BUNDLED_SKILL_BYTES = 16 * 1024
MAX_PLUGIN_VIEWS = 8
MAX_WORKBENCH_UI_BYTES = 512 * 1024
MAX_SANDBOX_WORKBENCH_UI_BYTES = 1024 * 1024
MAX_VIEW_HTML_BYTES = 256 * 1024
MAX_MESSAGE_UI_CARDS = 2
VIEW_MODES = frozenset({"declarative", "sandbox_html"})
VIEW_SURFACES = frozenset(
    {"chat_card", "briefing_card", "briefing_drawer", "plugin_preview"}
)
WEBHOOK_RESERVED_HANDLERS = {
    "on_load",
    "on_unload",
    "on_config_changed",
    "invoke_tool",
    "validate_config",
    "get_status_panel",
    "build_briefing_section",
    "collect_digest",
    "render_view",
}
PROCESS_BINARY = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
PLUGIN_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,47}")
ENTRY = re.compile(r"[a-zA-Z_]\w*:[a-zA-Z_]\w*", re.ASCII)
NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
SKILL_SLUG = re.compile(r"[A-Za-z0-9_-]{1,64}")
EVENT = re.compile(r"[a-z][a-z0-9_]*\.(?:[a-z][a-z0-9_]*|\*)")
RESERVED_EVENT_NAMESPACES = frozenset(
    {
        "approval",
        "subtask",
        "decision",
        "todo",
        "echo",
        "dreaming",
        "briefing",
        "host",
        "system",
        "plugin",
        "security",
        "auth",
        "runtime",
        "channel",
    }
)


def plugin_event_namespace(plugin_id: str) -> str:
    """Derive the canonical event namespace owned by a plugin ID."""
    slug = plugin_id.removeprefix("neko-plugin-").replace("-", "_").lower()
    return slug


def validate_publish_pattern(plugin_id: str, pattern: str) -> bool:
    """Allow plugins to publish only within their own non-reserved namespace."""
    if not isinstance(pattern, str) or not EVENT.fullmatch(pattern):
        return False
    namespace = pattern.split(".", 1)[0]
    if namespace in RESERVED_EVENT_NAMESPACES:
        return False
    return namespace == plugin_event_namespace(plugin_id)
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)

EMPTY_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


OUTBOUND_PREFIX = "network:outbound:"
NETWORK_TIERS = frozenset({"network:loopback", "network:private"})
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def canonical_dns_name(value: str) -> str:
    host = (value.lower() if value.isascii() else idna.encode(value, uts46=True).decode("ascii"))
    host = host.removesuffix(".")
    if len(host) > 253 or not all(DNS_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("无效的网络域名")
    return host


def outbound_pattern(permission: str) -> str | None:
    if permission == "network:outbound":
        return "*"
    if not permission.startswith(OUTBOUND_PREFIX):
        return None
    target = permission.removeprefix(OUTBOUND_PREFIX)
    if target == "*":
        return target
    wildcard = target.startswith("*.")
    try:
        host = canonical_dns_name(target.removeprefix("*."))
    except ValueError:
        return None
    if wildcard and "." not in host:
        return None
    return "*." + host if wildcard else host


def version_key(value):
    match = SEMVER.fullmatch(value) if isinstance(value, str) else None
    require(match is not None, "版本必须使用 SemVer")
    pre = (match[4] or "").split(".") if match[4] else []
    require(
        not any(part.isdigit() and len(part) > 1 and part[0] == "0" for part in pre),
        "SemVer 预发布数字禁止前导零",
    )
    order = tuple((0, int(part)) if part.isdigit() else (1, part) for part in pre)
    return (*map(int, match.groups()[:3]), not pre, order)


def require(condition, error):
    if not condition:
        raise ValueError(error)


def safe_doc_path(path):
    return (
        isinstance(path, str)
        and 0 < len(path) <= 512
        and not re.search(r"[\\:?#\x00-\x1f\x7f-\x9f]|%[0-9a-f]{2}", path, re.IGNORECASE)
        and all(part and not part.startswith(".") for part in path.split("/"))
    )


def markdown_path(path):
    return (
        safe_doc_path(path)
        and path.lower().endswith(".md")
        and (path == "README.md" or path.startswith(("docs/", "templates/")))
    )


def skill_path(path):
    return (
        safe_doc_path(path)
        and path.startswith("skills/")
        and path.lower().endswith(".md")
        and "/" not in path.removeprefix("skills/")
    )


def workbench_asset_path(path, suffix):
    return (
        safe_doc_path(path)
        and path.startswith("ui/")
        and path.lower().endswith(suffix)
        and len(path) > len("ui/") + len(suffix)
    )


def normalize_bundled_skill(entry):
    if isinstance(entry, str):
        path = entry
        slug = Path(path).stem if skill_path(path) else ""
        return {"slug": slug, "path": path, "priority": 50, "match_config": {}}
    if isinstance(entry, dict):
        path = entry.get("path")
        slug = entry.get("slug")
        if slug is None and isinstance(path, str) and skill_path(path):
            slug = Path(path).stem
        return {
            "slug": slug,
            "path": path,
            "priority": entry.get("priority", 50),
            "match_config": entry.get("match_config", {}),
        }
    return None


def validate_bundled_skills(entries, capabilities, fields, package=None):
    require(isinstance(entries, list), "无效的 bundled_skills 声明")
    if entries:
        require("skills" in capabilities, "无效的 bundled_skills 声明")
    require(len(entries) <= MAX_BUNDLED_SKILLS, "插件内置 Skill 数量超限")
    seen_slugs = set()
    seen_paths = set()
    for raw in entries:
        if isinstance(raw, dict):
            require(
                raw.keys() <= {"slug", "path", "priority", "match_config"},
                "无效的 bundled_skills 字段",
            )
            require("path" in raw, "bundled_skills 缺少 path")
        else:
            require(isinstance(raw, str), "无效的 bundled_skills 声明")
        item = normalize_bundled_skill(raw)
        require(item is not None, "无效的 bundled_skills 声明")
        path = item["path"]
        slug = item["slug"]
        priority = item["priority"]
        require(skill_path(path), "Skill 路径必须位于 skills/*.md 且禁止路径穿越")
        require(
            isinstance(slug, str) and SKILL_SLUG.fullmatch(slug),
            "无效的插件 Skill 标识",
        )
        require(
            type(priority) is int and 0 <= priority <= 100,
            "Skill 优先级必须为 0–100 的整数",
        )
        validate_match(item["match_config"], fields, strict=True)
        require(slug not in seen_slugs, "插件内置 Skill 标识重复")
        require(path not in seen_paths, "插件内置 Skill 路径重复")
        seen_slugs.add(slug)
        seen_paths.add(path)
        if package is not None:
            file_path = package / path
            require(
                file_path.is_file() and not file_path.is_symlink(),
                f"缺少声明的插件 Skill 文件：{path}",
            )
            require(
                file_path.stat().st_size <= MAX_BUNDLED_SKILL_BYTES,
                f"插件 Skill 文件过大：{path}",
            )


PERIOD_FIELDS = {
    "enabled_by_default", "title", "icon", "supports_history", "priority",
    "target_offset_days",
}
DIGEST_SCOPES = ("daily", "weekly", "dreaming")
DIGEST_SENSITIVITIES = ("normal", "personal", "sensitive")


def validate_period_fields(spec):
    for field in ("enabled_by_default", "supports_history"):
        if field in spec:
            require(type(spec[field]) is bool, f"{field} 必须为布尔值")
    for field, limit, label in (("title", 80, "标题"), ("icon", 40, "图标")):
        if field in spec:
            require(
                isinstance(spec[field], str) and 0 < len(spec[field].strip()) <= limit,
                f"无效的简报{label}",
            )
    if "priority" in spec:
        require(type(spec["priority"]) is int and 0 <= spec["priority"] <= 100,
                "简报优先级必须为 0–100 的整数")
    if "target_offset_days" in spec:
        offset = spec["target_offset_days"]
        require(type(offset) is int and -30 <= offset <= 0,
                "target_offset_days 必须为 -30 至 0 的整数")


def validate_digest(spec, capabilities):
    require("digest" in capabilities, "声明 digest 配置需要 digest 能力")
    require(isinstance(spec, dict) and spec.keys() <= {"domain", "scopes"},
            "无效的 digest 声明")
    require(isinstance(spec.get("domain", "general"), str)
            and NAME.fullmatch(spec.get("domain", "general")), "无效的 digest.domain")
    scopes = spec.get("scopes")
    require(isinstance(scopes, dict) and scopes and scopes.keys() <= set(DIGEST_SCOPES),
            "无效的 digest.scopes 声明")
    for scope, period in scopes.items():
        allowed = PERIOD_FIELDS | {"sensitivity", "max_fact_chars"}
        if scope != "daily":
            allowed -= {"target_offset_days"}
        require(isinstance(period, dict) and period.keys() <= allowed,
                f"无效的 digest.scopes.{scope} 声明")
        validate_period_fields(period)
        if scope == "dreaming":
            require({"sensitivity", "enabled_by_default"} <= period.keys(),
                    "dreaming 必须显式声明 sensitivity 和 enabled_by_default")
        sensitivity = period.get("sensitivity", "normal")
        require(sensitivity in DIGEST_SENSITIVITIES, "无效的 digest sensitivity")
        require(sensitivity != "sensitive" or period.get("enabled_by_default") is False,
                "sensitive 摘要必须声明 enabled_by_default=false")
        limit = period.get("max_fact_chars", 320)
        require(type(limit) is int and 0 <= limit <= 320, "max_fact_chars 必须为 0–320 的整数")


def digest_scope_config(manifest, scope, *, legacy_fallback=True):
    """Read a scope without changing the raw package manifest or its fingerprint."""
    spec = manifest.get("digest", {})
    if "digest" in manifest.get("capabilities", []) and scope in spec.get("scopes", {}):
        period = spec["scopes"][scope]
        return {
            "domain": spec.get("domain", "general"),
            "enabled_by_default": scope != "dreaming",
            "title": manifest.get("name", ""),
            "icon": "",
            "supports_history": True,
            "priority": 50,
            "sensitivity": "normal",
            "max_fact_chars": 320,
            **({"target_offset_days": -1} if scope == "daily" else {}),
            **period,
        }
    if legacy_fallback and (period := briefing_period_config(manifest, scope)):
        return {**period, "domain": "general", "sensitivity": "normal", "max_fact_chars": 0}
    return None


def workspace_nav_spec(manifest, slot):
    default = "sandbox_iframe" if manifest.get("schema_version") == "2.0" else "trusted_esm"
    return {**slot, "isolation": slot.get("isolation", default)}


def workbench_asset_limit(isolation):
    if isolation == "sandbox_iframe":
        return MAX_SANDBOX_WORKBENCH_UI_BYTES
    return MAX_WORKBENCH_UI_BYTES


def validate_briefing(spec, capabilities, *, legacy=True):
    if spec is None:
        return
    require("briefing" in capabilities, "声明 briefing 配置需要 briefing 能力")
    require(isinstance(spec, dict), "无效的 briefing 声明")
    allowed_top = {
        "daily",
        "weekly",
        "supports_daily",
        "supports_weekly",
        "target_offset_days",
        "title",
        "icon",
        "priority",
        "supports_history",
        "enabled_by_default",
    }
    if not legacy:
        allowed_top -= {"supports_daily", "supports_weekly"}
    require(spec.keys() <= allowed_top, "briefing 包含未知字段或旧别名")

    if "supports_daily" in spec:
        require(type(spec["supports_daily"]) is bool, "supports_daily 必须为布尔值")
    if "supports_weekly" in spec:
        require(type(spec["supports_weekly"]) is bool, "supports_weekly 必须为布尔值")
    validate_period_fields(spec)
    for scope in ("daily", "weekly"):
        if scope in spec:
            period = spec[scope]
            require(isinstance(period, dict), "无效的简报周期声明")
            allowed = PERIOD_FIELDS if scope == "daily" else PERIOD_FIELDS - {"target_offset_days"}
            require(period.keys() <= allowed, "简报周期配置包含未知字段")
            validate_period_fields(period)
    has_daily = "daily" in spec or spec.get("supports_daily") is True
    has_weekly = "weekly" in spec or spec.get("supports_weekly") is True
    require(has_daily or has_weekly, "briefing 必须声明 daily 或 weekly 支持")


def briefing_period_config(manifest, period_type):
    if "briefing" not in manifest.get("capabilities", []):
        return None
    spec = manifest.get("briefing")
    if not isinstance(spec, dict):
        return None
    if period_type == "daily":
        if "daily" in spec:
            period = spec["daily"]
        elif spec.get("supports_daily") is True:
            period = spec
        else:
            return None
        return {
            "enabled_by_default": period.get(
                "enabled_by_default", spec.get("enabled_by_default", True)
            ),
            "title": period.get("title") or spec.get("title") or manifest.get("name", ""),
            "icon": period.get("icon") or spec.get("icon") or "",
            "target_offset_days": period.get(
                "target_offset_days", spec.get("target_offset_days", -1)
            ),
            "supports_history": period.get(
                "supports_history", spec.get("supports_history", True)
            ),
            "priority": period.get("priority", spec.get("priority", 50)),
        }
    if period_type == "weekly":
        if "weekly" in spec:
            period = spec["weekly"]
        elif spec.get("supports_weekly") is True:
            period = spec
        else:
            return None
        return {
            "enabled_by_default": period.get(
                "enabled_by_default", spec.get("enabled_by_default", True)
            ),
            "title": period.get("title") or spec.get("title") or manifest.get("name", ""),
            "icon": period.get("icon") or spec.get("icon") or "",
            "supports_history": period.get(
                "supports_history", spec.get("supports_history", True)
            ),
            "priority": period.get("priority", spec.get("priority", 50)),
        }
    return None


def normalize_view_spec(raw: dict) -> dict:
    """Normalize a manifest view entry into a canonical host descriptor."""
    mode = raw.get("mode") or raw.get("renderer") or "declarative"
    raw_quick = raw.get("quick_entry", False)
    default_params = raw.get("default_params")
    quick_label = raw.get("quick_entry_label") or raw.get("title") or raw.get("id", "")
    quick_icon = raw.get("icon") or ""
    if isinstance(raw_quick, dict):
        quick_enabled = bool(raw_quick.get("enabled", True))
        if isinstance(raw_quick.get("label"), str) and raw_quick["label"].strip():
            quick_label = raw_quick["label"].strip()
        if isinstance(raw_quick.get("icon"), str) and raw_quick["icon"].strip():
            quick_icon = raw_quick["icon"].strip()
        if default_params is None and isinstance(raw_quick.get("default_params"), dict):
            default_params = dict(raw_quick["default_params"])
    else:
        quick_enabled = bool(raw_quick)
    params_schema = raw.get("params_schema")
    if params_schema is None:
        params_schema = raw.get("parameters")
    if params_schema is None:
        params_schema = EMPTY_SCHEMA
    surfaces = raw.get("surfaces")
    if not isinstance(surfaces, list) or not surfaces:
        surfaces = ["chat_card", "briefing_drawer", "plugin_preview"]
    return {
        "id": raw["id"],
        "title": raw["title"].strip(),
        "description": (raw.get("description") or "").strip(),
        "mode": mode,
        "quick_entry": quick_enabled,
        "quick_entry_label": quick_label,
        "icon": quick_icon,
        "default_live_render": bool(raw.get("default_live_render", True)),
        "enabled_by_default": bool(raw.get("enabled_by_default", True)),
        "default_params": dict(default_params) if isinstance(default_params, dict) else {},
        "params_schema": params_schema,
        "surfaces": list(surfaces),
    }


def validate_views(views, capabilities, *, legacy=True):
    if views or "views" in capabilities:
        require(
            isinstance(views, list) and "views" in capabilities,
            "声明 views 必须同时启用 views 能力",
        )
    if not views:
        return
    require(len(views) <= MAX_PLUGIN_VIEWS, "插件视图声明数量超限")
    allowed_fields = {
        "id",
        "title",
        "description",
        "mode",
        "renderer",
        "quick_entry",
        "quick_entry_label",
        "icon",
        "default_live_render",
        "enabled_by_default",
        "default_params",
        "params_schema",
        "parameters",
        "surfaces",
    }
    if not legacy:
        allowed_fields -= {"renderer", "parameters"}
    seen_ids = set()
    for raw in views:
        require(isinstance(raw, dict), "无效的视图声明")
        require(raw.keys() <= allowed_fields, "视图声明包含未知字段")
        view_id = raw.get("id")
        require(
            isinstance(view_id, str)
            and NAME.fullmatch(view_id)
            and view_id not in seen_ids,
            "视图 ID 无效或重复",
        )
        title = raw.get("title")
        require(
            isinstance(title, str) and 0 < len(title.strip()) <= 80,
            "视图标题无效",
        )
        if "description" in raw:
            require(
                isinstance(raw["description"], str) and len(raw["description"]) <= 240,
                "视图描述无效",
            )
        require(
            not ({"mode", "renderer"} <= raw.keys() and raw["mode"] != raw["renderer"]),
            "视图 mode 与 renderer 冲突",
        )
        mode = raw.get("mode", raw.get("renderer", "declarative"))
        require(mode in VIEW_MODES, "视图模式必须为 declarative 或 sandbox_html")
        if "default_live_render" in raw:
            require(
                type(raw["default_live_render"]) is bool,
                "default_live_render 必须为布尔值",
            )
        if "enabled_by_default" in raw:
            require(
                type(raw["enabled_by_default"]) is bool,
                "enabled_by_default 必须为布尔值",
            )
        if "quick_entry_label" in raw:
            require(
                isinstance(raw["quick_entry_label"], str)
                and 0 < len(raw["quick_entry_label"].strip()) <= 40,
                "quick_entry_label 无效",
            )
        if "icon" in raw:
            require(
                isinstance(raw["icon"], str) and len(raw["icon"].strip()) <= 40,
                "视图图标名称无效",
            )
        if "quick_entry" in raw:
            qe = raw["quick_entry"]
            if isinstance(qe, dict):
                require(
                    qe.keys() <= {"enabled", "label", "icon", "default_params"},
                    "quick_entry 包含未知字段",
                )
                if "enabled" in qe:
                    require(type(qe["enabled"]) is bool, "quick_entry.enabled 必须为布尔值")
                if "label" in qe:
                    require(
                        isinstance(qe["label"], str) and 0 < len(qe["label"].strip()) <= 40,
                        "quick_entry.label 无效",
                    )
                if "icon" in qe:
                    require(
                        isinstance(qe["icon"], str) and len(qe["icon"].strip()) <= 40,
                        "quick_entry.icon 无效",
                    )
                if "default_params" in qe:
                    require(
                        isinstance(qe["default_params"], dict),
                        "quick_entry.default_params 必须为对象",
                    )
            else:
                require(type(qe) is bool, "quick_entry 必须为布尔值或配置对象")
        if "surfaces" in raw:
            surfaces = raw["surfaces"]
            require(
                isinstance(surfaces, list)
                and bool(surfaces)
                and all(isinstance(s, str) and s in VIEW_SURFACES for s in surfaces)
                and len(surfaces) == len(set(surfaces)),
                "视图 surfaces 声明无效",
            )
        require(
            not ({"params_schema", "parameters"} <= raw.keys()),
            "视图不可同时声明 params_schema 与 parameters",
        )
        schema = raw.get("params_schema", raw.get("parameters", EMPTY_SCHEMA))
        validate_schema(schema)
        default_params = raw.get("default_params")
        if default_params is None and isinstance(raw.get("quick_entry"), dict):
            default_params = raw["quick_entry"].get("default_params")
        if default_params is not None:
            require(isinstance(default_params, dict), "default_params 必须为对象")
            require(
                Draft202012Validator(schema).is_valid(default_params),
                "default_params 不符合 params_schema",
            )
        seen_ids.add(view_id)


def https_url(url):
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or not url.startswith("https://")
        or re.search(r"[\\\s\x00-\x1f\x7f-\x9f]", url)
    ):
        return False
    try:
        parts = urlsplit(url)
        return bool(
            parts.hostname
            and "%" not in parts.netloc
            and parts.username is None
            and parts.password is None
            and (parts.port is None or parts.port > 0)
        )
    except ValueError:
        return False


def validate_match(condition, fields, *, strict=False):
    require(
        isinstance(condition, dict)
        and all(
            key in fields
            and (
                not strict
                or (isinstance(fields[key], dict) and not fields[key].get("x-secret"))
            )
            and isinstance(values, list)
            and values
            and all(
                type(value) in (str, bool, int, float)
                and (not strict or Draft202012Validator(fields[key]).is_valid(value))
                for value in values
            )
            for key, values in condition.items()
        ),
        "无效的配置匹配条件",
    )


def matches_config(condition, config):
    for key, choices in condition.items():
        value = config.get(key)
        if not any(
            value == choice and isinstance(value, bool) == isinstance(choice, bool)
            for choice in choices
        ):
            return False
    return True


def validate_docs(docs, fields):
    def label(value):
        return isinstance(value, str) and 0 < len(value.strip()) <= 160

    require(
        isinstance(docs, dict)
        and docs.keys() <= {"entry", "title", "topics", "quick_links"}
        and markdown_path(docs.get("entry"))
        and label(docs.get("title", "图文配置教程")),
        "无效的插件文档入口",
    )
    topics = docs.get("topics", [])
    links = docs.get("quick_links", [])
    require(isinstance(topics, list) and len(topics) <= 12, "无效的文档主题列表")
    require(isinstance(links, list) and len(links) <= 8, "无效的文档快捷链接列表")
    ids = set()
    for topic in topics:
        require(
            isinstance(topic, dict)
            and topic.keys() <= {"id", "title", "path", "match_config"}
            and isinstance(topic.get("id"), str)
            and NAME.fullmatch(topic["id"])
            and topic["id"] not in ids
            and label(topic.get("title"))
            and markdown_path(topic.get("path")),
            "无效的插件文档主题",
        )
        validate_match(topic.get("match_config", {}), fields, strict=True)
        ids.add(topic["id"])
    for link in links:
        require(
            isinstance(link, dict)
            and link.keys() <= {"label", "url", "match_config"}
            and label(link.get("label"))
            and https_url(link.get("url")),
            "无效的插件文档快捷链接",
        )
        validate_match(link.get("match_config", {}), fields, strict=True)


def validate_schema(schema, *, config=False):
    require(
        isinstance(schema, dict) and schema.get("type") == "object",
        "Schema 必须声明 object",
    )

    # MVP accepts a self-contained schema. Ref resolution must never perform I/O.
    def check_refs(node):
        if isinstance(node, dict):
            require(
                not (node.keys() & {"$ref", "$dynamicRef", "$recursiveRef"}),
                "Schema 禁止引用",
            )
            for item in node.values():
                check_refs(item)
        elif isinstance(node, list):
            for item in node:
                check_refs(item)

    check_refs(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError("无效的 JSON Schema") from None
    fields = schema.get("properties", {})
    require(set(schema.get("required", [])) <= fields.keys(), "Schema 必填字段未声明")
    if config:
        for field, spec in fields.items():
            require(
                NAME.fullmatch(field)
                and not field.endswith("_configured")
                and isinstance(spec, dict)
                and spec.get("type")
                in ("string", "array", "integer", "number", "boolean"),
                "无效的配置字段",
            )
            if spec.get("x-secret"):
                require(
                    spec.get("x-secret") is True
                    and spec["type"] == "string"
                    and "default" not in spec
                    and "enum" not in spec
                    and "const" not in spec,
                    "Secret 字段必须是无预设值的字符串",
                )
            validate_match(spec.get("x-visible-when", {}), fields)
            if "x-required-when" in spec:
                require(spec["x-required-when"], "条件必填必须声明匹配条件")
                validate_match(spec["x-required-when"], fields, strict=True)
            if spec.get("x-widget") == "segmented":
                require(
                    spec.get("enum")
                    and all(
                        type(option) in (str, bool, int, float)
                        for option in spec["enum"]
                    ),
                    "分段控件必须声明标量选项",
                )
            labels = spec.get("x-enum-labels", {})
            require(
                type(spec.get("x-collapsed", False)) is bool
                and spec.get("x-tier", "primary") in ("primary", "advanced")
                and isinstance(labels, dict)
                and all(
                    key in spec.get("enum", []) and isinstance(label, str)
                    for key, label in labels.items()
                ),
                "无效的配置界面声明",
            )
            if "default" in spec:
                require(
                    Draft202012Validator(spec).is_valid(spec["default"]),
                    "配置默认值无效",
                )


def validate_webhooks(webhooks, capabilities, permissions, fields):
    if webhooks or "webhooks" in capabilities or "http:webhook" in permissions:
        require(
            webhooks
            and "webhooks" in capabilities
            and {"secrets:own", "http:webhook"} <= set(permissions),
            "Webhook 必须同时声明端点、能力和权限",
        )
    endpoints = set()
    required = {"endpoint", "methods", "auth", "handler"}
    allowed = required | {"max_body_bytes", "rate_limit_per_min"}
    for webhook in webhooks:
        require(required <= webhook.keys() <= allowed, "Webhook 字段缺失或未知")
        endpoint, handler = webhook["endpoint"], webhook["handler"]
        require(
            isinstance(endpoint, str)
            and NAME.fullmatch(endpoint)
            and endpoint not in endpoints
            and webhook["methods"] == ["POST"]
            and isinstance(handler, str)
            and NAME.fullmatch(handler)
            and handler not in WEBHOOK_RESERVED_HANDLERS,
            "Webhook 端点、方法或处理器无效",
        )
        auth = webhook["auth"]
        require(
            isinstance(auth, dict)
            and auth.keys() == {"type", "secret_field"}
            and auth["type"] == "bearer_secret"
            and isinstance(auth["secret_field"], str)
            and fields.get(auth["secret_field"], {}).get("x-secret") is True,
            "Webhook 必须使用声明的 Secret 字段鉴权",
        )
        size = webhook.get("max_body_bytes", WEBHOOK_DEFAULT_BODY_BYTES)
        rate = webhook.get("rate_limit_per_min", WEBHOOK_DEFAULT_RATE)
        require(
            type(size) is int
            and 1 <= size <= WEBHOOK_MAX_BODY_BYTES
            and type(rate) is int
            and 1 <= rate <= WEBHOOK_MAX_RATE,
            "Webhook 请求体或限流上限无效",
        )
        endpoints.add(endpoint)


AUX_HINTS = {"aux_priority", "aux_timeout_sec", "cost_class", "latency_class"}


def valid_auxiliary(spec):
    timeout = spec.get("aux_timeout_sec", 10)
    return (type(spec.get("supports_auxiliary", False)) is bool
            and type(spec.get("aux_priority", 0)) is int
            and type(timeout) in (float, int) and 0 < timeout <= 120
            and all(isinstance(spec.get(k, ""), str) and len(spec.get(k, "")) <= 32
                    for k in ("cost_class", "latency_class")))


def load_manifest(package: Path):
    path = package / "plugin.json"
    require(
        not package.is_symlink() and path.is_file() and not path.is_symlink(),
        "缺少有效插件清单",
    )
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError):
        raise ValueError("无法解析 plugin.json") from None
    require(isinstance(manifest, dict), "清单必须是对象")
    base = {
        "schema_version",
        "id",
        "name",
        "version",
        "description",
        "author",
        "license",
        "min_pa_version",
        "runtime",
        "capabilities",
        "permissions",
    }
    extra = {
        "runtime_providers",
        "repository",
        "config_schema",
        "channels",
        "hooks",
        "tools",
        "ui_slots",
        "webhooks",
        "bundled_skills",
        "briefing",
        "digest",
        "views",
        "i18n",
        "docs",
    }
    schema_version = manifest.get("schema_version")
    require(schema_version in ("1.0", "2.0"), "不支持的清单版本")
    legacy = schema_version == "1.0"
    if not legacy:
        extra = (extra - {"i18n"}) | {"optional_capabilities", "event_labels"}
        require(not {"digest", "briefing"} <= manifest.keys(), "digest 与 briefing 不可混写")
    runtime = manifest.get("runtime")
    static_theme = isinstance(runtime, dict) and runtime.get("type") == "static_theme"
    if static_theme:
        extra = {"theme", "repository"}
    require(base <= manifest.keys() <= base | extra, "清单字段缺失或未知")
    require(
        isinstance(manifest["id"], str)
        and PLUGIN_ID.fullmatch(manifest["id"])
        and package.name == manifest["id"],
        "插件 ID 无效或与目录名不一致",
    )
    for field in ("name", "description", "license"):
        value = manifest[field]
        require(
            isinstance(value, str) and 0 < len(value.strip()) <= 160, f"无效的 {field}"
        )
    require(
        isinstance(manifest["author"], dict)
        and isinstance(manifest["author"].get("name"), str)
        and manifest["author"]["name"].strip(),
        "缺少插件作者",
    )
    version_key(manifest["version"])
    min_version = version_key(manifest["min_pa_version"])
    require(min_version <= version_key(HOST_VERSION), "宿主版本过低")
    supports_digest = min_version >= version_key("1.4.0")
    if not legacy or "digest" in manifest:
        require(supports_digest, "Manifest 2.0 / digest 要求 min_pa_version 至少为 1.4.0")
    if static_theme:
        from .theme_validator import normalize_theme

        require(not legacy and runtime == {"type": "static_theme"}, "静态主题须为 Manifest 2.0 且禁止声明入口")
        require(manifest["capabilities"] == ["theme"] and manifest["permissions"] == [],
                "静态主题仅允许 theme 能力及空权限")
        if "repository" in manifest:
            require(isinstance(manifest["repository"], str) and re.fullmatch(r"https://[^\s]+", manifest["repository"]),
                    "无效的仓库 URL")
        palettes = normalize_theme(manifest.get("theme"))
        require(
            not any("styles" in palette for palette in palettes.values())
            or min_version >= version_key("1.5.0"),
            "包内 CSS 要求 min_pa_version 至少为 1.5.0",
        )
        return manifest
    require(
        isinstance(runtime, dict) and runtime.get("type") in ("python_inproc", "python_process"),
        "invalid Python runtime",
    )
    entry = runtime.get("entry", "")
    require(isinstance(entry, str) and ENTRY.fullmatch(entry), "无效的 Python 入口")
    concurrency = runtime.get("max_concurrency", 4)
    require(type(concurrency) is int and 1 <= concurrency <= 16, "invalid max_concurrency")
    timeout = runtime.get("timeout_sec", 15)
    require(
        type(timeout) in (int, float) and 1 <= timeout <= 120, "插件超时须为 1–120 秒"
    )
    capabilities, permissions = manifest["capabilities"], manifest["permissions"]
    for values in (capabilities, permissions):
        require(
            isinstance(values, list)
            and all(isinstance(v, str) for v in values)
            and len(values) == len(set(values)),
            "无效或重复的能力/权限声明",
        )
    extensions = {
        "channels": "channel",
        "hooks": "hooks",
        "tools": "tools",
        "ui_slots": "ui_slots",
        "webhooks": "webhooks",
        "bundled_skills": "skills",
        "views": "views",
    }
    known_capabilities = set(extensions.values()) | {
        "service", "briefing", "digest", "runtime_provider", "api", "attention",
    }
    require(set(capabilities) <= known_capabilities, "未知的插件能力")
    if runtime["type"] == "python_process":
        require(set(capabilities) <= {"tools", "hooks", "runtime_provider", "ui_slots"},
                "unsupported process RPC capability")
    optional = manifest.get("optional_capabilities", [])
    require(isinstance(optional, list) and all(isinstance(cap, str) for cap in optional)
            and len(set(optional)) == len(optional) and set(optional) <= known_capabilities
            and not set(optional).intersection(capabilities), "无效的 optional_capabilities 声明")
    for field, capability in extensions.items():
        if field == "bundled_skills":
            continue
        values = manifest.get(field, [])
        require(
            isinstance(values, list)
            and all(isinstance(v, dict) for v in values)
            and (not values or capability in capabilities),
            f"无效的 {field} 声明",
        )
    if (
        {"api", "attention"}.intersection(capabilities)
        or {"runtime:invoke", "attention:publish"}.intersection(permissions)
        or any(slot.get("slot") == "workspace.nav" for slot in manifest.get("ui_slots", []))
    ):
        require(version_key(manifest["min_pa_version"]) >= version_key("1.2.0"),
                "工作台与宿主调用契约要求 min_pa_version 至少为 1.2.0")
    require(("attention" in capabilities) == ("attention:publish" in permissions),
            "attention 能力与 attention:publish 权限必须同时声明")
    if (
        "runtime_provider" in capabilities
        or "runtime_providers" in manifest
        or {"runtime:provider", "runtime:codex_profile"}.intersection(permissions)
    ):
        require(not {"process:spawn:codex", "process:spawn:codex.exe"}.intersection(permissions),
                "Codex runtime profiles must use the host-managed adapter")
        spec = manifest.get("runtime_providers", {})
        require("runtime_provider" in capabilities and "runtime:provider" in permissions
                and version_key(manifest["min_pa_version"]) >= version_key("1.1.0"),
                "runtime_provider requires runtime:provider and host 1.1.0")
        require(isinstance(spec, dict) and valid_auxiliary(spec)
                and spec.keys() <= AUX_HINTS | {"mode", "max_instances", "supports_codex_profile", "supports_auxiliary"}
                and spec.get("mode", "dynamic") in ("static", "dynamic")
                and type(spec.get("max_instances", 16)) is int and 1 <= spec.get("max_instances", 16) <= 32
                and type(spec.get("supports_codex_profile", False)) is bool
                and (not spec.get("supports_codex_profile") or "runtime:codex_profile" in permissions),
                "invalid runtime_providers declaration")
    patterns = []
    for permission in permissions:
        if permission in NETWORK_TIERS or permission.startswith(OUTBOUND_PREFIX + "*."):
            require(version_key(manifest["min_pa_version"]) >= version_key("1.3.0"),
                    "新的网络权限要求 min_pa_version 至少为 1.3.0")
            require(permission in NETWORK_TIERS or outbound_pattern(permission) is not None,
                    "无效的网络目标通配符")
        elif permission.startswith("events:subscribe:"):
            pattern = permission.removeprefix("events:subscribe:")
            require(EVENT.fullmatch(pattern), "无效的事件权限")
            patterns.append(pattern)
        elif permission.startswith("events:publish:"):
            require(
                version_key(manifest["min_pa_version"]) >= version_key("1.5.0"),
                "events:publish 权限要求 min_pa_version 至少为 1.5.0",
            )
            pattern = permission.removeprefix("events:publish:")
            require(
                validate_publish_pattern(manifest["id"], pattern),
                "插件仅可在自身非保留命名空间内发布事件",
            )
        else:
            require(
                permission
                in {
                    "network:outbound",
                    "secrets:own",
                    "storage:own",
                    "runtime:provider",
                    "runtime:codex_profile",
                    "host:info",
                    "http:webhook",
                    "runtime:invoke",
                    "runtime:owner",
                    "runtime:repository",
                    "runtime:codex_history",
                    "attention:publish",
                    "continuation:signal",
                }
                or (
                    "service" in capabilities
                    and permission.startswith("process:spawn:")
                    and PROCESS_BINARY.fullmatch(
                        permission.removeprefix("process:spawn:")
                    )
                )
                or re.fullmatch(r"network:outbound:(?:\*|[A-Za-z0-9.-]+)", permission)
                or (version_key(manifest["min_pa_version"]) >= version_key("1.3.0")
                    and outbound_pattern(permission) is not None),
                "当前宿主不支持所声明的权限",
            )
    if "repository" in manifest:
        require(
            isinstance(manifest["repository"], str)
            and re.fullmatch(r"https://[^\s]+", manifest["repository"]),
            "无效的仓库 URL",
        )
    schema = manifest.get("config_schema", EMPTY_SCHEMA)
    validate_schema(schema, config=True)
    fields = schema.get("properties", {})
    if "docs" in manifest:
        validate_docs(manifest["docs"], fields)
    if "bundled_skills" in manifest:
        validate_bundled_skills(
            manifest["bundled_skills"], capabilities, fields, package=package
        )
    if "briefing" in manifest:
        validate_briefing(manifest["briefing"], capabilities, legacy=legacy)
    elif "briefing" in capabilities:
        raise ValueError("声明 briefing 能力必须提供 briefing 配置")
    if "digest" in manifest or "digest" in capabilities:
        validate_digest(manifest.get("digest"), capabilities)
    if "views" in manifest:
        validate_views(manifest["views"], capabilities, legacy=legacy)
    elif "views" in capabilities:
        raise ValueError("声明 views 能力必须提供 views 配置")
    require(
        not any(s.get("x-secret") for s in schema.get("properties", {}).values())
        or "secrets:own" in permissions,
        "缺少 Secret 权限",
    )
    validate_webhooks(
        manifest.get("webhooks", []),
        capabilities,
        permissions,
        schema.get("properties", {}),
    )
    for channel in manifest.get("channels", []):
        require(
            isinstance(channel.get("id"), str)
            and NAME.fullmatch(channel["id"])
            and isinstance(channel.get("name"), str)
            and type(channel.get("supports_test", False)) is bool,
            "无效的通道声明",
        )
    require(
        len({c["id"] for c in manifest.get("channels", [])})
        == len(manifest.get("channels", [])),
        "通道 ID 重复",
    )
    runtime_access = {"runtime:owner", "runtime:repository", "runtime:codex_history"}
    if (runtime_access | {"continuation:signal"}) & set(permissions) or "event_labels" in manifest:
        require(min_version >= version_key("1.7.0"), "会话任务、事件接续和事件名称需要 1.7.0 以上宿主")
    if runtime_access.intersection(permissions):
        require("runtime:invoke" in permissions, "扩展运行权限需要 runtime:invoke")
    labels = manifest.get("event_labels", {})
    require(isinstance(labels, dict) and all(
        isinstance(label, str) and 0 < len(label.strip()) <= 64
        and any(f"events:{kind}:{event}" in permissions for kind in ("subscribe", "publish"))
        for event, label in labels.items()), "事件名称必须对应已声明的事件权限")
    for hook in manifest.get("hooks", []):
        event = hook.get("event")
        require(
            isinstance(event, str)
            and EVENT.fullmatch(event)
            and "*" not in event
            and any(fnmatchcase(event, p) for p in patterns)
            and isinstance(hook.get("handler"), str)
            and NAME.fullmatch(hook["handler"])
            and isinstance(hook.get("filter", {}), dict),
            "无效或未授权的 Hook",
        )
        if "receipt_for" in hook:
            origins = hook["receipt_for"]
            require(version_key(manifest["min_pa_version"]) >= version_key("1.7.0")
                    and isinstance(origins, list) and bool(origins)
                    and all(isinstance(name, str) and "*" not in name
                            and f"events:publish:{name}" in permissions for name in origins),
                    "回执必须对应本插件明确发布的事件，且需要 1.7.0 以上宿主")
    names = set()
    for tool in manifest.get("tools", []):
        name = tool.get("name")
        if isinstance(name, str):
            require(
                len(f"plugin__{manifest['id']}__{name}") <= 64,
                "插件工具全名最多 64 字符",
            )
        require(
            isinstance(name, str)
            and NAME.fullmatch(name)
            and name not in names
            and isinstance(tool.get("description"), str)
            and tool["description"].strip()
            and tool.get("risk_level") in ("L0", "L1", "L2")
            and tool.get("scope", "main") in ("main", "owner")
            and tool.get("exposure") == "secondary",
            "无效的二级工具声明",
        )
        require(
            type(tool.get("uses_network", False)) is bool
            and tool.get("side_effect", "none") in ("none", "write", "external_write"),
            "无效的工具副作用声明",
        )
        require(tool.get("output_policy", "compact") in ("exact", "compact", "passthrough"),
                "无效的工具输出规则")
        validate_schema(tool.get("parameters"))
        if "owner_binding" in tool or tool.get("scope") == "owner":
            binding = tool.get("owner_binding")
            properties = tool["parameters"].get("properties", {})
            require("runtime:owner" in permissions and isinstance(binding, dict)
                    and binding.keys() <= {"id", "omit"} and isinstance(binding.get("id"), str)
                    and properties.get(binding["id"], {}).get("type") == "string"
                    and isinstance(binding.get("omit", []), list)
                    and binding["id"] not in binding.get("omit", [])
                    and all(isinstance(k, str) and k in properties for k in binding.get("omit", [])),
                    "无效的会话工具绑定")
        names.add(name)
    action_ids = set()
    for slot in manifest.get("ui_slots", []):
        if not legacy:
            require("renderer" not in slot, "Manifest 2.0 禁止使用 renderer 别名")
            require("isolation" not in slot or slot.get("slot") == "workspace.nav",
                    "仅 workspace.nav 支持 isolation")
        if slot.get("slot") == "workspace.nav":
            allowed_nav_keys = {
                "slot",
                "id",
                "label",
                "icon",
                "order",
                "route_hash",
                "workbench",
                "entry",
                "style",
                "actions",
                "isolation",
            }
            if "isolation" in slot:
                require(supports_digest, "工作台 isolation 要求 min_pa_version 至少为 1.4.0")
            isolation = workspace_nav_spec(manifest, slot)["isolation"]
            require(isolation in
                    ("sandbox_iframe", "trusted_esm"), "无效的工作台 isolation")
            has_workbench = isinstance(slot.get("workbench"), str) and bool(
                slot["workbench"].strip()
            )
            has_entry = "entry" in slot
            require(
                slot.keys() <= allowed_nav_keys
                and all(
                    isinstance(slot.get(key), str) and slot[key].strip()
                    for key in ("id", "label", "route_hash")
                )
                and (has_workbench or has_entry)
                and ("workbench" not in slot or has_workbench)
                and re.fullmatch(r"#[a-z][a-z0-9-]{1,31}", slot["route_hash"])
                and slot["route_hash"] not in {"#plugins", "#topic", "#wiki"}
                and type(slot.get("order", 0)) is int
                and isinstance(slot.get("icon", ""), str),
                "无效的工作区导航声明",
            )
            if has_entry:
                entry_path = slot["entry"]
                require(
                    workbench_asset_path(entry_path, ".js"),
                    "工作台入口必须位于 ui/*.js",
                )
                assets = [entry_path]
                if "style" in slot:
                    style_path = slot["style"]
                    require(
                        workbench_asset_path(style_path, ".css"),
                        "工作台样式必须位于 ui/*.css",
                    )
                    assets.append(style_path)
                for asset_rel in assets:
                    asset_file = package / asset_rel
                    require(
                        asset_file.is_file() and not asset_file.is_symlink(),
                        f"缺少声明的工作台资源文件：{asset_rel}",
                    )
                    require(
                        asset_file.stat().st_size <= workbench_asset_limit(isolation),
                        f"工作台资源文件过大：{asset_rel}",
                    )
            else:
                require("style" not in slot, "声明工作台样式必须同时提供 entry")
        actions = slot.get("actions", [])
        require(
            isinstance(slot.get("slot"), str)
            and (
                slot["slot"] != "settings.status_card"
                or slot.get("renderer" if legacy else "mode") == "status_panel"
            )
            and isinstance(actions, list)
            and all(
                isinstance(action, dict)
                and isinstance(action.get("id"), str)
                and NAME.fullmatch(action["id"])
                and isinstance(action.get("label"), str)
                and type(action.get("requires_configured", True)) is bool
                and action["id"]
                not in {
                    "on_load",
                    "on_unload",
                    "on_config_changed",
                    "get_status_panel",
                    "collect_digest",
                }
                for action in actions
            ),
            "无效的 UI 扩展位",
        )
        for action in actions:
            require(
                not {"x-visible-when", "visible_when"} <= action.keys()
                and action.get("tier", "primary") in ("primary", "secondary"),
                "无效的动作界面声明",
            )
            validate_match(
                action.get("x-visible-when", action.get("visible_when", {})),
                fields,
                strict=True,
            )
        if slot["slot"] in {"settings.panel", "settings.status_card"}:
            for action in actions:
                require(action["id"] not in action_ids, "插件动作 ID 重复")
                action_ids.add(action["id"])
    return manifest


def permission_surface(manifest):
    """Use only the verified snapshot, never registry preview labels."""
    grants = set(manifest.get("permissions", ()))
    grants.update(f"capability:{name}" for name in manifest.get("capabilities", ()))
    for tool in manifest.get("tools", ()):
        grants.add(f"tool:{tool['name']}:{tool.get('risk_level', '')}:{tool.get('side_effect', '')}")
    grants.update(f"hook:{hook['event']}" for hook in manifest.get("hooks", ()))
    grants.update(f"webhook:{hook['endpoint']}" for hook in manifest.get("webhooks", ()))
    if runtime := manifest.get("runtime"):
        grants.add(f"runtime:{runtime['type']}")
    return sorted(grants)


def permission_diff(approved, manifest):
    def covers(old, new):
        domain, target = outbound_pattern(old), outbound_pattern(new)
        if domain and target:
            return (domain == "*" or domain == target or
                    domain.startswith("*.") and target.endswith(domain[1:]))
        prefix = "events:subscribe:"
        if old.startswith(prefix) and new.startswith(prefix):
            return old == prefix + "*" or old.endswith(".*") and new.startswith(old[:-1])
        return False

    return sorted(grant for grant in set(permission_surface(manifest)) - set(approved)
                  if not any(covers(old, grant) for old in approved))
