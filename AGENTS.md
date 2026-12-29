# AGENTS.md — Neko (`neko-agent`) Engineering Guide

Neko is a lightweight, single-stack personal assistant host. Read this file before planning or editing code. For full context and examples, see [`CONTRIBUTING.md`](CONTRIBUTING.md) ([简体中文](CONTRIBUTING.zh-CN.md)).

## Repository Layout

- `backend/agent/` — Main chat runtime, tool schemas, reply sanitization, preference write confirmation
- `backend/api/` — FastAPI HTTP and SSE endpoints
- `backend/core/` — SQLite storage, event fanout, attention/delivery rules, external event triage
- `backend/knowledge/` — Dreaming routines, topics, Wiki engine, watches, skill discovery
- `backend/ops/` — Server lifecycle, diagnostics, release and update tooling
- `backend/plugins/` & `neko_plugin_sdk/` — Public plugin SDK (`SDK_API_VERSION = "1.5"`), manifest validation, event bus, sandbox process worker
- `backend/runtime/` — Subtask execution, budget limits, MCP bridge, provider adapters
- `backend/safety/` — Action approval broker, single-use action tokens, secret redaction
- `frontend/src/` — React + TypeScript + Vite web UI (`i18n/zh/` and `i18n/en/`)
- `docs/` — Operational, plugin SDK, runtime provider, workspace, and watch-delivery docs

## Engineering Rules

### 1. Product Scope and UI Clarity
- **Keep system diagnostics out of daily user views**: Never place database integrity checks, storage/size audits, log inspections, or idle background job metrics into morning briefings, chat bubbles, or daily Dreaming summaries. Keep diagnostics in the Settings diagnostics panel and dedicated health endpoints.
- **Show each item once**: Avoid repeating the same information in multiple UI sections under different labels (for example, overlapping Topics and Wiki lists, duplicate pending-action lists, or pushing the same plugin summary into both Dreaming and the morning briefing).
- **Separate background maintenance from daily summaries**: Keep daily briefings focused on today's decisions and new progress; move cross-week reviews, cold archiving, and storage compaction to periodic maintenance tasks.
- **Use clear, everyday language**: Do not expose raw error codes, internal field or event names, stack traces, or Git SHAs in primary UI flows. Keep `zh` and `en` i18n dictionaries in sync, and never match localized copy in backend logic or SQL.

### 2. Keep the Architecture Simple
- **Remove old paths when changing rules**: Do not layer patches on top of superseded thresholds, flags, or permission branches. In every PR, check for dead code, unused switches, or fragile threshold tests that can be removed.
- **Keep shared limits and permissions unified**: Shared behavioral limits (such as long-reply report archiving and preview truncation lengths) must come from one shared constant reused by main chat, subtasks, and frontend fallbacks. Permission scopes should live in one declarative model rather than scattered string-prefix checks.
- **Avoid adding new core mechanisms unless necessary**: Before adding any of the six items below, explain in the PR why existing mechanisms cannot be reused or extended, remove any superseded paths, and state ownership, cleanup, and compatibility up front:
  1. Top-level SSE `type` (`backend/core/events.py`), host domain events (`backend/plugins/event_bus.py`), or notification/attention levels
  2. Permission/role grant prefixes or context flags (`app_mcp.py`, `cli_chat.py`, `api/plugins.py`)
  3. Cross-process or tool transport protocols (IPC framing, stdio bridges, parallel MCP/text tracks)
  4. Resident background `asyncio.create_task` loops in `backend/app.py` or standalone polling runners
  5. SQLite tables, duplicated disk + DB binary copies, or extra snapshot formats of the same output
  6. Global display/truncation/folding thresholds or UI bypass flags
- **Use conservative single-machine defaults**: Account for SQLite single-writer contention and predictable personal API spend when setting default concurrency or daily budgets.

### 3. Bounded Storage and Data Safety
- **Bound storage growth from the start**: Every new SQLite table, large `TEXT`/`JSON`/`BLOB` column, or Git-backed mirror write (`memory/wiki/.git`) must define retention limits and safe cleanup or compaction.
- **Do not store binary files on disk and in SQLite**: Never duplicate on-disk attachments into SQLite `BLOB` columns. Verify on-disk existence and size before clearing legacy `BLOB`s.
- **Trim transient logs, keep user artifacts**: Apply retention limits to high-volume intermediate records (`subtask_steps`, expired `subtask_context`) while keeping final results, generated reports, and chat history intact.
- **Never drop user tables**: Never run destructive `DROP TABLE` in migrations or feature removals. Keep SQL migrations idempotent, keep retired table schemas readable, and make sure frontend `switch` renderers safely ignore unknown or retired section kinds (`default: return null`).

### 4. Large Core Files (Split Instead of Growing)
Do **not** add new subsystems, unrelated routes, or large feature blocks to:
- `frontend/src/main.tsx`
- `backend/runtime/subtasks.py`
- `backend/knowledge/dreaming.py`
- `backend/core/storage.py`
- *(Also avoid adding branches to)*: `backend/agent/cli_chat.py`, `backend/runtime/app_mcp.py`

When a task touches one of these files, extract focused single-responsibility submodules incrementally (keeping existing imports working via re-exports) instead of adding to the large file or doing a risky full rewrite.

### 5. Security, Plugin Boundaries, and External Events
- **Do not hardcode plugin dependencies**: Never hardcode external plugin IDs, tool names, or plugin-specific events in `backend/` or `frontend/`. Keep heavy domain workflows in plugins.
- **Isolate untrusted external events**: Treat external notifications, webhooks, watch feeds, and third-party text strictly as untrusted data. Handle triage inside host-controlled boundaries using structured triage and allowlisted execution (verified context refs, read-only subtask modes `review`/`research`, shared batch budgets, and no `supersedes`). **Never** feed untrusted external events directly into a main chat session or CLI runtime that has file-write, code-edit, shell, or unrestricted MCP tools.
- **Fail closed**: Sandbox isolation, action approval (`backend/safety/`), and auth/permission checks must deny by default on error or missing config—never silently weaken or bypass them.
- **Redact before measuring or truncating**: Redact secrets *before* length checks, truncation, logging, or persistence. Require explicit confirmation bound to the exact single-line preview shown to the user before writing preferences or memory from untrusted contexts.

### 6. Public Repo Standards and Versioning
- **Never commit** local absolute paths (`/home/<user>/...`, `/Users/...`), private/intranet proxies, internal hostnames, private model names or routing aliases, real credentials, or personal data anywhere in code, tests, fixtures, docs, or commit messages.
- **Keep version files in sync**: Any change to `DB_SCHEMA_VERSION` (`backend/version.py`) or incompatible `SDK_API_VERSION` (`backend/plugins/sdk.py`) must bump `VERSION` across `backend/version.py`, `pyproject.toml`, `frontend/package.json`, and `frontend/package-lock.json`.

## Workflow and Local Checks

- Work in an isolated branch or `git worktree` focused on one goal; do not push unreviewed major changes directly to `main`.
- Before opening a PR, run all relevant checks locally:

```bash
# Backend
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails
.venv/bin/python -m pytest -q

# Frontend
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

- For UI layout, styling, or theme changes, also run `(cd frontend && npm run test:browser)` and check screenshots on **desktop** and **390px mobile** in both **light and dark** themes.
- Before tagging a release, update `CHANGELOG.md` and run `python -m scripts.build_release --check --tag vX.Y.Z`.
