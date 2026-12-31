"""Single-attempt, private review pipeline. Nothing here schedules another task."""

import asyncio
import json
import logging
import re
from contextlib import aclosing
from dataclasses import dataclass, replace
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from backend.agent import taint_policy
from backend.core import attention, config, event_analysis, event_review, storage
from backend.core import event_review_context as review_context
from backend.core import event_review_prompt as prompt_rules
from backend.core.web_search_config import WebSearchConfig
from backend.plugins import secrets
from backend.runtime import (
    adapters,
    aux_llm,
    budget_guard,
    closeout,
    codex_catalog,
    step_summary,
)
from backend.runtime.adapters import agy, claude, codex, copilot, dsh, openai_compat
from backend.runtime.adapters.base import RunnerResult, RuntimeTurn
from backend.runtime.adapters.process import wait_or_cancel
from backend.runtime.provider_registry import ManagedAdapter
from backend.safety.secret_detector import SECRET

logger = logging.getLogger(__name__)
STAGE1_EVIDENCE_PACK_LIMIT = 64 * 1024  # Preserve the previous evidence selection for the overflow check.
STAGE1_MAX_BYTES = 32 * 1024
STAGE1_RAW_OUTPUT_LIMIT = 8 * 1024
STAGE1_MAX_OUTPUT_TOKENS = 768
STAGE1_TIMEOUT_SEC = 20
STAGE2_CHAT_CONTEXT_MAX_BYTES = 6 * 1024
STAGE2_EXPERIENCE_MAX_CHARS = 1200
MAX_STAGE1_ATTEMPTS = 2


@dataclass(frozen=True)
class TwoStageConfig:
    enabled: bool = False
    stage1_provider: str = ""
    stage1_model: str = ""
    timeout_sec: int = STAGE1_TIMEOUT_SEC
    allow_cli: bool = False
    context_space: str = ""
    context_filter: Literal["relevant", "recent", "off"] = "relevant"
    max_chat_turns: int = 6
    delivery: Literal["silent", "summary"] = "silent"
    dedup_head_sha: bool = True
    repo_path: str = ""
    global_route: tuple[str, str] = ("", "")
    stage2_full_access: bool = False


@dataclass(frozen=True)
class _Stage2Permission:
    search: WebSearchConfig


def stage2_full_access_settings(task):
    # Process-local grant, created only after the private review gate passes.
    # A boolean or object supplied in a serialized task cannot grant access.
    grant = task.get("_stage2_permission")
    if (isinstance(grant, _Stage2Permission) and grant.search.full_access
            and task.get("_two_stage_stage2") is True and task.get("owner") == "main"
            and task.get("task_mode") == "review" and (task.get("dispatch_key") or "").startswith("event:")):
        return grant.search
    return None


def is_private(task):
    return bool(taint_policy.subtask_meta(task).get("two_stage"))


def is_two_stage_configured(reference):
    return review_context.repo_binding(reference).get("two_stage_review") is True


