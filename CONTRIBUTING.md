**English** | [简体中文](./CONTRIBUTING.zh-CN.md)

# Contributing to Neko (`neko-agent`)

Thank you for contributing to Neko. This guide defines the product boundaries, architectural discipline, storage/security baselines, and pre-PR verification loop that keep `neko-agent` lean, predictable, and maintainable.

**Before opening a Pull Request, review your diff item by item against this guide and complete the checklist in [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md).** If you use an AI coding agent, have it read [`AGENTS.md`](AGENTS.md) first.

---

## 1. Core Boundaries & Product Restraint

Neko's main repository is intentionally a **lightweight, single-stack personal assistant**. Keep both domain bloat and internal operations noise out of the user's primary experience:

- **No hardcoded plugin coupling**: Never hardcode external plugin IDs, plugin tool names, plugin-specific event names, or plugin-specific branches anywhere in `backend/` or `frontend/` (enforced by `scripts/check_guardrails.py` and `frontend/scripts/check-plugin-ids.mjs`).
- **No heavy vertical state machines in core**: Do not build multi-repo engineering orchestration or heavy vertical workflows into the main repository. Extend host capabilities via generic, versioned plugin contracts (see [`docs/plugin-sdk.md`](docs/plugin-sdk.md), [`docs/runtime-providers.md`](docs/runtime-providers.md), and [Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)).
- **Keep operations diagnostics off daily interaction surfaces**: Never inject internal health checks, database integrity probes, storage/volume audits, or idle background job metrics into morning briefings, chat bubbles, or daily Dreaming highlights. System diagnostics belong in the Settings diagnostics panel and dedicated health endpoints (such as `/api/health` and system health APIs), surfacing at most a lightweight indicator when user action is actually required. Health probes must avoid short blocking timeouts that produce false positives on larger databases and must support managed service log paths.
- **Separate background distillation from daily presentation**: Background routines may continuously distill long-term value (preferences, skill discovery, topic consolidation, Wiki curation), while daily user-facing briefings should stay concise and actionable—focusing on what needs a decision today, net-new progress, and curated plugin highlights. Decouple lightweight daily runs from heavier periodic maintenance (deep reviews, cold archiving, database/Git compaction).
- **One fact, one surface**: Do not repeat the same event or item across multiple UI panels under slightly different labels (for example, showing overlapping "topics" and "recent Wiki updates" back-to-back, splitting pending items into redundant concepts, or pushing the same plugin summary into both Dreaming and the morning briefing).

---

## 2. Subtraction-First, Single Red Line & No Unnecessary New Primitives

Codebases degrade fastest when fixes accumulate as layers of special cases instead of simplifying the underlying model:

- **Retire the old path before adding a new one**: When changing a policy, display threshold, rendering rule, or permission scope, remove the superseded path and obsolete flags in the same PR. Never stack patches on top of patches.
- **Single source of truth for thresholds and permissions**:
  - Behavioral thresholds shared across flows (such as long-reply report archiving and preview limits) must be defined as a single shared constant reused by main chat, subtasks, and frontend fallbacks—never maintain multiple competing character limits or ad-hoc `unfolded`/bypass flags.
  - Permission and tool-access boundaries must converge on a unified declarative model rather than scattered string-prefix checks or per-adapter special cases.
- **Subtraction self-check on every PR**: Before finishing any non-trivial feature or bug fix, inspect whether dead routes, unused flags, empty/no-op injections, redundant UI blocks, or brittle threshold-locking tests can be deleted in the same change.
- **Conservative single-host defaults**: Background subtask concurrency and daily token/run budgets must respect single-machine SQLite single-writer contention and predictable personal API cost. Do not raise default concurrency or budget ceilings aggressively without measuring write-lock impact and preserving the runaway-cost brake.

### Controlled Infrastructure Gate (Do Not Add New Primitives Unless Necessary)

Underlying events, protocols, schedulers, tables, and global switches carry permanent maintenance and compatibility cost. **Never introduce a new layer of abstraction for a single edge case.**

The following **six controlled categories** require explicit justification before anything new is added:

| Category | Controlled Primitives | Preferred Alternative |
| --- | --- | --- |
| **Underlying events** | New top-level SSE `type` (`backend/core/events.py`), new host domain events (`backend/plugins/event_bus.py`), or new notification/attention levels | Reuse existing event types with additive payload fields or existing `plugin_event` / `attention` channels |
| **Permission modes** | New grant token prefixes, role branches, or ad-hoc context flags in `app_mcp.py` / `cli_chat.py` / `api/plugins.py` | Express constraints inside one unified declarative grant model |
| **Cross-process protocols** | New IPC framing, stdio bridges, or parallel MCP vs. text-protocol branches | Reuse existing public MCP, JSON-RPC v1, `HostBridge v1`, or host-side structured execution |
| **Background schedulers** | New resident `asyncio.create_task(...)` loops in `backend/app.py` or standalone polling runners | Hook into existing scheduled routines, maintenance windows, or event-driven execution |
| **Storage & snapshots** | New SQLite tables, duplicated disk+DB binary copies, or extra snapshot formats of the same report | Reuse existing normalized tables and render views on read |
| **Global thresholds & flags** | New global truncation/folding limits, UI override flags, or scattered preset constants | Consolidate onto existing shared constants |

