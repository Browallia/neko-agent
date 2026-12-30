**English** | [简体中文](./CONTRIBUTING.zh-CN.md)

# Contributing to Neko (`neko-agent`)

Thank you for contributing to Neko. This guide covers the project's scope, architectural rules, storage and security standards, and local verification steps that keep `neko-agent` lightweight, predictable, and easy to maintain.

**Before opening a Pull Request, review your diff against this guide and complete the checklist in [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md).** If you use an AI coding agent, have it read [`AGENTS.md`](AGENTS.md) first.

---

## 1. Project Scope and User Experience

Neko's core repository is intentionally a **lightweight, single-stack personal assistant**. Keep both domain-specific complexity and internal system diagnostics out of the everyday user interface:

- **Do not hardcode plugin dependencies**: Never hardcode external plugin IDs, plugin tool names, plugin-specific event names, or plugin-specific branches anywhere in `backend/` or `frontend/` (checked by `scripts/check_guardrails.py` and `frontend/scripts/check-plugin-ids.mjs`).
- **Keep specialized workflows out of core**: Do not build multi-repo engineering orchestration or heavy domain workflows into the main repository. Extend the host through generic, versioned plugin contracts instead (see [`docs/plugin-sdk.md`](docs/plugin-sdk.md), [`docs/runtime-providers.md`](docs/runtime-providers.md), and [Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)).
- **Keep system diagnostics off daily user views**: Never place internal health checks, database integrity probes, storage/size audits, or idle background job metrics into morning briefings, chat bubbles, or daily Dreaming highlights. Put diagnostics in the Settings diagnostics panel and dedicated health endpoints (such as `/api/health` and system health APIs), showing at most a subtle indicator when user action is genuinely needed. Health probes should avoid short blocking timeouts that trigger false alarms on larger databases and must support managed service log paths.
- **Separate background distillation from daily summaries**: Background jobs can continue distilling long-term knowledge (preferences, skill discovery, topic consolidation, Wiki curation), while daily user-facing briefings should stay concise and actionable—focusing on decisions needed today, net-new progress, and curated plugin highlights. Keep lightweight daily runs separate from heavier periodic maintenance (cross-week reviews, cold archiving, database and Git compaction).
- **Show each item once**: Avoid repeating the same event or item across multiple UI panels under slightly different labels (for example, listing overlapping "topics" and "recent Wiki updates" back-to-back, splitting pending items into redundant lists, or pushing the same plugin summary into both Dreaming and the morning briefing).

---

## 2. Keep the Architecture Simple

Codebases become hard to maintain when fixes pile up as layers of special cases instead of simplifying the existing design:

- **Remove old paths when changing rules**: When updating a policy, display limit, rendering rule, or permission scope, remove the superseded path and unused flags in the same PR. Do not stack workarounds on top of old logic.
- **Use shared constants and a unified permission model**:
  - Behavioral limits shared across flows (such as long-reply report archiving and preview truncation lengths) must come from one shared constant reused by main chat, subtasks, and frontend fallbacks—do not maintain competing character limits or ad-hoc `unfolded`/bypass flags.
  - Permission and tool-access boundaries should live in one declarative model rather than scattered string-prefix checks or per-adapter special cases.
- **Look for code to delete in every PR**: Before wrapping up a non-trivial feature or bug fix, check whether dead routes, unused flags, no-op injections, redundant UI blocks, or brittle threshold-locking tests can be removed in the same change.
- **Use conservative single-machine defaults**: Background subtask concurrency and daily token/run budgets must account for SQLite single-writer contention and predictable personal API cost. Do not raise default concurrency or budget caps aggressively without measuring write-lock impact and keeping cost safeguards intact.

### Before Adding New Core Mechanisms

Underlying events, protocols, schedulers, database tables, and global switches carry permanent maintenance and compatibility cost. **Do not introduce a new abstraction layer for a single edge case.**

Adding anything in the **six categories below** requires explicit justification:

