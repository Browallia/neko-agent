import os
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.agent import compaction, preferences
from backend.api import event_review_settings
from backend.core import (
    config,
    delivery_gate,
    event_review,
    i18n,
    storage,
    web_search_config,
)
from backend.core.storage import get_settings
from backend.plugins import manager
from backend.runtime import adapters, budget_guard, codex_catalog, subtasks
from backend.runtime.provider_registry import registry as runtime_registry

router = APIRouter()
router.include_router(event_review_settings.router)


def _provider_models(settings):
    return {key.removeprefix('provider_model:'): value for key, value in settings.items() if key.startswith('provider_model:')}


def public_settings(settings, provider, override, *, routes=None, auto_provider=None):
    routes = subtasks.routes() if routes is None else routes
    auto_provider = auto_provider or _effective_auto_provider()
    effective_provider = auto_provider if provider == "auto" else provider
    model = resolved_model(
        effective_provider, "" if provider == "auto" else override, settings, routes=routes
    )
    effective_effort = codex_catalog.resolve_main_effort(settings, effective_provider, model)
    codex_model = resolved_model(
        "codex", override if provider == "codex" else "", settings, routes=routes
    )
    codex_effort = (
        effective_effort if effective_provider == "codex"
        else codex_catalog.main_effort(settings, codex_model)
    )
    public = dict(
        settings,
        main_provider=provider,
        main_effort=settings.get("main_effort", codex_effort),
        auto_provider=auto_provider,
        provider_efforts=codex_catalog.all_supported_efforts(routes),
        effective_provider=effective_provider,
        effective_model=model,
        effective_effort=effective_effort,
        codex_effort=codex_effort,
    )
    public["event_review_sources"] = event_review.sources(manager.host())
    public['providers'] = runtime_registry.public_providers()
    public['provider_models'] = _provider_models(settings)
    public = {k: v for k, v in public.items() if not k.startswith(('provider_thread:', 'provider_model:'))}
    public.update({f"budget_{key}": str(value) for key, value in budget_guard.configured_limits(settings).items()})
    public["delivery_daily_limit"] = str(delivery_gate.daily_limit(settings))
    public.pop("codex_effort_model", None)
    public.pop("main_context_trace_floor", None)
    public.pop("main_context_epoch", None)
    public.pop("budget_limits_version", None)
    for provider_key in storage.NATIVE_PROVIDERS:
        for field in storage.NATIVE_SESSION_FIELDS:
            public.pop(f"{provider_key}_main_thread_{field}", None)
    for name in ("tavily", "brave"):
        key = f"web_search_{name}_api_key"
        public[f"{key}_configured"] = bool(public.pop(key, "").strip())
    public.pop("stt_model", None)
    endpoint = public.pop("stt_base_url", "")
    public.pop("stt_api_key", None)
    public.pop("STT_API_KEY", None)
    public["stt_configured"] = bool(endpoint.strip())
    return public


@router.get("/api/settings")
def read_settings():
    return public_settings(get_settings(), *selection())


def selection():
    return _selection(preferences.parse(preferences.read(), preserve_main=True))


def _selection(rules):
    route = rules.get("main", ("auto", ""))
    if route[0] == "deepseek" and not config.DEEPSEEK_API_KEY:
        return ("auto", "")
    return route


validate_rules = preferences.validate_rules


@router.get("/api/instructions")
def instructions():
    with preferences.LOCK:
        content = preferences.read()
        return {"content": content, "rules": preferences.parse(content)}


class Instructions(BaseModel):
    content: str = Field(max_length=16000)


def _apply_route(save, patch, previous, current, db):
    storage.write_settings(db, patch)
    handoff = compaction.prepare_handoff(*previous, *current, db)
    save(db)
    return handoff


def edit_instructions(transform, *, respond=None):
    """Edit instructions and optionally build the response inside the handoff transaction."""
    changed = False
    handoff = None
    with preferences.ROUTE_LOCK, storage.preference_transaction() as db:
        original = preferences.read()
        content, rules, options = transform(db, original)
        old, new = _selection(preferences.parse(original, preserve_main=True)), _selection(rules)
        if old != new:
            settings, routes = get_settings(db), subtasks.routes()
            previous = (old[0], resolved_model(*old, settings, routes=routes))
            current = (new[0], resolved_model(*new, settings, routes=routes))
            if previous != current:
                handoff = compaction.prepare_handoff(*previous, *current, db)
                changed = True
        receipt = preferences.save(content, db=db, **options)
        result = respond(db, receipt) if respond else (rules, receipt, handoff)
    if changed:
        compaction.finish_handoff()
    return result