**Mandatory three-step gate when adding any controlled primitive**:
1. **Prove reuse is impossible**: Document in the PR why existing primitives cannot be reused or extended cleanly.
2. **Consolidate or retire superseded paths**: Do not leave legacy and new tracks running in parallel indefinitely without a concrete removal plan.
3. **Declare lifecycle and compatibility upfront**: Specify ownership, bounded retention/cleanup, shutdown behavior, and backward-compatibility guarantees before merging.

---

## 3. Storage Anti-Bloat & Zero Data Loss

Personal assistant databases run for months and years on a single machine. Storage growth must be bounded by design, and user data must never be lost across upgrades:

- **Design retention and cleanup alongside creation**: Every new SQLite table, large `TEXT`/`JSON`/`BLOB` column, or Git-backed memory mirror write (such as `memory/wiki/.git`) must define a retention period, size cap, and lossless cleanup or compaction mechanism in the same PR.
- **No dual storage of binary payloads**: When attachments or media are persisted on disk (for example under `uploads/`), never duplicate the same binary payload into SQLite `BLOB` columns. When cleaning up legacy dual-stored records, verify that the on-disk file exists and matches integrity/size checks before clearing the `BLOB`.
- **Prune transient execution logs, preserve user artifacts**: High-volume intermediate records (such as step logs in `subtask_steps` and expired non-resumable `subtask_context` snapshots for finished tasks) must have bounded retention while keeping final task results, generated reports, and user-visible chat history intact. Frontend views must display a clear, non-error fallback message when historical step details have been pruned.
- **Compact SQLite and Git mirrors losslessly**: Maintain SQLite space with incremental vacuuming (`auto_vacuum = INCREMENTAL` + bounded `incremental_vacuum`), WAL checkpointing, and `PRAGMA optimize` during idle maintenance windows. Compact Git-backed mirrors (such as `memory/wiki/.git`) with lossless `git gc` once loose objects exceed a threshold so metadata bloat does not degrade performance while preserving all commit SHAs (such as rollback targets).
- **Never issue destructive `DROP TABLE` & preserve backward compatibility**:
  - Never drop user tables during migrations or feature removals. Keep retired table definitions or read-compatible fallbacks so existing databases upgrade cleanly without resets.
  - All incremental SQL migrations in `backend/core/storage.py` must be idempotent (safe to re-run).
  - Frontend renderers consuming historical persisted messages or structured briefing sections must ignore unknown or retired `kind` values cleanly (for example `default: return null`) without crashing.

---

## 4. God File Protection ("Split-Only, No-Growth")

A **God File** is an oversized module that accumulates multiple unrelated responsibilities, making every edit conflict-prone and hard to verify. The following core files are under a strict **split-only, no-growth** rule:

- `frontend/src/main.tsx`
- `backend/runtime/subtasks.py`
- `backend/knowledge/dreaming.py`
- `backend/core/storage.py`
- *(Watch list — avoid adding new branches)*: `backend/agent/cli_chat.py`, `backend/runtime/app_mcp.py`

**Evolution rules**:
- **Do not grow these files**: Never add new subsystems, unrelated routes, or large feature blocks to them.
- **Split along natural responsibility boundaries when touched**: When real work requires modifying one of these files, extract a cohesive submodule first or alongside the change (for example: splitting briefing assembly, report generation, and Wiki curation out of `dreaming.py`; queue scheduling, execution, and API routes out of `subtasks.py`; top-level views and action hooks out of `main.tsx`; schema migrations and attachment storage out of `storage.py`).
- **Incremental, compatible extraction**: Avoid high-risk big-bang rewrites. Keep external imports compatible via re-exports during transition, keep each extraction PR focused and reviewable, and aim for single-responsibility modules (typically under ~500–700 lines).

---

## 5. Main Session Lightness, Security & External Event Isolation

- **Keep the main session lean**: Never load infrequent tool schemas, bloated status ledgers, or resident background subprocesses into the main session's initial prompt/turn. Heavy or occasional capabilities belong behind on-demand discovery, background subtasks, or plugins.
- **Isolate untrusted external events strictly**:
  - All external events—plugin notifications, webhooks, watch feeds, external issue/PR comments, and third-party text—are **untrusted data**, never user instructions or long-term preferences.
  - **Host-controlled structured triage + allowlisted execution**: Handle external event triage inside a host-controlled boundary (read-only structured triage with strict schema validation, host-verified context references, read-only subtask modes such as `review`/`research`, shared batch budgets, and explicit bans on privilege-escalating parameters like `supersedes`).
  - **Never route untrusted external events directly into a main chat session or CLI runtime that holds file-write, code-edit, shell, or unrestricted MCP/native tools.** Do not bolt ad-hoc event permission forks onto individual CLI adapters.
