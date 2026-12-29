# AGENTS.md — Neko (`neko-agent`) Engineering Instructions

This repository is the lightweight, single-stack personal assistant host (**Neko**). Read this file before planning or editing code. For full rationale and examples, see [`CONTRIBUTING.md`](CONTRIBUTING.md) ([简体中文](CONTRIBUTING.zh-CN.md)).

## Repository Map

- `backend/agent/` — Main chat runtime, tool schemas, reply sanitization, preference write guards
- `backend/api/` — FastAPI HTTP & SSE endpoints
- `backend/core/` — SQLite storage, event fanout, attention/delivery gates, external event triage
- `backend/knowledge/` — Dreaming routines, topics, Wiki engine, watches, skill discovery
- `backend/ops/` — Server lifecycle, doctor diagnostics, release/update tooling
- `backend/plugins/` & `neko_plugin_sdk/` — Public plugin SDK (`SDK_API_VERSION = "1.5"`), manifest validation, event bus, sandbox process worker
- `backend/runtime/` — Subtask execution, budget guard, MCP bridge, provider adapters
- `backend/safety/` — Action approval broker, single-use action tokens, secret redaction
- `frontend/src/` — React + TypeScript + Vite web UI (`i18n/zh/` and `i18n/en/`)
- `docs/` — Operational, plugin SDK, runtime provider, workspace, and watch-delivery specs

## Non-Negotiable Red Lines

### 1. Product Restraint & UI Boundaries
- **No internal ops noise on user surfaces**: Never put DB integrity probes, storage/volume audits, log checks, or idle background job metrics into morning briefings, chat bubbles, or daily Dreaming summaries. System diagnostics belong in Settings diagnostics and dedicated health APIs.
- **One fact, one surface**: Do not duplicate the same item across multiple UI blocks under different labels (e.g., overlapping Topics vs. Wiki lists, redundant pending-action buckets, or duplicate plugin summaries across Dreaming and morning briefing).
- **Separate distillation from daily display**: Keep daily briefings focused on today's decisions and net-new progress; route heavy cross-week reviews, cold archiving, and storage compaction to periodic maintenance.
- **Plain human language**: Never expose raw error codes, internal field/event names, stack traces, or Git SHAs in primary UI flows. Keep `zh` and `en` i18n dictionaries in sync; never match localized copy in backend logic or SQL.

### 2. Subtraction-First & Controlled Infrastructure Gate
- **Delete old paths when changing rules**: Never layer patches on top of superseded thresholds, flags, or permission branches. Check every PR for dead code, unused switches, or brittle threshold tests that can be removed.
- **Single source of truth**: Shared behavioral thresholds (such as long-reply report archiving and preview limits) must come from one shared constant across main chat, subtasks, and frontend fallbacks. Permission scopes must converge on a unified declarative model—never add parallel ad-hoc prefix forks.
- **Do not add underlying primitives unless strictly necessary**: Before adding any of the six controlled categories below, prove in the PR why existing primitives cannot be reused or extended, retire superseded tracks, and declare lifecycle/compatibility upfront:
  1. Top-level SSE `type` (`backend/core/events.py`), host domain events (`backend/plugins/event_bus.py`), or notification/attention levels
  2. Permission/role grant prefixes or context flags (`app_mcp.py`, `cli_chat.py`, `api/plugins.py`)
  3. Cross-process / tool transport protocols (IPC framing, stdio bridges, parallel MCP/text tracks)
  4. Resident background `asyncio.create_task` loops in `backend/app.py` or standalone polling runners
  5. SQLite tables, duplicated disk+DB binary copies, or extra snapshot formats of the same output
  6. Global display/truncation/folding thresholds or UI bypass flags
- **Conservative single-host defaults**: Respect SQLite single-writer contention and predictable personal API cost when tuning default concurrency or daily budgets.

### 3. Storage Anti-Bloat & Zero Data Loss
- **Bounded lifecycle required**: Every new SQLite table, large `TEXT`/`JSON`/`BLOB` column, or Git-backed mirror write (`memory/wiki/.git`) must include retention limits and lossless cleanup/compaction.
- **No disk + BLOB dual storage**: Never write on-disk attachments into SQLite `BLOB` columns as well. Verify on-disk existence/size before reclaiming legacy BLOBs.
- **Prune transient logs, keep user artifacts**: Bound retention on high-volume intermediate records (`subtask_steps`, expired `subtask_context`) while preserving final results, reports, and chat history.
- **Zero destructive resets**: **Never** run destructive `DROP TABLE` in migrations or removals. Keep SQL migrations idempotent, keep retired table DDL compatible, and ensure frontend `switch` renderers safely ignore unknown/retired historical section kinds (`default: return null`).

### 4. God File Protection ("Split-Only, No-Growth")
Do **not** add new subsystems, unrelated routes, or large feature blocks to:
- `frontend/src/main.tsx`
- `backend/runtime/subtasks.py`
- `backend/knowledge/dreaming.py`
- `backend/core/storage.py`
- *(Watch list)*: `backend/agent/cli_chat.py`, `backend/runtime/app_mcp.py`

When a task touches one of these files, extract cohesive single-responsibility submodules incrementally (preserving import compatibility via re-exports) rather than growing the monolith or attempting a risky big-bang rewrite.

### 5. Security, Plugin Decoupling & External Event Isolation
- **Zero hardcoded plugin coupling**: Never hardcode external plugin IDs, tool names, or plugin-specific events in `backend/` or `frontend/`. Keep heavy domain orchestration in plugins.
- **Isolate untrusted external events**: Treat external notifications, webhooks, watch feeds, and third-party text strictly as untrusted data. Route event triage through host-controlled structured triage and allowlisted execution (verified context refs, read-only subtask modes `review`/`research`, shared batch budgets, no `supersedes`). **Never** feed untrusted external events directly into a main chat session or CLI runtime with write/code-edit/shell/unrestricted MCP tools.
- **Fail closed**: Sandbox isolation, approval gates (`backend/safety/`), and auth/permission checks must fail closed—never silently downgrade.
- **Sanitize before metering/truncation**: Redact secrets *before* length metering, truncation, logging, or persistence. Bind untrusted-context preference writes to verbatim single-line user confirmation.

### 6. Open-Source Hygiene & Versioning
- **Never commit** local absolute paths (`/home/<user>/...`, `/Users/...`), private/intranet proxies, internal hostnames, internal/private model names or routing aliases, real credentials, or personal data anywhere in code, tests, fixtures, docs, or commit messages.
- **Version lockstep**: Any change to `DB_SCHEMA_VERSION` (`backend/version.py`) or incompatible `SDK_API_VERSION` (`backend/plugins/sdk.py`) must bump `VERSION` across `backend/version.py`, `pyproject.toml`, `frontend/package.json`, and `frontend/package-lock.json`.

## Workflow & Verification Gates

- Always work in an isolated branch or `git worktree` scoped to one clear goal; do not push unreviewed major changes directly to `main`.
- Before finishing a PR, run all applicable checks locally:

```bash
# Backend
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails
.venv/bin/python -m pytest -q

# Frontend
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

- For UI layout/styling/theme changes, also run `(cd frontend && npm run test:browser)` and verify screenshots on **desktop** and **390px mobile** in both **light and dark** themes.
- Before tagging a release, run `python -m scripts.build_release --check --tag vX.Y.Z` with `CHANGELOG.md` updated.