def save_instructions(content, rules):
    """Apply a validated instruction edit with normal model handoff semantics."""
    return edit_instructions(lambda db, original: (content, rules, {}))[2]


@router.put("/api/instructions")
def update_instructions(body: Instructions):
    rules = preferences.parse(body.content)
    validate_rules(rules)
    try:
        save_instructions(body.content, rules)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return instructions()


class SettingsPatch(BaseModel):
    ui_locale: i18n.Language | None = None
    reply_language: i18n.Language | None = None
    main_provider: str | None = Field(None, pattern=r"^[a-z][a-z0-9_-]{1,39}$")
    provider_models: dict[str, str] | None = None
    agy_model: str | None = None
    codex_model: str | None = None
    claude_model: str | None = None
    copilot_model: str | None = None
    dsh_model: str | None = None
    context_rotate_max_tokens: int | None = Field(None, ge=4096)
    context_idle_rotate_hours: int | None = Field(None, ge=0, le=8760)
    main_effort: str | None = Field(None, max_length=32)
    codex_effort: str | None = Field(None, max_length=32)
    delivery_gate_enabled: bool | None = None
    delivery_quiet_enabled: bool | None = None
    delivery_quiet_start: str | None = Field(None, pattern=delivery_gate.TIME_PATTERN)
    delivery_quiet_end: str | None = Field(None, pattern=delivery_gate.TIME_PATTERN)
    delivery_daily_preset: Literal["strict", "balanced", "relaxed", "custom"] | None = None
    delivery_daily_limit: int | None = Field(None, ge=1, le=100, strict=True)
    delivery_urgent_reserve: int | None = Field(None, ge=0, le=20, strict=True)
    delivery_dedup_hours: int | None = Field(None, ge=0, le=168, strict=True)
    delivery_suppress_when_web_active: bool | None = None
    budget_enabled: bool | None = None
    budget_preset: Literal["strict", "balanced", "relaxed", "custom"] | None = None
    budget_pipeline_tokens: int | None = Field(None, ge=1, le=500_000_000)
    budget_pipeline_runs: int | None = Field(None, ge=1, le=10_000)
    budget_task_steps: int | None = Field(None, ge=1, le=10_000)
    budget_daily_tokens: int | None = Field(None, ge=1, le=1_000_000_000)
    budget_daily_runs: int | None = Field(None, ge=1, le=10_000)
    budget_dreaming_tokens: int | None = Field(None, ge=1, le=100_000_000)
    budget_dreaming_calls: int | None = Field(None, ge=1, le=10_000)
    budget_dreaming_cloud_fallback: bool | None = None
    trusted_event_repos: str | None = Field(None, max_length=4096)
    trusted_event_authors: str | None = Field(None, max_length=4096)
    trusted_event_source: str | None = Field(None, max_length=160)
    execution_permission_mode: Literal["standard", "full_access"] | None = None
    intranet_access: Literal["off", "allowlist", "allow_all"] | None = None
    intranet_allowlist: str | None = Field(None, max_length=4096)
    web_search_mode: web_search_config.SearchMode | None = None
    web_search_provider: web_search_config.SearchProvider | None = None
    web_search_searxng_base_url: str | None = Field(None, max_length=2048)
    web_search_tavily_api_key: str | None = Field(None, max_length=512, repr=False)
    web_search_brave_api_key: str | None = Field(None, max_length=512, repr=False)
    stt_base_url: str | None = Field(None, max_length=2048, repr=False)
    stt_model: str | None = Field(None, max_length=128)
    model_config = ConfigDict(extra="forbid")
    default_subtask_provider: str | None = Field(None, pattern=r"^[a-z][a-z0-9_-]{1,39}$")
    include_profile_in_cloud: bool | None = None
    deepseek_model: str | None = Field(None, max_length=80)
    post_subtask_review: Literal["off", "auto", "always"] | None = None

    @model_validator(mode="before")
    @classmethod
    def ignore_retired_setting(cls, data):
        # Older clients may still submit this key. Keep extra="forbid" for all others.
        if isinstance(data, dict) and storage.RETIRED_CHAT_SETTING in data:
            return {key: value for key, value in data.items() if key != storage.RETIRED_CHAT_SETTING}
        return data