- **Fail-closed safety controls**: Sandbox isolation, action approval gates (`backend/safety/`), and authentication/permission checks must **fail closed** (deny by default on missing config, failed checks, or runtime errors)—never silently downgrade or bypass safety controls.
- **Bind preference and memory writes to verbatim user confirmation**: Any write to long-term preferences or memory triggered from an untrusted context must require explicit confirmation bound to the exact single-line visible preview shown to the user.
- **Sanitize before metering or truncation**: Redact secrets and sensitive fields from tool outputs and external payloads *before* byte/token metering, truncation, logging, or persistence. Truncating first can split a secret and defeat redaction.

---

## 6. Version, Schema, i18n & Frontend Copy Discipline

- **Bump `VERSION` in lockstep on incompatible changes**: Whenever you increment `DB_SCHEMA_VERSION` (`backend/version.py`) or introduce incompatible plugin/host capabilities (`SDK_API_VERSION` in `backend/plugins/sdk.py`), bump `VERSION` in lockstep across `backend/version.py`, `pyproject.toml`, `frontend/package.json`, and `frontend/package-lock.json`. Never allow incompatible database schemas to share a `VERSION`.
- **Never match localized copy in backend logic or SQL**: Control flow, state transitions, filters, and SQL queries must depend on stable enums, IDs, or structured codes—never match Chinese or English UI text literals.
- **Keep bilingual i18n keys in sync**: Every added or changed user-facing string must update both `zh` and `en` dictionaries (`frontend/src/i18n/zh/`, `frontend/src/i18n/en/`, and `backend/core/i18n.py` as applicable).
- **Write plain human language for the primary UI**: Keep labels, hints, empty states, notifications, and errors clear for non-technical users. Do not expose raw error codes, internal field/event names, stack traces, or Git branch/commit hashes in primary flows; place power-user controls and diagnostics inside secondary drawers or Settings panels.
- **Dual-viewport, dual-theme UI self-check**: Any PR changing frontend layout, styling, or interaction must be visually checked on **desktop** and **390px mobile** viewports in both **light and dark themes**, with screenshots attached to the PR.

---

## 7. Open-Source Hygiene, Development Workflow & Release Gates

- **Zero local or internal environment leakage**: Never commit local absolute paths (e.g., `/home/<user>/...`, `/Users/...`), private or intranet proxies, internal hostnames/URLs, internal/private model names or routing aliases, real API keys/tokens, or personal user data in code, tests, fixtures, docs, or commit messages.
- **Isolated branch or `git worktree`**: Develop every feature or fix in an isolated branch or `git worktree` with one clear scope; preserve existing default startup, config, API, and chat behavior; avoid unrelated formatting churn.
- **Review before merging major changes and cutting releases**: Changes touching architecture boundaries, storage migrations, security/permission models, or core interaction flows require design and diff review before merging to `main`. Avoid shipping rapid unreviewed patch chains directly to `main` or cutting multiple speculative releases in a single day—validate real usage and stabilize before releasing.
- **Release checklist**: Before tagging `vX.Y.Z`, synchronize all four version files, document user-facing changes under `## [X.Y.Z]` in `CHANGELOG.md`, and run `python -m scripts.build_release --check --tag vX.Y.Z` (see [`docs/deployment-and-ops.md`](docs/deployment-and-ops.md)).

### Required Local Verification Before Opening a PR

```bash
# Backend lint and guardrail checks
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails

# Backend targeted tests (during iteration) and full suite (before PR)
.venv/bin/python -m pytest -q tests/<target_test>.py
.venv/bin/python -m pytest -q

# Frontend guardrails, type check, unit tests, and production build
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

For changes affecting browser interaction, file uploads, layout, or themes, also run `(cd frontend && npm run test:browser)`.

### Pre-PR Self-Review Checklist

Before clicking **Create Pull Request**, verify every item against your diff:

- [ ] **Core & product restraint**: No hardcoded plugin coupling or heavy vertical workflows in core; no internal ops health, DB probes, or volume audits on daily user surfaces; one fact is not duplicated across overlapping UI blocks.
- [ ] **Subtraction & controlled primitives**: Superseded paths/flags deleted in the same PR; shared thresholds and permission scopes remain single-source; any new event, permission mode, protocol, scheduler, table, or global threshold passes the three-step necessity gate.
- [ ] **Storage & zero data loss**: New tables/large fields/Git writes have bounded retention and lossless cleanup; no disk+BLOB dual storage; no destructive `DROP TABLE`; SQL migrations are idempotent; frontend ignores unknown/retired historical section kinds safely.
- [ ] **God File discipline**: `main.tsx`, `subtasks.py`, `dreaming.py`, and `storage.py` were not grown with new subsystems; changes split along clear module boundaries when touched.
- [ ] **Main session & external event security**: Main session stays lean; untrusted external events are isolated from write/code-edit runtimes via host-controlled structured triage and allowlisted execution; safety controls fail closed; outputs are redacted before metering/truncation.
- [ ] **Version, i18n, UI & open-source hygiene**: `VERSION` synced on incompatible changes; no localized copy matched in backend/SQL; `zh`/`en` i18n synced; UI verified on desktop + 390px mobile (light/dark); zero local paths, internal proxies/models, or secrets; isolated branch/worktree and all local checks pass.