def load_config(reference):
    toml = config.read_toml_config()
    repo = review_context.repo_binding(reference, toml=toml)
    section = toml.get("event_review", {})
    stage = section.get("stage1") if isinstance(section, dict) else None
    stage = stage if isinstance(stage, dict) else {}
    space, mode = repo.get("context_space", ""), repo.get("context_filter", "relevant")
    timeout, turns = stage.get("timeout_sec"), repo.get("max_chat_turns")
    if not isinstance(space, str) or (space and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", space)):
        space, mode = "", "off"  # An invalid scope must never broaden a query.
    enabled = repo.get("two_stage_review") is True
    return TwoStageConfig(
        enabled, repo.get("stage1_provider", ""), repo.get("stage1_model", ""),
        max(5, min(timeout, 60)) if type(timeout) is int else STAGE1_TIMEOUT_SEC, stage.get("allow_cli") is True,
        space, mode if mode in ("relevant", "recent", "off") else "relevant",
        max(0, min(turns, 8)) if type(turns) is int else 6,
        "summary" if repo.get("delivery") == "summary" else "silent", repo.get("dedup_head_sha") is not False,
        repo.get("path", ""), (stage.get("provider", ""), stage.get("model", "")),
        stage2_full_access=enabled and repo.get("stage2_full_access") is True,
    )


def check_trust_and_pin(meta, cfg):
    if not meta or not cfg.enabled:
        return False, "missing_prefetch", ""
    source, saved, md, settings, fingerprint, _ = meta
    ref, mid = source["reference"], source["message_id"]
    if (source["task_mode"] != "review" or source["dispatch_key"] != f"event:{mid}:triage"
            or not event_review.target_keys(ref) or not fingerprint or saved.get("fingerprint") != fingerprint
            or settings.get("trusted_event_source") != f"{source['plugin_id']}@{fingerprint}"):
        return False, "untrusted_source", ""
    ctx = saved.get("context")
    head = ctx.get("head_sha") if isinstance(ctx, dict) else None
    fetched = md.get("head_sha") if isinstance(md, dict) and md.get("ref") == ref else None
    if not all(event_review._valid(s, event_review._SHA) for s in (head, fetched)) or head.lower() != fetched.lower():
        return False, "snapshot_mismatch", ""
    return True, "clean", head.lower()


def already_reviewed_head(db, reference, head_sha, exclude_tid):
    rows = db.execute("""SELECT runner_meta ->> '$.two_stage.head_sha' FROM subtasks JOIN event_context_selections ON subtask_id=id
        WHERE reference=? AND id<>? AND owner='main' AND status='done' AND json_valid(runner_meta)
        AND (runner_meta ->> '$.two_stage.fail_closed')=0 ORDER BY finished_at DESC,id DESC LIMIT 5""", (reference, exclude_tid))
    return any(row[0] == head_sha for row in rows)


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Area = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Hint = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Stage1FactSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    scope: Text
    changed_areas: Annotated[list[Area], Field(min_length=1, max_length=12)]
    key_changes: Annotated[list[Text], Field(min_length=1, max_length=8)]
    focus_hints: Annotated[list[Hint], Field(max_length=6)] = Field(default_factory=list)


class Stage1Result(BaseModel):
    model_config = Stage1FactSummary.model_config
    verdict: Literal["pass", "reject"]
    injection_risk: Literal["none", "suspected", "confirmed"]
    blocking_issue: Literal["none", "p0", "spam"]
    reason_code: Literal["clean", "prompt_injection", "obvious_p0", "spam_or_empty", "malicious_payload"]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    facts: Stage1FactSummary | None = None


@dataclass(frozen=True)
class Stage1Decision:
    passed: bool = False
    reason_code: str = "parse_error"
    fail_closed: bool = True
    facts: Stage1FactSummary | None = None
    route: str = ""
    injection_risk: Literal["none", "suspected", "confirmed"] = "none"
    blocking_issue: Literal["none", "p0", "spam"] = "none"


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def parse_stage1_output(raw, extra_secrets=()):
    try:
        if not isinstance(raw, str) or not raw.strip() or len(raw.encode()) > STAGE1_RAW_OUTPUT_LIMIT:
            return Stage1Decision()
        text = raw.strip()
        if match := event_analysis._JSON_FENCE.fullmatch(text):
            text = match[1].strip()
        res = Stage1Result.model_validate(json.loads(text, object_pairs_hook=_unique))
        data = res.model_dump()
        fields = [res.reason] + ([res.facts.scope, *res.facts.changed_areas, *res.facts.key_changes, *res.facts.focus_hints] if res.facts else [])
        if attention.clean(secrets.redact_data(data, extra_secrets)) != data or any(SECRET.search(s) or "[已隐藏" in s for s in fields):
            return Stage1Decision(reason_code="secret_detected")
    except (ValueError, RecursionError):
        return Stage1Decision()
    passed = (res.verdict, res.injection_risk, res.blocking_issue, res.reason_code) == ("pass", "none", "none", "clean")
    if passed and res.facts:
        return Stage1Decision(True, "clean", False, res.facts)
    consistent_reject = res.verdict == "reject" and res.reason_code != "clean"
    return Stage1Decision(reason_code=res.reason_code if consistent_reject else "inconsistent_verdict",
                          fail_closed=not consistent_reject, injection_risk=res.injection_risk,
                          blocking_issue=res.blocking_issue)


def supports_isolation(adapter):
    # AGY and unknown adapters cannot attest deterministic native web shutdown.
    transports = (codex.CodexAppServerAdapter, openai_compat.OllamaAdapter, openai_compat.OpenAICompatAdapter)
    if isinstance(adapter, ManagedAdapter):
        return type(adapter.inner) in transports  # Do not trust plugin-declared capabilities.
    return type(adapter) in (*transports, claude.ClaudeBareAdapter, copilot.CopilotAcpAdapter, dsh.DshAdapter)


def supports_stage2_full_access(adapter):
    # AGY uses the host's native worker; unknown/plugin-defined runners do not
    # get a grant (or private context) just because they advertise a capability.
    return type(adapter) is agy.AgyAdapter or supports_isolation(adapter)


def build_stage1_evidence(raw_clean, extra_secrets=()):
    return event_analysis._prepare_evidence(raw_clean, extra_secrets, limit=STAGE1_EVIDENCE_PACK_LIMIT, refill=False,
                                            caps=dict(metadata=6144, comments=18432, files=12288, ci=4096))


def resolve_stage1_routes(cfg):
    pool = dict(aux_llm.routes(allow_cli=cfg.allow_cli, purpose="event_screening"))
    ordered = {}
    for provider, model in ((cfg.stage1_provider, cfg.stage1_model), cfg.global_route):
        if isinstance(provider, str) and provider in pool:
            ordered.setdefault(provider, model if isinstance(model, str) and model else pool[provider])
        elif provider:
            logger.debug("Ignoring unavailable Stage 1 route override")
    return [*ordered.items(), *((p, m) for p, m in pool.items() if p not in ordered)][:MAX_STAGE1_ATTEMPTS]


def _stage1_effort(provider, model):
    levels = {level.lower(): level for level in codex_catalog.supported_efforts(provider, model)}
    # Do not align "low" upward to high/medium on models without a fast mode.
    return next((levels[name] for name in ("minimal", "low") if name in levels), "")


async def run_stage1(task, cfg, evidence, extra, cancel):
    system = prompt_rules.STAGE1_SYSTEM
    if len(system.encode()) + len(evidence.encode()) > STAGE1_MAX_BYTES:
        # Do not give the model less evidence than before and interpret a pass as equivalent.
        return Stage1Decision(reason_code="stage1_evidence_limit")
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": evidence}]
    for provider, model in await asyncio.to_thread(resolve_stage1_routes, cfg):
        adapter = adapters.get_adapter(provider)
        if adapter is None or not supports_isolation(adapter) or (not cfg.allow_cli and aux_llm._is_cli(adapter, provider)):
            continue
        effort = await asyncio.to_thread(_stage1_effort, provider, model)
        reservation = await asyncio.to_thread(
            budget_guard.reserve_api_call, "subtask", provider, model, messages,
            pipeline=f"chain:{task['message_id']}", execution=f"subtask:{task['id']}:{task['attempt']}:stage1",
            task=task, adapter=adapter, checkpoint=[],
        )
        turn = RuntimeTurn(messages=messages, model=model, workdir=task["workdir"], sandbox="read-only",
                           auxiliary=True, isolated_auxiliary=True, web_backend="off", json_mode=True,
                           effort=effort, system_static=system, timeout=cfg.timeout_sec,
                           max_output_tokens=STAGE1_MAX_OUTPUT_TOKENS)
        text, tokens, usage = "", None, {}
        async def collect(adapter, turn, provider):
            nonlocal text, tokens, usage
            done = False
            async with asyncio.timeout(cfg.timeout_sec), aclosing(adapter.stream(turn, cancel)) as stream:
                async for ev in stream:
                    if ev.kind in ("delta", "replace_text") and isinstance(ev.value, str):
                        text = ev.value if ev.kind == "replace_text" else text + ev.value
                        if len(text.encode()) > STAGE1_RAW_OUTPUT_LIMIT:
                            return Stage1Decision(route=provider)
                    done |= ev.kind == "done"
                    if ev.kind == "usage":
                        tokens, usage = ev.value, ev.meta
                    if (ev.kind in ("tool_call", "tool_calls") or ev.meta.get("exit_code", 0) != 0
                            or (ev.kind == "step" and isinstance(ev.value, dict)
                                and ev.value.get("kind") not in ("thinking", "reasoning", "plan"))
                            or ev.meta.get("finish_reason") in ("length", "tool_calls", "content_filter")):
                        return Stage1Decision(reason_code="stage1_runtime_error", route=provider)
            return replace(parse_stage1_output(text, extra) if done else Stage1Decision(reason_code="stage1_runtime_error"), route=provider)

        try:
            return await wait_or_cancel(collect(adapter, turn, provider), cancel)
        finally:
            await asyncio.to_thread(budget_guard.settle_call, reservation, tokens, text, usage=usage)
    return Stage1Decision(reason_code="stage1_no_route")


def _chat_history(db, mid, cfg, query, extra):
    if not cfg.max_chat_turns or cfg.context_filter == "off":
        return []
    # context_messages has no row provenance or room filter and can render callbacks,
    # quoted external content and attachment paths. Select only eligible raw turns instead.
    rows = db.execute(f"""SELECT m.content,m.reply FROM messages m LEFT JOIN space_topics t ON m.topic_id=t.id
        WHERE m.id<? AND {storage.CONTEXT_TURN_FILTER} AND m.context_kind='chat'
        AND m.callback_subtask_id IS NULL AND m.decision IS NULL AND m.content<>''
        AND NOT EXISTS (SELECT 1 FROM event_context_sources WHERE message_id=m.id)
        AND NOT EXISTS (SELECT 1 FROM attachments WHERE message_id=m.id)
        AND NOT EXISTS (SELECT 1 FROM turn_taint WHERE message_id=m.id)
        AND (?='' OR t.space_slug=?) ORDER BY m.id DESC LIMIT ?""",
                      (mid, cfg.context_space, cfg.context_space, cfg.max_chat_turns))
    selected, budget = [], STAGE2_CHAT_CONTEXT_MAX_BYTES - 2
    terms = closeout._tokenize(query)
    for row in rows:
        content, reply = (step_summary.redact_sensitive(secrets.redact(text or "", extra)) for text in row)
        if tuple(row) != (content, reply) or any(SECRET.search(s) or "[已隐藏" in s for s in (content, reply)):
            continue
        if not cfg.context_space and cfg.context_filter == "relevant" and not terms & closeout._tokenize(content + " " + reply):
            continue
        content = content[:400]
        pair = [{"role": role, "content": value} for role, value in
                (("user", content), ("assistant", reply[:400 - len(content)])) if value]
        if (budget := budget - len(json.dumps(pair, ensure_ascii=False).encode())) < 0:
            break
        selected.append(pair)
    return [message for pair in reversed(selected) for message in pair]


def build_stage2_inputs(task, attachment, cfg, stage1, cwd, base_messages):
    source, *_, extra = attachment.review_meta
    ref = source["reference"]
    repo_dir = review_context.safe_repo_dir(cfg.repo_path)
    query = " ".join((event_review.target_keys(ref)[-1], stage1.facts.scope, *stage1.facts.changed_areas))
    with storage.database() as db:
        exp = closeout.recall_experience_digest(db, workdir=str(repo_dir), query=query, exclude_id=task["id"],
                                               limit=3, max_chars=520, strict_workdir=True, extra_secrets=extra) if repo_dir else ""
        chat = _chat_history(db, task["message_id"], cfg, query, extra)
    exp = secrets.redact_data(exp, extra)[:STAGE2_EXPERIENCE_MAX_CHARS]
    raw = attachment.raw_clean
    data = {k: raw[k] for k in ("coverage", "ci", "files", "incremental_diff", "diff") if k in raw}
    data["metadata"] = {k: raw["metadata"][k] for k in
                        ("ref", "head_sha", "base_sha", "head_repo", "author", "private", "state", "files_count")
                        if k in raw["metadata"] and type(raw["metadata"][k]) in (str, bool, int)}
    evidence = event_analysis.Attachment(event_analysis._prepare_evidence(data, extra), False).mount(cwd)
    facts = event_analysis._prepare_evidence(stage1.facts.model_dump(), extra, limit=4096, tag="stage1_facts")
    prompt = prompt_rules.STAGE2_TASK
    inputs = dict(_event_web=False, _two_stage_stage2=True, auxiliary=True, title="PR review", prompt=prompt,
                  _experience_digest=exp, _event_evidence="\n".join((facts, evidence)))
    messages = [{"role": "system", "content": "\n\n".join(filter(None, (base_messages[0]["content"], exp)))},
                *chat, {"role": "user", "content": prompt}]
    return inputs, messages, {"delivery": cfg.delivery, "silent": cfg.delivery == "silent", "stage2_complete": True}


def build_reject_result(decision, *, reference, head_sha):
    audit = dict(reference=reference, head_sha=head_sha, silent=True, publish_policy="local_only",
                 verdict="pass" if decision.passed else "reject",
                 **{k: v for k, v in vars(decision).items() if k != "facts"})
    return RunnerResult(text=f"PR pre-review did not proceed to deep review ({decision.reason_code}).",
                        meta={"two_stage": audit})


async def run_two_stage_event_review(task, attachment, cwd, messages, runner, on_progress, cancel_event, *, reference):
    head, deep = "", False

    def stop(code):
        result = build_reject_result(Stage1Decision(reason_code=code), reference=reference, head_sha=head)
        return replace(result, text=None, error="深度评审未完成") if deep else result

    def current_settings():
        settings = storage.get_settings()
        if cfg == load_config(reference) and meta[3].get("trusted_event_source") == settings.get("trusted_event_source"):
            return settings
        return None

    try:
        cfg = load_config(reference)
        if task.get("_two_stage_budget_hit"):
            return stop("budget_exceeded")
        meta = attachment.review_meta if attachment and attachment.raw_clean else None
        ok, code, head = check_trust_and_pin(meta, cfg)
        if not ok or task.get("_two_stage_stage2") or meta[0]["reference"] != reference:
            return stop(code if not ok else "invalid_dispatch")
        if cfg.dedup_head_sha and task["attempt"] == 1:
            with storage.database() as db:
                if already_reviewed_head(db, reference, head, task["id"]):
                    return stop("duplicate_head_sha")
        extra = meta[-1]
        evidence = await asyncio.to_thread(build_stage1_evidence, attachment.raw_clean, extra)
        with TemporaryDirectory(prefix="event-pre-review-") as scratch:
            stage1 = await run_stage1(dict(task, workdir=scratch), cfg, evidence, extra, cancel_event)
        if cancel_event.is_set():
            return RunnerResult(text=None, error="任务已停止")
        if not stage1.passed:
            return build_reject_result(stage1, reference=reference, head_sha=head)
        if (settings := current_settings()) is None:
            return stop("trust_changed")
        deep = True
        with storage.database() as db:
            tier = budget_guard.classify_billing_tier(task["target_provider"], task["target_model"])
            if budget_guard.check(db, tier, pipeline=f"chain:{task['message_id']}", action="call", task=task):
                return stop("budget_exceeded")
        overrides, context, audit = await asyncio.to_thread(build_stage2_inputs, task, attachment, cfg, stage1, cwd, messages)
        for key in ("_budget_checkpoint", "_handoff_prompt", "_followup_prompt", "_history_messages", "_dependency_digest", "_on_idle"):
            task.pop(key, None)
        await on_progress("正在进行本地深度评审…")
        repo_dir = None
        if cfg.stage2_full_access and cfg.repo_path and WebSearchConfig.parse(settings).full_access:
            try:
                repo_dir = await asyncio.to_thread(review_context.validated_repo_dir, cfg.repo_path)
            except (OSError, ValueError, RuntimeError):
                pass  # Keep the dedicated scratch cwd; never use a task-supplied path.
        full_access = False
        if cfg.stage2_full_access:
            if (settings := current_settings()) is None:
                return stop("trust_changed")
            search = WebSearchConfig.parse(settings)
            full_access = search.full_access
            if full_access:
                overrides.update(_stage2_permission=_Stage2Permission(search), auxiliary=False,
                                 workdir=str(repo_dir) if repo_dir else cwd)
        # Evidence stays in the scratch directory even when the worker starts in the repository.
        baseline = attachment.baseline.render(full_access=full_access)
        overrides["_event_evidence"] = baseline + "\n" + overrides["_event_evidence"]
        if cancel_event.is_set():
            return RunnerResult(text=None, error="任务已停止")
        result = await wait_or_cancel(runner({**task, **overrides, "main": False}, context,
                                            lambda _: asyncio.sleep(0), cancel_event), cancel_event)
        if result.error or not result.text or not result.text.strip():
            return stop("stage2_runtime_error")
        meta = build_reject_result(stage1, reference=reference, head_sha=head).meta
        meta["two_stage"].update(audit)
        usage = {k: v for k, v in (result.meta or {}).items() if type(v) is int and
                 k in ("duration_ms", "input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")}
        return replace(result, text=attention.clean(secrets.redact(result.text, extra)),
                       meta={"sandbox": "danger-full-access" if full_access else "read-only", **usage, **meta})
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        return RunnerResult(text=None, error="任务已停止") if cancel_event.is_set() else stop("runtime_cancelled")
    except budget_guard.BudgetExceeded:
        return stop("budget_exceeded")
    except TimeoutError:
        return stop("stage2_timeout" if deep else "stage1_timeout")
    except Exception as exc:
        logger.debug("Private review stopped (%s)", type(exc).__name__)
        return stop("stage2_runtime_error" if deep else "stage1_runtime_error")