def _effective_auto_provider() -> str:
    return adapters.resolve_auto_provider()


def resolved_model(provider: str, override: str, settings: dict, *, routes=None) -> str:
    if provider == "auto":
        return resolved_model(_effective_auto_provider(), "", settings, routes=routes)
    if entry := runtime_registry.get(provider):
        return (override or _provider_models(settings).get(provider)
                or entry.descriptor.default_model or next((m.id for m in entry.models), 'default'))
    if provider == "deepseek":
        return override or settings.get("deepseek_model") or config.DEEPSEEK_MODEL
    if provider in ("agy", "codex", "claude", "copilot", "dsh"):
        routes = subtasks.routes() if routes is None else routes
        return (
            override
            or settings.get(provider + "_model")
            or (routes.get(provider) or ["default"])[0]
        )
    if provider == "ollama":
        return override or os.getenv("OLLAMA_FAST_MODEL") or os.getenv("OLLAMA_STRONG_MODEL") or ""
    return "本地规则"


@router.patch("/api/settings")
@router.put("/api/settings")
def update_settings(body: SettingsPatch, request: Request = None):
    if (body.stt_base_url is not None or body.stt_model is not None or
        body.model_fields_set.intersection({"execution_permission_mode", "intranet_access", "intranet_allowlist", *event_review.DEFAULTS})) and (
        request is not None and not request.app.state.authorize_update(request)
    ):
        raise HTTPException(403, "请在主机上修改受保护设置")
    with preferences.ROUTE_LOCK:
        with storage.preference_transaction() as db:
            updated, chosen, override, routes, auto_provider, handoff, changed = _update_settings(body, db)
        if changed:
            compaction.finish_handoff()
        result = {
            **public_settings(updated, chosen, override, routes=routes, auto_provider=auto_provider),
            "handoff": handoff,
            "context_state": compaction.context_state(),
        }
    return result