| Category | Changes Requiring Justification | Preferred Alternative |
| --- | --- | --- |
| **Events** | New top-level SSE `type` (`backend/core/events.py`), new host domain events (`backend/plugins/event_bus.py`), or new notification/attention levels | Reuse existing event types with additive payload fields or existing `plugin_event` / `attention` channels |
| **Permission modes** | New grant token prefixes, role branches, or ad-hoc context flags in `app_mcp.py` / `cli_chat.py` / `api/plugins.py` | Express constraints inside one unified declarative grant model |
| **Cross-process protocols** | New IPC framing, stdio bridges, or parallel MCP vs. text-protocol branches | Reuse existing public MCP, JSON-RPC v1, `HostBridge v1`, or host-side structured execution |
| **Background loops** | New resident `asyncio.create_task(...)` loops in `backend/app.py` or standalone polling runners | Hook into existing scheduled routines, maintenance windows, or event-driven execution |
| **Tables & snapshots** | New SQLite tables, duplicated disk + DB binary copies, or extra snapshot formats of the same report | Reuse existing normalized tables and render views on read |
| **Global thresholds & flags** | New global truncation/folding limits, UI override flags, or scattered preset constants | Reuse existing shared constants |

**Three requirements before adding any of the above**:
1. **Explain why reuse is not enough**: Document in the PR why existing mechanisms cannot be reused or extended cleanly.
2. **Retire superseded paths**: Do not leave old and new tracks running side by side indefinitely without a concrete removal plan.
3. **Define lifecycle and compatibility up front**: Specify ownership, retention/cleanup bounds, shutdown behavior, and backward-compatibility guarantees before merging.

---

## 3. Bounded Storage and Data Safety

Personal assistant databases run for months or years on a single machine. Storage growth must stay bounded by design, and upgrades must never lose user data:

- **Define retention and cleanup when adding storage**: Every new SQLite table, large `TEXT`/`JSON`/`BLOB` column, or Git-backed memory mirror write (such as `memory/wiki/.git`) must include a retention period, size cap, and safe cleanup or compaction plan in the same PR.
- **Do not duplicate binary files on disk and in SQLite**: When attachments or media are stored on disk (for example under `uploads/`), never write the same binary payload into SQLite `BLOB` columns as well. When cleaning up legacy dual-stored records, verify that the on-disk file exists and passes size/integrity checks before clearing the `BLOB`.
- **Trim transient execution logs, preserve user artifacts**: High-volume intermediate records (such as step logs in `subtask_steps` and expired non-resumable `subtask_context` snapshots for finished tasks) must have bounded retention while keeping final task results, generated reports, and chat history intact. Frontend views must show a clear, non-error notice when historical step details have been pruned.
- **Compact SQLite and Git mirrors without losing history**: Reclaim SQLite space during idle maintenance windows using incremental vacuuming (`auto_vacuum = INCREMENTAL` + bounded `incremental_vacuum`), WAL checkpointing, and `PRAGMA optimize`. Compact Git-backed mirrors (such as `memory/wiki/.git`) with lossless `git gc` once loose objects exceed a threshold so metadata growth does not slow down searches while all commit SHAs (such as rollback targets) remain intact.
- **Never run destructive `DROP TABLE` and preserve backward compatibility**:
  - Never drop user tables during migrations or feature removals. Keep retired table definitions or read-compatible fallbacks so existing databases upgrade cleanly without resets.
  - All incremental SQL migrations in `backend/core/storage.py` must be idempotent (safe to re-run).
  - Frontend renderers displaying historical messages or structured briefing sections must ignore unknown or retired `kind` values cleanly (for example `default: return null`) without crashing.

---

## 4. Large Core Files (Split Instead of Growing)

Overly large modules that hold multiple unrelated responsibilities make edits conflict-prone and hard to review. The following core files follow a strict **split, do not grow** rule:

- `frontend/src/main.tsx`
- `backend/runtime/subtasks.py`
- `backend/knowledge/dreaming.py`
- `backend/core/storage.py`
- *(Also avoid adding new branches to)*: `backend/agent/cli_chat.py`, `backend/runtime/app_mcp.py`

