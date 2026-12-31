"""Human editable routing rules. Parse only explicit assignments, never quoted history."""

import re
from threading import RLock

from backend.core import storage
from backend.knowledge.router import SECRET
from backend.plugins.sdk import BUILTIN_PROVIDER_IDS, PROVIDER_ID_RE
from backend.runtime.provider_registry import registry as runtime_registry

LOCK = RLock()
ROUTE_LOCK = RLock()
HEADER = "# 路由偏好\n\n"
KEYS = {
    "main": r"主\s*(?:agent|助手|会话|模型)",
    "code": r"写代码|编程|代码(?:任务|开发)?|开发任务",
    "review": r"代码评审|PR\s*评审|评审(?:任务)?",
    "complex": r"复杂(?:任务|分析)?|深度分析|深入分析",
    "simple": r"简单(?:任务|问题)?|轻量任务|小任务",
}
RULE = re.compile(
    r"(?:[-*]\s*)?(?:(?:请|帮我|记住|以后|今后|默认|把|我希望|我习惯|让|都)\s*)*"
    + "(?P<key>"
    + "|".join(KEYS.values())
    + ")"
    + r"\s*(?:默认|都|优先|一律)?\s*(?:交给|切换到|使用|改用|设为|改成|用|走|选|[:：=])\s*"
    r"(?P<target>[a-z0-9. _:/-]+)",
    re.IGNORECASE,
)
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._:-]*(?:/[a-z0-9][a-z0-9._:-]*)*", re.IGNORECASE)


def valid_model_id(model):
    return isinstance(model, str) and ".." not in model and bool(MODEL_ID.fullmatch(model))


def parse(text, *, preserve_main=False, preserve_unknown=False):
    rules = {}
    for part in re.split(r"[,，。；;\n、]", text):
        match = RULE.fullmatch(part.strip())
        if not match:
            continue
        key = next(
            k for k, v in KEYS.items() if re.fullmatch(v, match["key"], re.IGNORECASE)
        )
        target = match["target"].strip().lower()
        provider = next(
            (
                p
                for p in sorted(runtime_registry.known_provider_ids(), key=len, reverse=True)
                if target == p or target.startswith(p + " ")
                or p in BUILTIN_PROVIDER_IDS and target.startswith(p + "-")
            ),
            None,
        )
        first = target.partition(" ")[0]
        if runtime_registry.was_removed(first) or (
            (preserve_unknown or preserve_main and key == "main") and PROVIDER_ID_RE.fullmatch(first)
            and not (provider or first == "gpt" or first.startswith(("gpt-", "gemini-")))
        ):
            # A configured custom route must not turn into auto after disable or restart.
            provider = first
        model = target.removeprefix(provider + " ").strip() if provider else target
        if provider and runtime_registry.get(provider) and target.startswith(provider + ' '):
            model = match['target'].strip()[len(provider):].strip()
        if model == provider:
            model = ""
        if not provider and model == "gpt":
            provider, model = "codex", ""
        elif not provider and model.startswith(("gemini-", "gpt-")):
            provider = "agy" if model.startswith("gemini-") else "codex"
        if provider and (not model or valid_model_id(model)):
            rules[key] = (provider, model)
    return rules


def read():
    path = storage.MEM / "instructions.md"
    # Atomic file replacement makes reads safe even under an existing DB transaction.
    try:
        return path.read_text(encoding="utf8")
    except FileNotFoundError:
        return HEADER


def save(text, *, db=None, **kwargs):
    if SECRET.search(text) or "\0" in text or len(text) > 16000:
        raise ValueError("请移除敏感信息或缩短路由规则")
    if db is not None:
        return storage.write_preference("instructions", text, db=db, **kwargs)
    with ROUTE_LOCK:
        return storage.write_preference("instructions", text, **kwargs)


def remember(rules, *, db=None):
    if db is None:
        with ROUTE_LOCK, storage.preference_transaction() as db:
            return remember(rules, db=db)
    validate_rules(rules)
    content = read().rstrip()
    for key, (provider, model) in rules.items():
        label = LABELS[key]
        line = f"- {label}：{provider} {model}".rstrip()
        if parse(line).get(key) != (provider, model):
            raise ValueError("无法解析路由")
        content = re.sub(rf"(?m)^- {label}：.*\n?", "", content).rstrip()
        content += "\n" + line
    return save(content + "\n", db=db)


LABELS = {"main": "主 Agent", "code": "写代码", "simple": "简单任务", "complex": "复杂分析", "review": "代码评审"}


def validate_rules(rules):
    from fastapi import HTTPException

    from backend.runtime import subtasks

    for key, (provider, model) in rules.items():
        if model and not valid_model_id(model):
            raise HTTPException(400, "无效模型名称")
        if not model and (
            provider == "auto" or (provider == "local" and key == "main")
        ):
            continue
        routes = subtasks.routes()
        if key == "main":
            routes = routes | runtime_registry.plugin_routes(main=True)
        choices = routes.get(provider, [])
        if runtime_registry.get(provider) and key == "main" and provider not in runtime_registry.plugin_routes(main=True):
            choices = []
        if not choices or model and model not in choices:
            raise HTTPException(400, f"执行器或模型不可用：{provider} {model}")


def manage(args, *, source=None, guard=None):
    from backend.api.settings import edit_instructions

    action = args["action"]
    if action == "list":
        return parse(read())
    key = args["key"]
    if key not in KEYS or action not in ("remove", "add", "replace", "upsert"):
        raise ValueError("未知路由或操作")

    def transform(db, text):
        active_source = guard(db) if guard else source
        rules = parse(text, preserve_unknown=True)
        if action != "upsert" and (key in rules) == (action == "add"):
            raise ValueError("路由已存在或目标路由不存在，请核对范围后用 upsert")
        # Remove even hand-written assignments, preserving neighboring rules.
        content = "".join(part for part in re.split(r"([,，。；;\n、])", text)
                          if key not in parse(part, preserve_unknown=True))
        if action != "remove":
            target = (args["provider"], args.get("model") or "")
            validate_rules({key: target})
            content = content.rstrip() + f"\n- {LABELS[key]}：{target[0]} {target[1]}".rstrip() + "\n"
            if parse(content).get(key) != target:
                raise ValueError("无法解析路由")
        return content, parse(content, preserve_main=True), {"source": active_source, "actor": "assistant"}

    return edit_instructions(transform)[0]