def _update_settings(body, db):
    prev_settings = get_settings(db)
    prev_provider, prev_override = selection()
    auto_provider = _effective_auto_provider()
    routes = subtasks.routes()
    prev_effective = auto_provider if prev_provider == "auto" else prev_provider
    prev_model = resolved_model(
        prev_effective, "" if prev_provider == "auto" else prev_override, prev_settings, routes=routes
    )

    patch = {}
    if body.stt_base_url is not None:
        try:
            patch["stt_base_url"] = config.validate_stt_endpoint(body.stt_base_url) if body.stt_base_url.strip() else ""
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.stt_model is not None:
        model = body.stt_model.strip()
        if model and (not model.isprintable() or config.contains_secret(model)):
            raise HTTPException(400, "语音服务模型名称无效")
        patch["stt_model"] = model or config.STT_DEFAULTS["stt_model"]
    for key in budget_guard.DEFAULT_SETTINGS | delivery_gate.DEFAULT_SETTINGS:
        value = getattr(body, key)
        if value is not None:
            patch[key] = str(value).lower() if isinstance(value, bool) else value
    if body.delivery_daily_preset == "custom" and body.delivery_daily_limit is None:
        patch["delivery_daily_limit"] = delivery_gate.daily_limit(prev_settings)
    if body.budget_preset == "custom":
        patch = {
            **{f"budget_{key}": value for key, value in budget_guard.configured_limits(prev_settings).items()},
            **patch,
        }
    if body.main_provider is not None and not runtime_registry.main_selectable(body.main_provider):
        raise HTTPException(422, '未知执行器')
    if body.default_subtask_provider is not None and (body.default_subtask_provider not in runtime_registry.known_provider_ids() - {'local'} or
            runtime_registry.get(body.default_subtask_provider) and body.default_subtask_provider not in routes):
        raise HTTPException(422, '未知或不可用的执行器')
    selected = _provider_models(prev_settings)
    if body.provider_models is not None:
        plugin_models = runtime_registry.plugin_routes() | runtime_registry.plugin_routes(main=True)
        for pid, model_id in body.provider_models.items():
            if model_id not in plugin_models.get(pid, ()):
                raise HTTPException(400, '未知或不可用的模型')
        selected.update(body.provider_models)
        patch.update({'provider_model:' + pid: value for pid, value in body.provider_models.items()})
    # Omission preserves the saved cap; explicit null restores automatic rotation.
    if "context_rotate_max_tokens" in body.model_fields_set:
        patch["context_rotate_max_tokens"] = body.context_rotate_max_tokens or ""
    for key in (*i18n.DEFAULT_SETTINGS, "context_idle_rotate_hours"):
        if (value := getattr(body, key)) is not None:
            patch[key] = value
    for key in event_review.DEFAULTS:
        if (value := getattr(body, key)) is None:
            continue
        if key == "trusted_event_source":
            if value and value not in event_review.sources(manager.host()):
                raise HTTPException(400, "请选择已启用的评审来源")
            patch[key] = value
        else:
            try:
                patch[key] = ", ".join(event_review.names(value, key))
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
    for key in web_search_config.DEFAULTS:
        value = getattr(body, key)
        if value is None:
            continue
        value = value.strip()
        if key == "intranet_allowlist":
            try:
                value = ", ".join(web_search_config.trusted_hosts(value))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        if value and key == "web_search_searxng_base_url":
            try:
                value = web_search_config.searxng_url(value)
            except ValueError as exc:
                raise HTTPException(400, "SearXNG base URL 无效") from exc
        if key.endswith("_api_key") and any(not 33 <= ord(c) <= 126 for c in value):
            raise HTTPException(400, "搜索 API Key 格式无效")
        patch[key] = value
    if body.default_subtask_provider is not None:
        patch["default_subtask_provider"] = body.default_subtask_provider
    if body.post_subtask_review is not None:
        patch["post_subtask_review"] = body.post_subtask_review
    if body.include_profile_in_cloud is not None:
        patch["include_profile_in_cloud"] = (
            "true" if body.include_profile_in_cloud else "false"
        )
    if body.deepseek_model is not None:
        model = body.deepseek_model.strip()
        if "\x00" in model:
            raise HTTPException(400, "无效模型名称")
        patch["deepseek_model"] = model
    for key in ("agy", "codex", "claude", "copilot", "dsh"):
        value = getattr(body, key + "_model")
        if value is not None:
            validate_rules({"main": (key, value)})
            patch[key + "_model"] = value
    chosen = body.main_provider or prev_provider
    new_override = patch.get(
        chosen + "_model",
        prev_override
        if chosen == prev_provider
        else prev_settings.get(chosen + "_model", ""),
    )
    if runtime_registry.get(chosen):
        new_override = selected.get(chosen, new_override)
    effective_provider = auto_provider if chosen == "auto" else chosen
    candidate = {**prev_settings, **patch}
    model = resolved_model(
        effective_provider, "" if chosen == "auto" else new_override, candidate, routes=routes
    )
    model_changed = chosen != prev_provider or model != prev_model
    if body.main_effort is not None or body.codex_effort is not None:
        legacy = body.main_effort is None
        effort = (body.codex_effort if legacy else body.main_effort).strip().lower()
        effort_provider = "codex" if legacy else effective_provider
        effort_model = model
        if legacy and effective_provider != "codex":
            effort_model = resolved_model("codex", "", candidate, routes=routes)
        levels = codex_catalog.supported_efforts(effort_provider, effort_model)
        if effort and effort not in levels:
            detail = "、".join(levels) if levels else "默认"
            raise HTTPException(400, f"当前模型可用的推理强度：{detail}")
        if not legacy or effective_provider == "codex":
            patch["main_effort"] = effort
        if legacy or effective_provider == "codex":
            patch["codex_effort"] = effort
            patch["codex_effort_model"] = effort_model if effort else ""
    elif model_changed and "main_effort" not in prev_settings and prev_effective == "codex":
        # Carry a valid legacy preference across the first model change after upgrading.
        if legacy_effort := codex_catalog.main_effort(prev_settings, prev_model):
            patch["main_effort"] = legacy_effort

    if model_changed:
        validate_rules({"main": (chosen, new_override)})
        try:
            handoff = _apply_route(
                lambda db: preferences.remember({"main": (chosen, new_override)}, db=db), patch,
                (prev_provider, prev_model), (chosen, model), db,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        storage.write_settings(db, patch)
        handoff = None
    return get_settings(db), chosen, new_override, routes, auto_provider, handoff, model_changed
