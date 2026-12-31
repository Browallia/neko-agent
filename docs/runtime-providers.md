# Runtime provider plugins (host 1.1+)

A trusted Python plugin can export `RuntimeProvider` instances through `PluginBase.get_runtime_providers()`. Declare `runtime_provider`, permission `runtime:provider` and `min_pa_version: "1.1.0"`. Each instance supplies a stable, non-reserved ID, a capability descriptor, an async model catalog and health probe, and a `RuntimeAdapter` or `FunctionRuntimeAdapter`. Keep network I/O out of descriptors and runner construction.

The host refreshes model/health snapshots asynchronously. Synchronous settings, route and tool lookups never call a plugin's network methods. Notify the host after changing the instance list with `await ctx.notify_providers_changed()`. To request a fresh snapshot of one of your own instances, use `await ctx.refresh_runtime_provider(id)`. Disabled, uninstalled and circuit-broken providers are removed from routing. Auto-routing does not implicitly add plugin endpoints to its fallback list.

Background summarization uses configured HTTP routes. Post-turn organization and automatic Wiki ingestion also prefer HTTP, but may use an isolated CLI call when no HTTP auxiliary route is available. External triggers do not get this fallback. To opt a provider into auxiliary jobs, set `ProviderCapabilities(supports_auxiliary=True)` with user consent. `supports_main_chat` and `supports_subtasks` alone do not opt in. CLI profiles also require a CLI-enabled caller.

Auxiliary consent defaults to false. Higher `aux_priority` comes first, followed by lower `cost_class` and faster `latency_class` (neutral by default). `aux_timeout_sec` defaults to 10 seconds and cannot extend the caller's deadline. Manifest `runtime_providers` can override ranking and timeout hints or disable auxiliary use, never grant it to an opted-out instance. After two consecutive failed snapshot refreshes the host suppresses new probes and skips that auxiliary route for ten minutes. Other routes and explicit foreground choices retain their own health state.

`secrets:own` supplies a scoped `ctx.secret_vault` for dynamic credential names. Keep only references in configuration. A plugin with `runtime:codex_profile` can request an isolated CLI adapter using `ctx.codex_profiles.create_adapter(CodexProfileSpec(...))`; declare `supports_codex_profile: true` in `runtime_providers`. The host writes its own TOML and catalog, starts the CLI, and injects credentials at process creation. Do not pass CLI flags, environment dictionaries, raw TOML or credentials in the spec. Profiles require a locally installed CLI that supports the selected wire protocol. In-process plugins are trusted code, not a Python security sandbox.

`GET /api/providers/custom` returns public metadata and `POST /api/providers/{provider_id}/refresh` refreshes a registered provider. Use `PUT /api/settings` with `main_provider` and `provider_models: {"my-gateway": "sample"}` to remember a selection. Subtasks use `target_provider` and `target_model` as before.

For cross-repository integration tests set `NEKO_TEST_PLUGIN_REPO` to a companion plugin registry checkout. Set `NEKO_TEST_CODEX_BIN` to opt into tests of a real installed CLI against a temporary loopback Responses server. No production credentials or services are needed.

To check native Codex instruction and skill discovery, run this from the host checkout with the test environment activated.

```sh
NEKO_TEST_CODEX_BIN="$(command -v codex)" python -m pytest -q tests/test_codex_profile_runner.py -k installed_codex
```

The tests inspect the request received by the local server. A read-only task sees the source checkout's current instructions. An isolated write task sees the committed version. Both discover the repository skill and selected profile context without importing the separate personal `AGENTS.md`. See [configuration and scope](deployment-and-ops.md#codex-子任务的项目约定与技能).

## Native GitHub Copilot CLI (ACP v1)

Install `@github/copilot` on the host, or set `bin` in `[runtimes.copilot]` to the executable. Neko runs `copilot --acp` over stdio. Login, health checks, and execution use the same private `COPILOT_HOME`: `$AGENT_HOME/native/copilot` by default, overridable via `PERSONAL_AGENT_COPILOT_HOME` or `[runtimes.copilot].copilot_home`. Neko does not import accounts or tokens from `~/.copilot/config.json` or share your personal CLI sessions. Signing in with a plain `copilot login` in an unrelated shell is not sufficient.

After installing or repairing the CLI or changing model access on GitHub, use **Check again** in **Models & limits**. This bypasses both executable discovery and account-check caches, even if Copilot was already ready. Concurrent clicks share one check. If an automatic check was already running, Neko finishes it before checking again. Opening the panel and polling for a result use the cache.

