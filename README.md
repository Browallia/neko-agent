<div align="center">

**English** | [简体中文](./README.zh-CN.md)

<img src="frontend/src/assets/avatar.png" alt="Neko Logo" width="88" />

# Neko

**Self-hosted, open-source Personal Agent and local AI workbench**

Learns your preferences and working rules from everyday conversations. Keeps a fast, lightweight main chat for live decisions while orchestrating heavy work asynchronously across multiple models in the background, and distills long-term memory into a local Living Wiki and knowledge graph.

<sub><em>Neko (cat): quiet and independent—stays out of your way until needed, moves complex tasks forward in the background, and learns your habits over time. Hand it to Neko and clear your head.</em></sub>

[![Release](https://img.shields.io/github/v/release/Browallia/neko-agent)](https://github.com/Browallia/neko-agent/releases/latest)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?logo=react&logoColor=111)](frontend/package.json)
[![Plugins](https://img.shields.io/badge/Plugins-neko--plugins-d97757)](https://github.com/Browallia/neko-plugins)

[Features](#features) · [Plugins](#plugins) · [Quick Start](#quick-start) · [Updates](#updates) · [Ops Guide](docs/deployment-and-ops.md) · [Changelog](CHANGELOG.md)

<br />

<img src="assets/screenshots/hero-showcase-en.webp" alt="Neko dual-device view: desktop main chat on the left, dark full-screen iPhone PWA on the right" width="100%" />

<sub>Desktop main chat and iPhone PWA side by side · Captured from a local v1.5.0 build with fictional demo data.</sub>

</div>

---

## Features

### A Personal Agent That Learns How You Work

Neko is not a stateless chat wrapper. It is a **Personal Agent** that adapts to your workflow through ordinary conversation and feedback:

- **Continuous preference learning**: Background context, collaboration habits, output preferences, and model-routing rules expressed in daily chats are maintained as plain, editable local Markdown files (`memory/profile.md`, `memory/behavior.md`, and `memory/instructions.md`)—no manual system-prompt wrangling.
- **Applied end to end**: Saved rules and routing preferences take effect by default in both the main chat and background sub-task dispatch (for example, routing code edits, deep analysis, or quick tasks to your preferred runner and model).
- **Transparent provenance & conflict checks**: When a new request conflicts with a saved preference, Neko asks how to handle it via an inline confirmation card (one-time exception, keep the rule, or update memory). You can trace any memory back to its source conversation, inspect its edit history, roll it back in one click, and rely on built-in guards that stop external content from writing into memory. Compact citation capsules under replies show which memories and Wiki notes were actually used, and periodic reviews surface stale entries before they drift.

### Lightweight Main Chat & Asynchronous Background Orchestration

- **Non-blocking main chat**: A single main thread stays focused on live Q&A, context steering, and key decisions. Time-consuming work—code edits, test runs, read-only reviews, and multi-step research—runs asynchronously in the background.
- **Concurrency & dependency pipelines**: Independent sub-tasks run concurrently (capped by `SUBTASK_CONCURRENCY`), while dependent steps declare upstream relationships to chain automatically into pipelines. The sub-task board groups work by explicit dependencies with full status and reports.
- **Role-aware handoffs**: Tasks and continuations share one DAG. In a build → review → rework → re-review cycle, the implementer and reviewer keep separate sessions. Returning to the same provider, model and role can automatically `resume` the native session with the latest handoff. The Pipeline timeline can draft a follow-up or independent review. [Worktrees and baselines](docs/subtask-workspaces.md)
- **In-task follow-ups & mid-run steering**: Open any sub-task card to continue the conversation in its own context without cluttering the main thread. While a task is running, follow-ups default to `queue` mode (wait for the current step to finish) and can switch to `steer` mode to redirect mid-step; completed tasks retain their code and reasoning context for further iteration.
- **Interactive confirmations & safety boundaries**: When a background job needs a decision or touches a high-risk operation, it surfaces an inline confirmation or risk-approval card in the main chat—confirmable directly in-card with cross-device duplicate-submission protection. Host-side checks handle sensitive text on return and gate actions by risk tier (you should still avoid putting secrets in prompts, logs, or reports).

<p align="center">
  <img src="assets/screenshots/tide-subtask-board-en.webp" alt="Sub-task orchestration board showing dependency pipelines, concurrent dispatch, multi-model routing, and execution reports" width="100%" />
</p>

### Layered Memory & Living Wiki

To keep main-chat latency low while preserving continuity across weeks and topics, Neko uses a four-layer local memory architecture with on-demand retrieval instead of stuffing raw history into every prompt:

| Memory Layer | Local Storage | Assembly & Retrieval Strategy |
| --- | --- | --- |
| **Long-term rules & profile** | `memory/behavior.md`, `memory/instructions.md`, `memory/profile.md` | Rules and routing preferences live in a stable system prefix (friendly to prompt caching). Profile entries are injected by relevance within a character budget, local models only by default (cloud opt-in). |
| **Short-term chat & compacted summaries** | Local SQLite messages table, `session_compactions` (mirrored to `memory/session_summary.md`) | Keeps recent turns verbatim and compacts long conversations in three stages so multi-day threads stay coherent without losing key details. |
| **Active topics & live ledger** | SQLite topic spaces, sub-tasks, to-dos, and review records | Injects lightweight pointers each turn: recent active topic progress plus an open ledger of running sub-tasks, pending decisions, open to-dos, and upcoming reviews. |
| **Living Wiki knowledge base** | Interlinked Markdown pages, wikilink index, and Git snapshots | Injects only hot index entries and turn-level hits by default. Uses **hybrid search combining SQLite FTS5 (CJK bigram + English stemmer BM25) with optional local Ollama vector embeddings via RRF fusion** and 1-hop wikilink expansion; full pages are read on demand when deeper evidence is needed. |

- **Real-time topic classification & nightly Dreaming**: With an auxiliary model configured, eligible turns and their background task results are asynchronously filed into topic spaces. During idle overnight hours, Dreaming backfills missed items, checks stalled threads and overdue to-dos, distills durable research, specs, and decisions into interlinked Markdown pages, proposes reusable skills, and compiles a daily morning briefing—including reminders for half-finished threads. Existing history can be backfilled via the [Backfilling Topics Guide](docs/deployment-and-ops.md#存量会话主题补聚合).
- **Full-screen Wiki workbench & knowledge graph**: A dedicated full-screen Wiki workbench provides search, reading, editing, an outline table of contents, wikilink previews, a touch-friendly local/global interactive knowledge graph, and a Git snapshot version time-machine.
- **Guardian** flags decisions that conflict with a relevant Wiki principle or open issue, at most once per issue in 24 hours. Marking an issue reviewed in chat or the Wiki does not lock the page body.
- **Local-first by design**: Message history, compacted summaries, and attachment indexes live in local SQLite under `$AGENT_HOME`; profiles, rules, and Wiki pages are plain Markdown you can inspect or edit anytime. When you explicitly call external cloud models or third-party plugins, sent context remains subject to those providers' data policies.

<p align="center">
  <img src="assets/screenshots/tide-wiki-graph-en.webp" alt="Full-screen Wiki workbench displaying a global interactive knowledge graph with cross-topic nodes and links" width="100%" />
</p>

### Multi-Model Collaboration

- **Broad model ecosystem out of the box**: Automatically discovers locally logged-in Codex and Claude Code CLIs, natively integrates GitHub Copilot CLI (ACP v1) and Gemini via AGY CLI, and works with DeepSeek (including optional DSH), OpenAI-compatible endpoints, local Ollama, and custom `runtime_provider` plugins.
- **Right model for each step**: Within a single topic or background pipeline, route architecture design, code implementation, research, and independent read-only review to different models and reasoning levels to balance quality, speed, and quota. Local Ollama embedding models can also power private semantic search.

### Scheduled Watches, Triggers & Anti-Spam Notifications

- **Alert only on real changes**: Declarative scheduled watches monitor targets and notify you only when something actually changes; local system events can also feed in through triggers. See [Declarative Watches & Local Events](docs/deployment-and-ops.md#声明式盯梢与本机事件).
- **Anti-spam delivery controls**: Configure quiet hours, per-topic cooldowns, and daily notification caps. Reminders that do not need immediate attention are folded into the morning briefing instead of interrupting you.

### Execution, network access and limits

- **Permissions**: In `standard` mode (default), the host runs L0 actions automatically, asks for light confirmation at L1, requires explicit approval at L2 and blocks L3. Each L2 action token is valid once for the approved resource and arguments. Enable `full_access` only on trusted devices. Host L3 blocks still apply. Research, design and review can use local tools and write to `/tmp`; task instructions, not a read-only sandbox, prohibit repository changes.
- **Network**: Main chat and workers have network access by default. Built-in `web_tools` support proxy Fake-IP addresses (`198.18.0.0/15`). For private networks and loopback, choose `off`, `allowlist` or `allow_all`. Cloud metadata stays blocked.
- **Attachments and usage**: Each attachment can be up to 30 MiB. The browser tries to compress JPEG/PNG images over 4 MiB. Context rotates at 70% of the model window by default; reset a saved cap to automatic in Settings. Default daily background, watch and notification limits and per-run Dreaming budgets have tripled. Saved custom limits are preserved.

### Cross-Device Access, PWA & Daily Ergonomics

- **Zero-friction locally, strict auth externally**: Listens on `0.0.0.0:8000` by default and generates a `0600` 32-byte master token at `$AGENT_HOME/token` on first run—loopback browsers open directly without a password, while LAN and external traffic require token authentication.
- **QR pairing & installable PWA**: Interactive terminal startup prints a one-time QR code; you can also generate QR codes and 8-digit one-time pairing codes from Settings → Devices & Connections or `.venv/bin/python -m backend.ops.server_ctl pair`, then install Neko on mobile as a full-screen PWA.
- **Remote access**: Pair with the official Tunnel plugin (macOS / Linux) or your own HTTPS reverse proxy (`NEKO_PUBLIC_URL`) to read morning briefings, track background pipelines, and respond to confirmation cards from your phone.
- **Quick search, voice notes & health check**: Press `Cmd/Ctrl + K` for global search and type `@` in the composer to cite results inline; on mobile, dictate voice notes into an editable draft before deciding whether to send; run the built-in one-click system health check from Settings whenever you want a quick diagnostic.

---

## Plugins

Browse and install extensions in one click from **Plugin Center → Plugin Marketplace**, backed by the [official plugin repository (Browallia/neko-plugins)](https://github.com/Browallia/neko-plugins) or your own custom registry. Plugin tools are discovered on demand so they do not bloat the main chat context, secrets are isolated per plugin, and plugins declaring `events:publish` can emit domain-scoped events without colliding across namespaces. Pure static theme plugins require no backend code and include automatic safe-recovery mode. In-process Python plugins run as trusted host code—**only install and enable plugins you trust**.

When an upgrade requests new privileges, the host disables the plugin and shows `permission_diff`. Review its fingerprint and permissions before re-enabling it. Compatible plugins can opt into `python_process` for separate-process execution over JSON-RPC (see [platform isolation and trust requirements](docs/plugin-sdk.md)).

| Official Plugin | Overview | Repository |
| --- | --- | --- |
| **Custom Theme** | Pure static appearance extension with color palettes, surface textures, and local wallpaper/avatar uploads | [neko-plugin-custom-theme](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-custom-theme) |
| **Apple Health** | Syncs Apple Health sleep, heart rate, and workout data for daily health briefings and weekly trends | [neko-plugin-apple-health](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-apple-health) |
| **Remote Tunnel** | **High risk** (macOS / Linux): exposes Neko publicly over HTTPS. Starting public access requires manual confirmation | [neko-plugin-tunnel](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-tunnel) |
| **Bark Push** | Delivers important alerts, to-dos, and task completions to paired iOS Bark clients | [neko-plugin-bark](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-bark) |
| **Dev Projects & Companion** | Trusted same-origin workbench (`trusted_esm`) with optional host-owned tasks. Desktop extension and legacy runner are off by default | [neko-plugin-dev-projects](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-dev-projects) |
| **Custom AI Providers** | Connects OpenAI / Anthropic-compatible APIs, local model gateways, or isolated Codex profiles via `runtime_provider` | [neko-plugin-custom-providers](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-custom-providers) |

See the [Plugin SDK Guide](docs/plugin-sdk.md) and [Runtime Provider Plugin Guide](docs/runtime-providers.md) for extension APIs and provider specs.

---

## Quick Start

> **Startup note**: On Linux/macOS use **`./start.sh`** (source) or **`current/start.sh`** (Release). On Windows use **`.\start.ps1`** or **`.\current\start.ps1`**.
> This starts the managed `server_runner`, enabling passwordless loopback access, mobile QR pairing, and in-app smooth updates on supported installs.
> Do not run bare `uvicorn backend.app:app`, or in-app updates and safe drain-restarts will be unavailable.

### Windows (PowerShell 5.1+, NTFS)

Use Python **3.11+** with `venv` and `pip`. Start a PowerShell session with UTF-8 enabled:

```powershell
$env:PYTHONUTF8 = '1'
$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
```

**Release (no Node.js)** — download the standalone installer and verify its checksum before running it. Keep the installation path short if long paths are disabled.

```powershell
$base = 'https://github.com/Browallia/neko-agent/releases/latest/download'
Invoke-WebRequest -UseBasicParsing "$base/install.ps1" -OutFile install.ps1
Invoke-WebRequest -UseBasicParsing "$base/SHA256SUMS.txt" -OutFile SHA256SUMS.txt
$hash = (Get-FileHash .\install.ps1 -Algorithm SHA256).Hash
if ((Get-Content .\SHA256SUMS.txt) -notcontains "$hash  install.ps1") { throw 'Invalid installer checksum' }
$root = Join-Path $env:LOCALAPPDATA 'neko-agent'
.\install.ps1 -InstallDir $root
if ($LASTEXITCODE) { throw 'Installation failed' }
$env:PERSONAL_AGENT_HOME = Join-Path $root 'data'
& "$root\current\start.ps1"
```

**From source** — also install Git and Node.js 22.12+ with npm. Use a separate session with the UTF-8 settings above:

```powershell
git clone https://github.com/Browallia/neko-agent.git
Set-Location neko-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start.ps1
```

Visit `http://127.0.0.1:8000`. Windows supports confined workspace file tools and native PowerShell `run_command`. Standard permissions require confirmation of the specific command. Commands start in the workspace with a private temporary profile and a Windows Job Object, but do **not** run in a filesystem sandbox. See the [deployment guide](docs/deployment-and-ops.md#原生-windows-执行边界).

**Upgrades** — managed Windows Release installations support in-app updates and rollback when the restart policy allows them. Source checkouts and unmanaged copies require manual updates. For a manual upgrade, stop Neko and back up the data directory. From the Release installation root run `.\current\scripts\install.ps1 -InstallDir .`; for source, run `git pull --ff-only`, `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`, `npm --prefix frontend ci` and `npm --prefix frontend run build` in order. Restart with the same data directory or service manager after all steps succeed.

The Windows installer prefers `py -3`, skips Microsoft Store aliases, and checks Python before reusing a cached environment. If you replace Python, rerun the installer to prepare an environment for the new interpreter.

Windows requires a private NTFS data directory. Neko creates a missing data directory with access for the running account. An existing directory must be owned by that account, block inheritance from its parent, and grant the account full control inherited by files and folders. SYSTEM and Administrators may also have access. Neko refuses to start if it finds broad access on the data root or managed data such as SQLite files and uploads. Keep the parent directory trusted; do not recursively reset ACLs. With Neko stopped, review the affected files or migrate to a new private directory under the service account.

**Optional service** — install WinSW **3** on `PATH`. In an elevated PowerShell window, explicitly select the Windows account that owns the data and CLI credentials, **not LocalSystem**. For a Release, set `$root` as above and run:

```powershell
& "$root\current\scripts\windows\install-service.ps1" -Manager winsw `
  -RepoRoot "$root\current" -AgentHome "$root\data" `
  -ServiceUser ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
  -OutputPath "$root\neko-agent.xml" -Apply
```

`-Apply` prompts through WinSW and starts the service; without it the XML is a preview with an empty password placeholder. Never store a password in source control. `Restart-Service neko-agent` and `Stop-Service neko-agent` use an authenticated graceful shutdown; the service manager owns the next instance. Alternatively, use `-Manager startup-task -TaskXml` to inspect an unattended task, or `-Apply` to register it with the account prompt.

For parallel WinSW or NSSM installations, pass `-ServiceName` to `install-service.ps1` (default `neko-agent`, 1–64 ASCII letters, digits, `.`, `_` or `-`). Give each instance a separate port, data directory and configuration file. Scheduled tasks use `-TaskName` instead.

`-Manager nssm` and `scripts\install.ps1 -Service nssm` only preview commands. Supply the same non-System `-ServiceUser`, restrict checkout or installation write access to that account and Administrators, and replace the password placeholder locally. Do not start the service unless `ObjectName` was set successfully.

### Option 1: One-Line Release Install (Linux / macOS, Recommended, No Node.js Required)

Requires Python `3.11+` (`venv` with `pip`, or `virtualenv`), Bash, and `curl`:

```bash
curl --fail --show-error --location -o install.sh \
  https://github.com/Browallia/neko-agent/releases/latest/download/install.sh
bash install.sh
```

Installs to `${XDG_DATA_HOME:-$HOME/.local/share}/neko-agent` by default (persistent data lives in `data/` inside the install directory). Follow the final prompt to start with `current/start.sh`. Common flags: `--version <release-tag>`, `--install-dir <dir>`, `--dry-run`, `--archive <release-tarball>`, `--service systemd|launchd|runit`.

### Option 2: Run from Source (Linux / macOS)

Requires Python `3.11+`, Node.js `22.12+` (with `npm`, LTS recommended), and Git:

```bash
# 1. Clone the repository and install Python dependencies
git clone https://github.com/Browallia/neko-agent.git
cd neko-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. Copy the minimal config template (or keep defaults and configure in the web UI)
cp .env.example .env

# 3. Start Neko (automatically builds frontend/dist when missing or updated)
./start.sh
```

Once running, open `http://127.0.0.1:8000` in your local browser for passwordless access. Use `PORT=8010 ./start.sh` to change ports, or set `HOST=127.0.0.1` to restrict access to localhost only.

<details>
<summary><strong>Option 3: Paste this prompt into a coding agent (Claude Code / Codex / Cursor)</strong></summary>

```text
Please set up and start my self-hosted personal AI assistant Neko in the current working directory:

1. If we are already inside the repo, use it directly; otherwise clone `https://github.com/Browallia/neko-agent.git`.
2. Check local prerequisites: Python >= 3.11, Node.js >= 22.12, npm, and git. If anything is missing, ask me to install it first.
3. Create a virtual environment and install backend dependencies: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
4. Build the frontend static assets inside `frontend/`: `npm ci && npm run build`.
5. If `.env` does not exist at the repo root, copy it from `.env.example`:
   - Keep the default data directory `~/.myagent` and listen address `0.0.0.0:8000` (first run generates a `0600` master token at `$AGENT_HOME/token` for passwordless localhost access and token-protected LAN/proxy access).
   - Detect whether `codex` / `claude` CLI is logged in or local Ollama (`http://127.0.0.1:11434`) is running. If none are available, ask me whether to supply `DEEPSEEK_API_KEY` (and set `FAST_PROVIDER=deepseek`). Never print real secrets or commit them to Git.
6. Run `./start.sh` (or `PORT=8010 ./start.sh` if port 8000 is busy) and wait for `/api/health` to return HTTP 200.
7. Report the local URL, active model provider, and master token file path (never print the token value).
```

</details>

### Connecting Models

- **Local CLIs**: If `codex` or `claude` CLI is already logged in, Neko detects it on startup and adds it to the model picker automatically.
- **GitHub Copilot CLI**: Install `@github/copilot` (or set `bin` in `[runtimes.copilot]`) to connect via native ACP v1 (`copilot --acp`). Neko uses an isolated `COPILOT_HOME` (`$AGENT_HOME/native/copilot` by default, without importing `~/.copilot`); sign in from **Models & Quota** (local browser or device code) or supply `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN` for unattended services. See the [Runtime Provider Guide](docs/runtime-providers.md#native-github-copilot-cli-acp-v1).
- **DeepSeek / OpenAI-compatible APIs**: Verify and bind keys in the web UI under **Models & Quota** (stored outside the repo in `$AGENT_HOME/secrets.json`), or set `FAST_PROVIDER=deepseek` and `DEEPSEEK_API_KEY` in `.env`.
- **Local Ollama**: Start Ollama locally and configure `OLLAMA_FAST_MODEL`; set `OLLAMA_EMBED_MODEL=bge-m3` to enable local semantic search.
- **More providers**: Connect OpenAI-compatible gateways or `runtime_provider` plugins; the official **Custom AI Providers** plugin supports compatible APIs and custom runners.

<details>
<summary>Optional: Enable the isolated DeepSeek DSH runner</summary>

Install a supported Node.js version (`^24.22.3` or `>=26.13.1`) and `@deepseek-ai/dsh` (`npm i -g @deepseek-ai/dsh`), and ensure Linux `bwrap` user namespaces or macOS Seatbelt are available. DSH reuses your bound DeepSeek API key with an isolated `native/dsh-local` data directory. It appears in the main-chat and sub-task model pickers once environment probing succeeds; background jobs run headless while main chat launches ACP on demand.

</details>

### Remote & Mobile Access

Neko listens on `0.0.0.0:8000` by default with an auto-generated master token (passwordless on localhost). Over LAN, VPN, a reverse proxy with `NEKO_PUBLIC_URL`, or the Tunnel plugin (macOS / Linux), use the startup QR code, **Devices & Connections** in the web UI, or `.venv/bin/python -m backend.ops.server_ctl pair` to generate a QR code and one-time pairing code for mobile access. See the [Deployment & Operations Guide](docs/deployment-and-ops.md) for details.

---

## Updates

Click the version number at the bottom of the sidebar or open **Models & Quota → App Version** to check for new releases, read release highlights, and view full release notes. Eligible installs can trigger updates directly from the web UI: the updater verifies release metadata, pauses new work while draining active main-chat and background tasks, and performs a smooth restart (cancellable while queued).

| Install Type | Update Behavior |
| --- | --- |
| Release (`current/start.sh`) | Switches release slots while keeping persistent data outside the slot; supports rollback. |
| Git source (`./start.sh`) | Fast-forwards to the target release tag when tracking upstream with a clean working tree. If source is already on the target commit while the process runs an older build, rebuilds artifacts/dependencies and switches in place (no prior source slot for automatic rollback). |
| Managed services & containers | `systemd` defaults to read-only checks in the web UI—run updates from a terminal outside the service. Container images and externally managed deploys should upgrade through their normal deployment flow. |
| Windows (`.\start.ps1` / `.\current\start.ps1`) | Managed Release slots support updates and rollback; update other installations manually (see the Windows section above). |

Web-triggered updates require direct localhost access (when loopback passwordless mode is enabled) or the master token; paired device tokens cannot trigger updates. You can also run the CLI from your install directory:

```bash
.venv/bin/python -m backend.ops.updater check
.venv/bin/python -m backend.ops.updater apply
.venv/bin/python -m backend.ops.updater status
.venv/bin/python -m backend.ops.updater rollback
```

See the [Deployment & Operations Guide](docs/deployment-and-ops.md) and [Update & Rollback Limits](docs/deployment-and-ops.md#检查无感更新与回滚机制) for managed services, HTTPS reverse proxies, safe restarts, virtualenv preflight checks, and data recovery.

---

## Configuration & Development

### Core Environment Variables (`.env`)

Common settings are listed below. For the full parameter list and precedence rules, see [`.env.example`](.env.example) and [Environment Variables & Precedence](docs/deployment-and-ops.md#环境变量与配置加载优先级):

| Variable | Default | Description |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Bind address and port; set `HOST=127.0.0.1` for localhost-only access |
| `AGENT_HOME` | `~/.myagent` | Data directory (SQLite, Living Wiki, plugin data, skills, secrets; defaults to `<install-dir>/data` for Release installs) |
| `AGENT_TOKEN` | Auto-generated | When unset, first run generates a master token (passwordless on localhost, token-authenticated externally); setting it enforces auth everywhere |
| `NEKO_LIGHT_CHAT` | `0` | Set to `1` for a smaller initial Q&A tool set. Other tools remain discoverable with `search_tools`; model and effort stay unchanged. |
| `NEKO_CONTEXT_ROTATE_MAX_TOKENS` | Unset | Rotate at 70% of the model context window by default. A positive integer overrides the saved token cap. Native CLI limits still apply at 90%. |
| `NEKO_PUBLIC_URL` | Empty | Optional custom HTTPS reverse-proxy base URL (used for mobile QR pairing) |
| `FAST_PROVIDER` | `local` | Default model provider (`deepseek` or `local`) |
| `DEEPSEEK_API_KEY` | — | DeepSeek / OpenAI-compatible API key (recommended to bind via **Models & Quota** in the UI) |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` / Empty | Local Ollama endpoint and optional local embedding model (e.g. `bge-m3`) |
| `SUBTASK_CONCURRENCY` | `16` | Maximum concurrent background sub-tasks (clamped to `1`–`16`) |

<details>
<summary><strong>Repository Layout</strong></summary>

```text
.
├── start.sh                    # Recommended launcher on Linux/macOS (starts server_runner, builds frontend as needed)
├── start.ps1                   # Windows launcher (PowerShell 5.1+, starts server_runner)
├── requirements.txt            # Python backend dependencies
├── pyproject.toml              # Project metadata, Ruff & Pytest config (Python 3.11+)
├── .env.example                # Environment variable template
├── neko_plugin_sdk/            # Public plugin SDK entry point
├── docs/                       # Deployment/ops, plugin SDK, and runtime provider docs
├── scripts/                    # Release packaging and install scripts
├── backend/
│   ├── app.py                  # FastAPI entry point, auth, and router wiring
│   ├── api/                    # Main chat, messages, approvals, plugins, skills, to-dos, and topics
│   ├── core/                   # Config, SQLite storage, retrieval, and event dispatch
│   ├── agent/                  # Main chat loop, tool calls, and context management
│   ├── runtime/                # Multi-model adapters, background sub-task orchestration, web search, quota
│   ├── knowledge/              # Real-time topic filing, Living Wiki, Git snapshots, Dreaming, briefings
│   ├── ops/                    # Managed runner, safe restart, updater, and topic backfill CLI
│   ├── plugins/                # Plugin host, permissions & fingerprint checks, theme engine, isolated secrets
│   └── safety/                 # Action risk grading, approvals, and sensitive-data handling
├── frontend/
│   ├── src/                    # Web frontend source (React 19 / TypeScript / Vite)
│   └── test/                   # Frontend unit and Playwright browser tests
├── tests/                      # Backend automated test suite
└── assets/screenshots/         # README showcase screenshots
```

</details>

### Development & Testing

> Before opening a Pull Request, please read the **[Contributing Guide](CONTRIBUTING.md)** ([简体中文](CONTRIBUTING.zh-CN.md)) and run a self-review against the pre-PR checklist.

```bash
# Install lint and test dependencies
.venv/bin/python -m pip install ruff pytest

# Backend static analysis and unit tests
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails
.venv/bin/python -m pytest -q

# Frontend type-check, build, and unit tests
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)

# Browser tests (install browsers and system deps on first run)
(cd frontend && npx playwright install chromium webkit && npm run test:browser)
```

`test:browser` automatically builds the frontend and launches an isolated local backend using `.venv/bin/python` to verify browser flows such as theme image uploads. Install backend dependencies first, or point `NEKO_TEST_PYTHON` to a Python environment that has them installed. To run only the upload flow, execute `npm run test:theme-uploads`.

---

## Documentation, Ecosystem & Contributing

- **Deployment & Ops**: [Deployment & Operations Guide](docs/deployment-and-ops.md) (health probes, `systemd`/`launchd`/`runit` supervision, update/rollback troubleshooting, and maintainer [Release Process](docs/deployment-and-ops.md#版本发布流程维护者))
- **Plugin Ecosystem**: [Official Plugin Repository (Browallia/neko-plugins)](https://github.com/Browallia/neko-plugins) (MIT), [Plugin SDK Guide](docs/plugin-sdk.md), [Runtime Provider Plugin Guide](docs/runtime-providers.md)
- **Contributing**: Issues and Pull Requests are welcome. Please read the **[Contributing Guide](CONTRIBUTING.md)** ([简体中文](CONTRIBUTING.zh-CN.md)) and complete a self-review against the [PR checklist](.github/PULL_REQUEST_TEMPLATE.md) before opening a PR (including passing backend `ruff check` / `pytest`, frontend `tsc` / `npm run build` / `npm test`, and never committing real secrets or local absolute paths).
- **License**: Open-sourced under the [Apache-2.0](LICENSE) license.
