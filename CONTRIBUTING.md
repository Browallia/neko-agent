**English** | [简体中文](./CONTRIBUTING.zh-CN.md)

# Contributing to Neko (`neko-agent`)

Thank you for contributing to Neko. This guide documents the architecture boundaries, engineering baselines, and pre-PR self-review loop that keep the main repository lightweight, reliable, and maintainable.

**Before opening a Pull Request, please review your diff item by item against this guide and complete the checklist in [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md).**

---

## 1. Architecture Boundary Red Lines

Neko's main repository is intentionally a **lightweight, single-stack general personal assistant**. Keep domain bloat out of core:

- **No hardcoded plugin coupling**: Never hardcode specific plugin IDs, plugin tool names, plugin-specific event names, or plugin-specific branches anywhere in `backend/` or `frontend/`.
- **No heavy domain state machines in core**: Do not build multi-repo R&D orchestration state machines or heavy vertical business workflows into the main repository. Heavy domain logic belongs in plugins (see [`docs/plugin-sdk.md`](docs/plugin-sdk.md), [`docs/runtime-providers.md`](docs/runtime-providers.md), and [Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)) via generic, capability-driven plugin protocols.
- **Generic host contracts only**: When extending host capabilities for plugins, design reusable primitives with clear versioning and backward compatibility—not one-off hooks for a single plugin.

---

## 2. Main Session Lightness & Security Baseline

- **Keep the main session lean**: Never stuff non-essential tool schemas, bloated system prompts, or resident background subprocesses into the main session's initial turn / first screen. Infrequent or heavy tools must be loaded on demand, delegated to background subtasks, or provided by plugins.
- **No silent security degradation**: Sandbox isolation, action approval gates (`backend/safety/`), and authentication/permission checks must fail closed. Never silently downgrade or bypass safety controls when a config, dependency, or runtime check fails.
- **No personal environment leakage**: Never commit local absolute paths (e.g., `/home/<user>/...`, `/Users/...`), personal proxies, intranet hosts/URLs, real API keys, tokens, or private user data in code, tests, fixtures, or docs.
- **Sanitize before metering or truncation**: Tool outputs and external payloads must be redacted/sanitized for sensitive data *before* size/token metering, truncation, logging, or persistence. Truncating first can split secrets and bypass redaction.

---

## 3. Version, Schema & Internationalization Discipline

- **Bump `VERSION` on incompatible changes**: Whenever you increment `DB_SCHEMA_VERSION` (`backend/version.py`) or introduce incompatible plugin/host capabilities (`SDK_API_VERSION` in `backend/plugins/sdk.py`), you must bump `VERSION` in lockstep with `pyproject.toml`, `frontend/package.json` and `frontend/package-lock.json`. Never allow two incompatible database schemas to coexist under the same `VERSION`.
- **Idempotent, backward-compatible SQL migrations**: Incremental schema updates (such as adding columns or indexes in `backend/core/storage.py`) must be idempotent and compatible with older databases without forcing a destructive reset.
- **Never match localized copy in backend logic or SQL**: Backend control flow, filtering, and SQL queries must depend on stable enums, IDs, or structured codes—never match Chinese or English UI text literals.
- **Keep bilingual i18n keys in sync**: Every user-facing string added or modified must update both `zh` and `en` dictionaries (`frontend/src/i18n/zh/`, `frontend/src/i18n/en/`, and `backend/core/i18n.py` as applicable). Do not leave missing keys or mixed-language fallbacks.

---

## 4. Frontend & Copywriting Discipline

- **Write for ordinary users**: Use clear, plain human language in labels, hints, empty states, notifications, and errors.
- **Keep engineering internals off the main screen**: Do not expose raw error codes, internal field/event names, stack traces, or git branch/commit hashes in primary user flows. Fold power-user controls and diagnostic details into secondary drawers or collapsible panels.
- **Visual self-check for UI changes**: Any PR modifying frontend layout, styling, or components must be checked on both **desktop** and **390px mobile** viewports in both **light and dark themes**, with screenshots attached to the PR.

---

## 5. Development Workflow & Pre-PR Self-Review Loop

- **Work in an isolated branch or `git worktree`**: Keep changes focused on one clear scope; avoid unrelated formatting churn.
- **Preserve default paths**: Do not break existing default startup, configuration, API, or chat path behavior.
- **Run local checks before opening a PR**:

```bash
# Backend lint
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails

# Backend targeted tests (while iterating) & full test suite (before PR)
.venv/bin/python -m pytest -q tests/<target_test>.py
.venv/bin/python -m pytest -q

# Frontend type-check, production build, and unit tests
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

If your change affects browser interactions, uploads, or theme flows, also run `(cd frontend && npm run test:browser)`.

### Pre-PR Self-Review Checklist

Before clicking **Create Pull Request**, verify every applicable item on your own diff:

- [ ] **Architecture boundary**: No hardcoded plugin IDs, plugin tool names, plugin-specific event names, or heavy domain orchestration state machines added to the main repo.
- [ ] **Main session & security**: No unnecessary tool schemas or resident subprocesses added to the main session; no silent downgrade of sandbox/approval/auth; no personal paths, proxies, intranet configs, or secrets committed; tool outputs are sanitized before metering/truncation.
- [ ] **Version, schema & i18n**: `VERSION` bumped if `DB_SCHEMA_VERSION` or incompatible plugin capabilities changed; SQL migrations are idempotent and backward-compatible; no backend logic or SQL matching localized text literals; `zh` and `en` i18n keys updated in sync.
- [ ] **Frontend & copy**: Primary UI uses plain human language without internal fields/error codes/hashes; power-user items are tucked into secondary drawers; UI changes verified with desktop + 390px mobile (light & dark) screenshots.
- [ ] **Quality & compatibility**: Developed on an isolated branch/worktree; existing default behavior preserved; `ruff`, targeted/full `pytest`, `tsc`, and `npm run build` all pass locally.