Background lookups cache the executable path for up to ten seconds. Readiness requests refresh the catalog in the background once the 30-second probe cache expires; a same-account readiness result stays usable for up to 60 seconds, including during **Check again**. This is traffic-driven, not a timer. Changes to readiness or the catalog refresh connected browsers even after the panel closes. When the available model list changes, the main Copilot process retires after any active turn; unchanged lists keep it warm.

On Windows, use native `copilot.exe` or the official npm package. Neko never executes `.cmd` or `.bat` files. It verifies the shim, package entry point, Node executable and their installation directories before launching the resolved command directly. The default inherit-only `CREATOR OWNER` entry on `Program Files` directories is supported. This exception never applies to files or to write grants for other unprivileged accounts. If the shim cannot be verified, set `[runtimes.copilot]` → `bin` to a trusted native executable.

- **Local browser**: If Neko’s host can open a browser, start sign-in from **Models & limits** on that host. Complete the GitHub prompt, then check the account status.
- **Remote host / device code**: Copy the command shown in **Models & limits**, including its `COPILOT_HOME` assignment. Run it in a terminal as the Neko service user on that host (PowerShell on Windows). Follow the CLI’s instructions and enter its device code on GitHub in a browser on a trusted device. Use the same home when signing out.
- **Unattended service**: Supply `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` through the service environment and restart Neko. Use a token authorized for Copilot. Do not put it in the displayed command, this repository, or the web UI.

Neko reports Copilot ready only after ACP v1 initialization and a valid `session/new`, then closes the probe session. Automatic routing and diagnostics share the same account-specific check. If readiness is unknown or expired, routing starts a background refresh and uses another available runtime without waiting. Usage totals (AI Credits and Premium requests) are local cumulative counters, not remaining subscription quota. They cannot trigger automatic quota fallback.

Before Copilot supplies its model catalog, the only built-in choice is `auto`. Neko restores the last catalog from the configured Copilot home on startup. Partial model updates retain known capabilities for models still listed. Named models require explicit image support in their metadata, and the live connection must accept images. `auto` requires a confirmed image-capable connection, never just a cached catalog. Session setup calls time out even on tasks with no overall deadline. If Copilot rejects the requested long context, Neko stops before sending the prompt instead of using the default context silently. If a saved session cannot switch back to the default context, Neko starts a new session unless resuming the original is required.

Neko strips terminal formatting and control characters and redacts credentials before caching model descriptions or displaying MCP tool names and arguments. Argument values labeled as credentials are hidden even when short.

Keep this home dedicated to Neko. Neko removes saved workspace trust and inline MCP server declarations from its isolated configuration. It refuses to start with a separate `mcp-config.json`, external plugins, hooks, or permission overrides in that home. Move these out of the isolated home rather than enabling workspace trust. Built-in MCP servers are disabled; only the scoped `neko_app` server can be attached.

Tool-disabled turns expose no native tools, including file reads. Read-only turns restrict native tools to reading and searching, deny sensitive file patterns, and apply Neko’s safety policy to permission requests. `ApprovalBroker` grants single-use approvals for L1 and L2. Unsolicited forms are declined when no interactive responder is connected.

Queued messages and live steers are delivered in order, with `session/cancel` and a new prompt for older CLIs. A rejected follow-up stays pending. If the connection drops before confirmation, check the result before retrying: Neko won’t automatically replay a possibly executed request. A reply that reaches the output limit is saved as incomplete. Resume uses `session/load` only; if ACP is unavailable, Neko fails rather than switching to an unconstrained CLI mode.

## Background task progress

Subtask list, detail and replay responses include `latest_milestone` (one line, or `null`). The execution endpoint also includes `milestones` (in chronological order for the current attempt) and `execution_trace` (grouped operation labels, duration and failure state; no tool output). Existing fields are unchanged. The existing `subtask_progress` SSE notification invalidates these snapshots, including after reconnect; it carries no text.

The worker accepts a completed public update through the existing runtime `progress` event with `meta.phase` set to `commentary` or `intermediate`. Codex and its profiles use the completed agent-message phase. Claude uses public text in tool-bearing assistant messages; AGY accepts completed, explicitly marked phase updates when present. Copilot, DSH, HTTP, Ollama and plugin runtimes without an explicit phase show their available status and tool history. Unmarked deltas, thoughts and tool output are not milestones. The host redacts and bounds the text before saving it as a step, keeps at most 40 milestones per task, and applies existing step cleanup. Milestones do not consume the execution step budget.