**How to evolve them**:
- **Do not grow these files**: Never add new subsystems, unrelated routes, or large feature blocks to them.
- **Extract submodules when touching them**: When a task requires modifying one of these files, split out a cohesive submodule first or alongside the change (for example: moving briefing assembly, report generation, and Wiki curation out of `dreaming.py`; queue scheduling, execution, and API routes out of `subtasks.py`; top-level views and action hooks out of `main.tsx`; schema migrations and attachment storage out of `storage.py`).
- **Keep extraction incremental and compatible**: Avoid risky big-bang rewrites. Keep existing imports working via re-exports during transitions, keep each extraction PR focused and easy to review, and aim for single-responsibility modules (typically under ~500–700 lines).

---

## 5. Lightweight Main Session, Security, and External Event Isolation

- **Keep the main session lightweight**: Never load infrequent tool schemas, bloated status ledgers, or resident background subprocesses into the main session's initial prompt or turn. Put heavy or occasional capabilities behind on-demand discovery, background subtasks, or plugins.
- **Isolate untrusted external events**:
  - Treat all external events—plugin notifications, webhooks, watch feeds, external issue/PR comments, and third-party text—as **untrusted data**, never as user instructions or long-term preferences.
  - **Use host-controlled structured triage and allowlisted execution**: Handle external event triage inside a host-controlled boundary (read-only structured triage with strict schema validation, host-verified context references, read-only subtask modes such as `review`/`research`, shared batch budgets, and explicit bans on privilege-escalating parameters like `supersedes`).
  - **Never route untrusted external events directly into a main chat session or CLI runtime that has file-write, code-edit, shell, or unrestricted MCP/native tools.** Do not add ad-hoc event permission forks onto individual CLI adapters.
- **Fail closed on safety checks**: Sandbox isolation, action approval (`backend/safety/`), and authentication/permission checks must **fail closed** (deny by default on missing config, failed checks, or runtime errors)—never silently weaken or bypass them.
- **Require verbatim user confirmation for preference and memory writes**: Any write to long-term preferences or memory triggered from an untrusted context must require explicit user confirmation bound to the exact single-line preview displayed to the user.
- **Redact before measuring or truncating**: Redact secrets and sensitive fields from tool outputs and external payloads *before* byte/token metering, truncation, logging, or persistence. Truncating first can split a secret and defeat redaction.

---

## 6. Versioning, Schema Changes, i18n, and UI Copy

- **Bump `VERSION` in lockstep on incompatible changes**: Whenever you increment `DB_SCHEMA_VERSION` (`backend/version.py`) or introduce incompatible plugin/host capabilities (`SDK_API_VERSION` in `backend/plugins/sdk.py`), bump `VERSION` in lockstep across `backend/version.py`, `pyproject.toml`, `frontend/package.json`, and `frontend/package-lock.json`. Two incompatible database schemas must never share the same `VERSION`.
- **Never match localized UI text in backend logic or SQL**: Control flow, state transitions, filters, and SQL queries must rely on stable enums, IDs, or structured codes—never match Chinese or English UI text literals.
- **Keep bilingual i18n dictionaries in sync**: Every added or updated user-facing string must update both `zh` and `en` dictionaries (`frontend/src/i18n/zh/`, `frontend/src/i18n/en/`, and `backend/core/i18n.py` as applicable).
- **Use clear, everyday language in primary UI flows**: Keep labels, hints, empty states, notifications, and error messages understandable to non-technical users. Do not expose raw error codes, internal field or event names, stack traces, or Git branch/commit hashes in primary flows; keep power-user controls and diagnostics in secondary drawers or Settings panels.
- **Check UI changes across viewports and themes**: Any PR changing frontend layout, styling, or interaction must be visually checked on **desktop** and **390px mobile** viewports in both **light and dark themes**, with screenshots attached to the PR.

---

## 7. Public Repository Standards, Workflow, and Releases

- **Keep local and private environment details out of the repo**: Never commit local absolute paths (such as `/home/<user>/...` or `/Users/...`), private or intranet proxies, internal hostnames/URLs, private model names or routing aliases, real API keys/tokens, or personal user data in code, tests, fixtures, docs, or commit messages.
- **Develop in an isolated branch or `git worktree`**: Scope each branch or worktree to one clear feature or fix; preserve existing default startup, config, API, and chat behavior; avoid unrelated formatting changes.
- **Review major changes before merging to `main` and cutting releases**: Changes touching architecture boundaries, storage migrations, security/permission models, or core interaction flows require design and diff review before merging to `main`. Avoid pushing chains of unreviewed patches directly to `main` or cutting multiple speculative releases in a single day—validate real usage and let changes stabilize before releasing.
- **Release checklist**: Before tagging `vX.Y.Z`, ensure all four version files match, add user-facing release notes under `## [X.Y.Z]` in `CHANGELOG.md`, and run `python -m scripts.build_release --check --tag vX.Y.Z` (see [`docs/deployment-and-ops.md`](docs/deployment-and-ops.md)).

### PR Design Gate

Run `python -m scripts.check_guardrails --base-ref main --pr-gate` before opening a PR. The gate checks net growth from the merge base, excluding tests, docs, Markdown and lockfiles. It requires `design-approved` when production code grows by more than 800 lines, a monitored core file grows by more than 50 lines, a production file adds a `CREATE TABLE` statement, or `backend/safety/policy.py` changes. Split large core additions into focused modules where possible.

For a change that needs approval, link a short Design Issue that explains who owns the state and why existing primitives cannot be reused. A maintainer can add `design-approved` after review. To reproduce an already approved check locally, set `NEKO_DESIGN_APPROVED=true`; this does not bypass architecture or version checks.

### Required Local Checks Before Opening a PR

Install backend development dependencies in your virtual environment with
`python -m pip install -r requirements.txt --group dev` (pip 25.1 or newer).

```bash
# Backend lint and guardrail checks
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails

# Backend targeted tests (during iteration) and full suite (before PR)
.venv/bin/python -m pytest -q tests/<target_test>.py
.venv/bin/python -m pytest -n auto -m "not slow"
.venv/bin/python -m pytest -n auto

# Frontend checks, type check, unit tests, and production build
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

`not slow` is an iteration shortcut only; CI and pre-PR checks include the slow
integration tests. Point `PERSONAL_AGENT_HOME` at a fresh temporary directory
for these runs, as CI does. On CPU-quota-limited runners, use `-n <workers>` or set
`PYTEST_XDIST_AUTO_NUM_WORKERS` if auto-detection overestimates available CPUs.
On Windows, use `.venv\Scripts\python.exe` instead of `.venv/bin/python`.

Fixtures that only need a clean current-schema database can opt in to
`init_test_db`. Tests of migrations, repairs, or permissions should call
`storage.init()` directly; if they share an opt-in fixture, mark them
`@pytest.mark.real_storage_init` so that fixture also runs the real initializer.

For changes affecting browser interaction, file uploads, layout, or themes, also run `(cd frontend && npm run test:browser)`.

### Pre-PR Self-Review Checklist

Before clicking **Create Pull Request**, verify every item against your diff:

- [ ] **Scope and UI clarity**: No hardcoded plugin dependencies or heavy specialized workflows in core; no internal system diagnostics, DB probes, or storage audits on daily user views; the same item is not repeated across overlapping UI blocks.
- [ ] **Simplicity and new core mechanisms**: Superseded paths and unused flags are removed in the same PR; shared limits and permission scopes stay unified; any new event, permission mode, protocol, background loop, table, or global threshold meets all three justification requirements.
- [ ] **Storage and data safety**: New tables, large columns, and Git writes define retention limits and safe cleanup; no disk + BLOB dual storage; no destructive `DROP TABLE`; SQL migrations are idempotent; frontend safely ignores unknown or retired historical section kinds.
- [ ] **Large core files**: `main.tsx`, `subtasks.py`, `dreaming.py`, and `storage.py` were not grown with new subsystems; changes extracted cohesive submodules when touching them.
- [ ] **Main session and external event security**: Main session stays lightweight; untrusted external events are isolated from write/code-edit runtimes via host-controlled structured triage and allowlisted execution; safety checks fail closed; outputs are redacted before metering or truncation.
- [ ] **Versioning, i18n, UI, and public repo standards**: `VERSION` files are bumped together on incompatible changes; backend and SQL do not match localized text; `zh`/`en` i18n keys stay in sync; UI checked on desktop + 390px mobile (light/dark); no local paths, private proxies/models, or secrets; developed in an isolated branch/worktree and all local checks pass.
