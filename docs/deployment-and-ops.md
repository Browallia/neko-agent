# 部署与运维进阶指南

本指南面向需要接入系统服务托管、反向代理、自定义重启/回滚策略、或排查更新事务的运维与进阶用户。常规安装与日常启动请直接查看主文档 [`README.zh-CN.md`](../README.zh-CN.md)。

---

## 目录

- [健康探针与服务控制](#健康探针与服务控制)
- [托管模式与重启策略](#托管模式与重启策略)
- [检查、无感更新与回滚机制](#检查无感更新与回滚机制)
- [环境变量与配置加载优先级](#环境变量与配置加载优先级)
- [后台每日额度与夜间整理预算](#后台每日额度与夜间整理预算)
- [声明式盯梢与本机事件](#声明式盯梢与本机事件)
- [外部 PR 评审与可信基线](#外部-pr-评审与可信基线)
- [常见更新问题排查](#常见更新问题排查)
- [版本发布流程（维护者）](#版本发布流程维护者)

---

## 健康探针与服务控制

请通过 `./start.sh`（源码部署）、`current/start.sh`（Release 部署）或 `.venv/bin/python -m backend.ops.server_runner` 启动后端。

- `server_runner` 会在收到 `SIGTERM` 或 `SIGINT` 时提前通知并关闭 `/api/events`（SSE），浏览器会自动重连并同步最新状态。
- 直接运行 `python -m uvicorn backend.app:app` 仍可启动应用与健康探针，但**无法使用安全重启 CLI、SSE 提前关闭与网页一键更新**。

### 健康探针 `GET /api/health`

- **正常状态**：返回 HTTP `200` 与 `{"status":"ok"}`。
- **等待平滑重启**：`restart_pending` 期间不关闭接单，新消息自动推迟重启。仅最终空闲检查期间 `draining_for_restart: true`，租约最多 15 秒。等待审批的子任务不占计算槽；更新事务仍等待审批。子任务只能建议重启，需由有权限的用户操作。
- **子任务重启提示**：未经批准的子任务运行 `server_ctl restart`，只会发出网页顶部的重启提示。返回 `restart_suggested` 表示提示已发出，而非已排程或已生效；子任务带 `--delay` 仍会以非零状态退出。代码修改通过必要的本地测试与构建后即可交付，不必等待新进程验证。
- **优雅关机中**：仍可接收的探针返回 HTTP `503` 与 `{"status":"draining"}`。
- **详细信息**：持有效主令牌的请求，或符合 `local_bypass_allowed` 的本机回环直连探针（例如无主令牌，或自动令牌模式下 `NEKO_LOCAL_NO_AUTH=0`），会返回版本、PID、主聊/子任务活动与 `codex_resident` / `claude_resident` 槽位状态；更新验证未放行时不发送 `X-Neko-Build`，其余时候详情与该响应头一起返回。不符合条件的请求只返回 `status`，不发送该响应头。
- **反向代理提示**：经由反代转发请求时请透传 `Host` 以及 `Forwarded` 或 `X-Forwarded-For`，以免被误判为本机回环直连。

### Claude Code 主聊常驻

同一会话、同一配置下复用 CLI 与本机 HTTP MCP 进程。每轮发放独立的回环 Bearer，轮尾由宿主撤销；静态指令或偏好变化会开启新会话，切换会话或工具配置会重启 CLI。后台子任务、Lead 与辅助轮次不占用主聊槽位。

常驻要求 CLI 支持 `stream-json` SDK 控制与动态 HTTP MCP。握手不通过时，在提交用户请求前自动退回原有 stdio 冷启；提交后失去响应时不自动重放。需要排障或回退时可设置 `NEKO_CLAUDE_RESIDENT=0`。

AGY 主聊默认在只读规划模式下复用一个 ACP 进程。每轮重新挂载宿主管理的环回 HTTP MCP，恢复或新建会话后显式设置 `plan`；只允许当前挂载的宿主工具，自动联网使用宿主内置工具。授权在轮次结束或中止时由宿主撤销，不依赖客户端 `session/close`。需要支持 ACP v1、HTTP MCP、会话恢复与 `systemPrompt.append` 的已登录 AGY CLI；不兼容时设置 `NEKO_AGY_RESIDENT=0` 后重启，恢复原有逐轮执行路径。后台与辅助轮不使用此槽。

### 常用控制命令

```sh
# 等待空闲后安全重启（默认最多等待 45 秒）
.venv/bin/python -m backend.ops.server_ctl restart

# 取消尚在等待的重启
.venv/bin/python -m backend.ops.server_ctl cancel

# 查看当前服务状态与最近一次重启结果
.venv/bin/python -m backend.ops.server_ctl status

# 为后台守护进程生成一次性手机扫码配对二维码与 8 位配对码
.venv/bin/python -m backend.ops.server_ctl pair
```

常用重启参数：

| 参数 | 说明 |
| --- | --- |
| `--wait-idle <秒>` | 等待主聊与后台子任务稳定空闲的最长时间（默认 `45` 秒，超时记录 `deferred_busy` 并恢复调度） |
| `--delay <秒>` | 延后检查是否空闲的时间，期间继续接单 |
| `--force` | 跳过空闲等待，直接触发重启 |
| `--detach` | 异步提交重启申请（后台子任务只能建议，不能自行重启） |
| `--timeout <秒>` | 分别限制停止旧实例与探活新实例的超时上限（默认 `30` 秒） |
| `--force-kill` | 停止超时后强制结束旧进程（需 Linux `pidfd` 支持） |

状态说明：看到 `scheduled` 表示重启申请已受理，`verified` 表示新实例已通过健康探针校验。默认的 HTTP 优雅关机等待上限为 15 秒，可通过 `GRACEFUL_SHUTDOWN_TIMEOUT` 调整。

### 只读体检

```sh
.venv/bin/python -m backend.ops.server_ctl doctor
.venv/bin/python -m backend.ops.server_ctl doctor --offline --json
.venv/bin/python -m backend.ops.server_ctl doctor --copy-prompt
```

没有运行中的服务时会回退到离线体检；发现红灯时返回退出码 `1`。体检不会创建凭证、修改资料库或启动常驻服务。`POST /api/system/doctor` 支持 `{ "force": false }`，配对设备只收到人话状态，主机权限才可查看经过脱敏的排查信息。

### 可选语音转写代理（仅 API）

默认关闭。用主机权限通过 `PUT /api/settings` 设置 `stt_base_url`（例如 `https://api.openai.com/v1` 或 `http://127.0.0.1:8080/v1`），可同时设置 `stt_model`（默认 `whisper-1`）。需要凭证时，将 `STT_API_KEY` 加入 `$AGENT_HOME/secrets.json`，保留该文件的其他字段并限制为当前用户可读写（`0600`）。清空 `stt_base_url` 即关闭，设置响应只公开 `stt_configured`。

`POST /api/voice/transcribe` 接收单个 `audio` 多部件字段，录音最大 8 MiB、整个请求最大 9 MiB。代理把录音发往配置的服务，不保存录音或转写文字，不自动发送聊天消息。若配置的是云服务，其录音处理与保留政策以提供方为准。

---

## 托管模式与重启策略

`server_runner` 启动时会自动检测托管环境，并按以下优先级确定重启策略：

1. **自定义重启 Hook（最高优先）**
   - 在**服务启动环境**设置 `NEKO_RESTART_CMD`，或在数据目录的 `config.toml` 中配置 `[server]` 的 `restart_cmd`（命令按 shell 引号规则拆分后直接执行）。
   - 例如由自定义脚本或外部编排器接管重启时使用。
2. **托管器自动拉起（`supervised`）**
   - 直接由 runit 的 `runsv` 托管时会自动识别为 `supervised` 模式。
   - 其他托管器（如 `systemd`、`launchd`、`supervisord` 或容器编排器）若已配置在进程正常退出后自动拉起，可显式设置 `NEKO_RESTART_MODE=supervised`。
   - 托管器在替换整个进程组、控制组或容器时，新实例需保留同一数据目录与监听配置，以便控制器接续探活并落盘状态（容器内 PID 1 重复时，校验逻辑会同时核对 `started_at` 启动时间）。
3. **自托管独立会话（`standalone`）**
   - 未检测到外部托管器或设置 `NEKO_RESTART_MODE=standalone` 时启用。
   - 重启时会按原工作目录、启动参数与环境变量在独立会话中重建进程，并将标准输出追加写入数据目录的 `server.log`。
   - 可选设置 `NEKO_ROLLBACK_CMD`：当新实例启动失败时执行恢复命令，再使用原启动入口验证回滚结果。

> 若 `server_runner` 检测到外部托管环境（如 `systemd`、`supervisord`、`launchd`、容器 PID 1 或 `KUBERNETES_SERVICE_HOST`）且未配置 `NEKO_RESTART_CMD` / `NEKO_RESTART_MODE`，策略会落入 `requires_policy`，此时网页更新与自动重启会被安全阻止。

Release 安装脚本内置托管配置模板，可执行以下命令查看示例：

```sh
bash install.sh --service systemd
bash install.sh --service launchd
bash install.sh --service runit
```

---

## 检查、无感更新与回滚机制

### 网页与 CLI 命令

在网页端可通过侧边栏底部版本号或「模型与额度 → 应用版本」检查并发起更新；在终端中可从当前安装目录运行：

```sh
.venv/bin/python -m backend.ops.updater check
.venv/bin/python -m backend.ops.updater apply
.venv/bin/python -m backend.ops.updater status
.venv/bin/python -m backend.ops.updater rollback
```

更新前会自动等待主会话、后台子任务、审批和简报等操作排空；排队（`downloading` / `staged` / `draining`）期间可随时在网页取消。

原生 Windows 的 Release 安装执行手动回滚时，请从安装根目录运行（不要进入 `current` 或 `releases`）。如服务使用自定义数据目录，请先将 `PERSONAL_AGENT_HOME` 设为相同目录。使用共享环境的实际路径，避免 PowerShell 或 Python 启动器占用待移除的版本目录：

```powershell
$slot = (Get-Item -LiteralPath .\current).Target
$venv = (Get-Item -LiteralPath (Join-Path $slot '.venv')).Target
$savedPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $slot
    & (Join-Path $venv 'Scripts\python.exe') -P -m backend.ops.updater rollback
} finally {
    $env:PYTHONPATH = $savedPythonPath
}
```

### 不同部署方式的要求

- **Release 安装**：需从固定入口 `current/start.sh` 启动，持久化数据目录位于 Release 槽位目录（`releases/`）之外。
- **Git 源码安装**：需使用 `./start.sh` 启动，且当前分支已跟踪上游分支、工作区干净（无未提交修改或未跟踪文件）、本地提交可快进（fast-forward）到目标 Release 标签。如果 Git 提交已是目标，但服务仍运行旧版，更新器会跳过 Git 合入，继续准备依赖和前端产物，然后平滑切换。
- **容器镜像等外部托管安装**：支持版本发现与提醒，但不由内置更新器直接替换文件。

### `systemd` 等控制组托管器的网页只读限制

- 更新子进程必须在旧服务停止并重启期间继续存活。
- `systemd` 默认使用 `KillMode=control-group`，重启服务时会连带终止同控制组内的更新子进程。因此检测到 `INVOCATION_ID` 时，Neko 默认启用**网页只读模式**（允许检查版本，禁止从网页点「更新」）。
- **推荐做法**：从托管器外部（例如独立 SSH 终端）执行 `.venv/bin/python -m backend.ops.updater apply`。
- 若你已专门配置托管器在服务重启时保留独立子进程，可显式设置 `NEKO_UPDATE_READONLY=0` 重新开启网页一键更新。

### 权限控制与发布源

- 网页更新要求**本机回环直连**（自动主令牌且未设 `NEKO_LOCAL_NO_AUTH=1`）或携带**有效主令牌**；普通手机扫码设备令牌不可触发更新。
- `NEKO_UPDATE_READONLY=1`：关闭网页端的「应用更新」与「取消更新」操作，仅保留版本检查。
- `NEKO_UPDATE_ENABLED=0`：完全关闭版本发现与更新功能。
- `NEKO_UPDATE_MANIFEST_URL`：配置内网或自定义镜像时，由管理员指定可信的公开 HTTPS `release-manifest.json` 地址。

### 事务状态、中断恢复与数据库回滚

- 更新事务状态与日志存放在数据目录的 `runtime/` 下（重启状态在 `runtime/restart_status.json`、`runtime/restart.log`，更新日志在 `runtime/update.log`）。
- 若更新过程意外中断，先用 `updater status` 查看当前事务状态，再执行 `updater rollback` 恢复切换。
- 从 1.6.0 升级至 1.7.0 前，停止服务并备份整个 `$AGENT_HOME`（包括数据库、插件与配置）。首次启动会自动将数据库 v3 迁至 v4，现有任务仍可读取。原版 1.6.0 无法打开 v4 数据库。
- **从 1.7.0 / 1.8.0 升级到 1.8.1（v4 → v5）**：先排空任务、停服并备份整个 `$AGENT_HOME`，同时记录旧程序版本和插件版本。首次启动自动迁移，增加 DAG 依赖、提案状态与回执、后台整理阶段日志。核对会话、Wiki、待处理计划和插件授权后再恢复任务。1.7.0 / 1.8.0 不能直接打开 v5 库；回滚须使用迁移前的 v4 快照和匹配的旧程序、插件。
- **升级保留已存设置**：`context_rotate_max_tokens` 不会自动清空。在「上下文管理」中恢复自动后，默认按模型窗口的 70% 轮转；同时检查环境变量和原生 CLI 限制。`delivery_urgent_reserve` 也保留旧值（如 3），若想采用新默认值 9，请在通知设置中调整。
- 手动回滚时，先停止服务并另存升级后数据，移走新版目录，使用原版程序恢复升级前的完整备份。不要手改 `user_version` 或混用两个版本的 SQLite 日志。重新启动后核对版本、会话、任务和插件状态。回滚后新增数据不会自动合入旧库。
- 当回滚涉及已升级的数据库 schema 时，系统会先将当前数据库快照备份到 `$AGENT_HOME/backups/pre-rollback-*.sqlite3`，再恢复升级前的数据库快照，避免升级后产生的新数据丢失。
- 如果更新前 Git 已在目标提交，更新器没有旧版源码可自动回退。新版验证失败后会恢复原前端产物和升级前的数据库快照，解除更新门禁，并提示管理员手动切回旧提交、准备前端产物和依赖后按部署方式重启。原地切换成功后执行 `updater rollback` 会在停止服务前拒绝操作。

### 存量会话主题补聚合

新版上线后，Dreaming 会按消息 ID 分批补齐最近 14 天的漏归类记录。夜间最多扫描 5 批未定空间（每批 12 条）和 6 批未挂主题（每批 25 条）；日间空闲且近 24 小时有足够积压时，每两小时最多再处理一批。Steer 历史源消息也可从已经归类的宿主补挂。无需重启即可触发额外的手动补聚合；CLI 与定时回填互斥，不暂停主会话。

1. **先对一致的备份或测试数据目录预览**。请通过 SQLite 在线备份机制获得一致的快照，不要直接复制运行库的单一主文件（可能有 WAL 中的提交）。预览只读、不调用模型，报告的是满足结构条件的候选上限，不是预计写入数。

   ```bash
   .venv/bin/python -m backend.ops.topic_backfill --home "$SNAPSHOT_HOME" \
     --days 30 --batch-size 25 --max-batches 1 --dry-run
   ```

2. **正式执行前备份数据，确保目标目录已升级，并使用该实例同样的环境变量和辅助模型配置**。在低负载时，由管理员明确加 `--apply`，先跑一轮小批量：

   ```bash
   .venv/bin/python -m backend.ops.topic_backfill --home "$LIVE_DATA_HOME" \
     --days 30 --batch-size 25 --max-batches 1 --apply
   ```

3. 查看输出中的 `reclassified`、各空间的 `scanned` / `assigned` 和 `merged_assigned`，抽查少量短句、选卡和带工具回合的空间及主题。用同一 `--days` 重复命令可继续游标；若 `open_cursors` 大于 0，即使单轮写入是 0，也可能还有未扫描记录。结束一次扫描后，未决策/失败的记录会在后续扫描重试，不应强制填满。CLI 执行后，可刷新页面查看归类。已有主题链接与手动锁定不会被历史回填覆盖。CLI 退出码 2 且输出 `busy` 表示已有回填运行，请稍后再试。

---

## 环境变量与配置加载优先级

### 加载优先级

`server_runner` 与控制器按以下优先级加载环境变量（前者覆盖后者）：

1. 进程启动环境（Shell / 托管器注入）
2. 项目根目录 `.env`
3. 数据目录 `$AGENT_HOME/server.env`（需先通过 `AGENT_HOME` 或 `PERSONAL_AGENT_HOME` 指定数据目录；`server.env` 必须归属当前用户且权限为 `0600`）

每个数据目录对应运行一个受控后端实例。

### 完整常用环境变量参考

完整模板见 [`.env.example`](../.env.example)。

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址与端口；设为 `HOST=127.0.0.1` 切回纯本机回环监听 |
| `AGENT_HOME` / `PERSONAL_AGENT_HOME` | `~/.myagent` | 数据目录，存放 SQLite、Living Wiki、技能、密钥与运行时状态 |
| `AGENT_TOKEN` / `PERSONAL_AGENT_TOKEN` | 自动生成 | 留空时首次启动在 `$AGENT_HOME/token`（`0600`）生成强主令牌（本机回环免密、局域网/反代强制鉴权）；显式设置后全来源强制鉴权 |
| `NEKO_LOCAL_NO_AUTH` | `0` | 设为 `1` 时，即使使用自动主令牌，本机回环访问也必须携带令牌（适用于共享开发机或未透传代理头的反代场景） |
| `NEKO_NO_BANNER` | `0` | 设为 `1` 时关闭交互式终端启动横幅与二维码输出 |
| `AGENT_LAN` | 空 | 历史兼容项：局域网免密模式（如 `192.168.1.100/24`）；留空即可使用自动强令牌 + 扫码配对 |
| `NEKO_PUBLIC_URL` | 空 | 可选，自定义 HTTPS 反向代理基址（多个用逗号分隔）；部署反代时请透传 `Host` 与 `X-Forwarded-For` / `Forwarded` |
| `FAST_PROVIDER` | `local` | 默认模型服务，可设为 `deepseek` 或 `local` |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | — | DeepSeek 或 OpenAI 兼容接口密钥与地址（也可在界面「模型与额度」中绑定） |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` | 本机 Ollama 地址与可选本地向量模型（如 `bge-m3`） |
| `CLAUDE_BIN` / `CLAUDE_DEFAULT_MODEL` | 自动检测 / `default` | Claude Code 可执行文件与默认模型 |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | 空 | Claude Code `--bare` 使用的 API Key 与可选自定义 API 地址 |
| `DSH_BIN` / `DSH_DEFAULT_MODEL` | `dsh` / `deepseek-chat` | DeepSeek Harness 可执行文件与默认模型 |
| `DSH_API_KEY` | 空 | DeepSeek Harness 的专用 API Key，可覆盖共用的 `DEEPSEEK_API_KEY` |
| `NEKO_LIGHT_CHAT` | `0` | 设为 `1` 缩小日常问答的首轮工具清单，不改变模型、推理强度或权限 |
| `NEKO_CONTEXT_ROTATE_MAX_TOKENS` | 空 | 正整数额外限制轮转阈值，优先于同名设置；原生 CLI 若配置自动压缩窗口，仍受其 90% 上限约束 |
| `NEKO_CLAUDE_RESIDENT` | `1` | 只读 Claude Code 主聊单槽常驻；设为 `0` 恢复逐轮冷启 |
| `NEKO_AGY_RESIDENT` | `1` | AGY ACP 主聊单槽常驻；设为 `0` 恢复原有逐轮执行 |
| `PERSONAL_AGENT_CODEX_HOME` | 自动解析 | 指定 Codex 配置目录，优先于 `config.toml` 与 `CODEX_HOME` |
| `CODEX_SANDBOX` | `danger-full-access` | 普通执行任务的 Codex 沙箱设置，另可选 `workspace-write` 或 `read-only`。只读任务与独立工作树的限制见下文 |
| `SUBTASK_CONCURRENCY` | `16` | 可同时运行的后台子任务上限（限制在 `1`–`16`） |
| `PERSONAL_AGENT_PLUGIN_REGISTRY` | 官方 `neko-plugins` 索引 | 自定义插件市场 HTTPS 索引地址或本地索引路径 |
| `NEKO_PLUGIN_SANDBOX_REQUIRED` | 空 | 设为 `1` 禁止 Windows 原生进程插件，要求使用容器沙箱 |
| `NEKO_PLUGIN_SANDBOX_IMAGE` | 未设置 | `python_process` 默认使用 Linux bubblewrap；指定本地可信 Python 镜像后用 Podman 或 Docker 隔离，不自动拉取。配置镜像后失败不降级 |
| `NEKO_PLUGIN_ALLOW_ENV_PROXY` | `0` | 设为 `1` 允许插件 HTTP 客户端使用环境代理；也可对单个插件授权，不授予额外网络权限 |
| `NEKO_STRICT_PLUGIN_SDK` | `0` | 设为 `1` 时，存在 SDK 导入边界审计警告的插件不能加载 |
| `NEKO_PAIRED_DEVICE_RESTART` | `when_pending` | 已配对设备默认仅可处理待重启状态；`never` 禁止、`always` 允许主动重启。该项不授予更新权限，优先于 `server.paired_device_restart` |
| `GRACEFUL_SHUTDOWN_TIMEOUT` | `15` | HTTP 优雅关机等待上限（秒） |
| `NEKO_RESTART_CMD` | 空 | 外部重启 Hook 命令（优先于 `config.toml` 的 `server.restart_cmd`） |
| `NEKO_RESTART_MODE` | `auto` | 可选 `auto` / `supervised` / `standalone` |
| `NEKO_ROLLBACK_CMD` | 空 | 自托管替换启动失败时的外部回滚命令 |
| `NEKO_UPDATE_ENABLED` | `1` | 设为 `0` 关闭版本发现与更新 |
| `NEKO_UPDATE_READONLY` | 自动（`systemd` 默认 `1`） | 设为 `1` 仅允许检查版本，禁用网页应用与取消；设为 `0` 显式开启网页更新 |
| `NEKO_UPDATE_MANIFEST_URL` | 官方 GitHub Release 清单 | 自定义可信 HTTPS 发布清单地址 |

### 让子任务使用本机开发工具

只有写代码的子任务（`code` + `execute`）会优先使用本机已配置的 Java、Go、Cargo 和 Volta 工具目录。普通任务（`simple`、`complex`）沿用原有环境。

任务使用本轮分配的目录。重试时不会自行切回原仓库。

- 各执行器沿用自己的登录方式和代理设置。不会加载终端启动脚本或复制整份本机环境。登录模型服务不代表已登录代码托管服务。
- 在「联网搜索」设置中选择执行权限（`execution_permission_mode`）。默认 `standard` 对隔离工作树最多给予 `workspace-write`，L1 可轻确认并记住相同参数，L2 只批准一次，L3 拒绝。`full_access` 仅限可信设备，由宿主管理员启用；主聊与子任务可使用执行器支持的本机工具权限。它不扩大插件授权、转发宿主密钥或取消宿主 L3 检查。外部 CLI 自己执行的操作仍受其原生权限实现约束。
- 聊天和任务默认联网。内置网页工具的 `intranet_access` 可选 `off`、`allowlist` 或 `allow_all`；未设置时标准模式默认关闭，完全访问默认允许。`intranet_allowlist` 接受精确域名或 IP 地址，逗号分隔。每次重定向会重新校验并固定解析结果。支持代理 Fake-IP 网段 `198.18.0.0/15`；元数据、链路本地地址始终禁止。此设置不改变定时网页盯梢或插件的网络权限，也不是对外部 CLI 的系统防火墙。
- 使用 API 模型时，Linux 命令使用 bubblewrap，macOS 代码任务使用系统沙箱和独立临时目录。沙箱内可用的依赖可能少于终端。隔离工作目录不能保证远端账号只读。
- `standard` 下调研、设计和评审保持只读，API 模型无法调用内置命令和文件写入工具。`full_access` 下这些任务可在 `/tmp` 生成临时脚本、截图和报告；不改仓库、不提交推送、不重启服务由任务契约约束，而非物理只读沙箱。联网时优先用原生或内置工具，需完整 HTML/CSS、渲染截图或抓取结果被截断时可在授权范围内用本机工具。关闭联网时不得用脚本绕过。

### Codex 子任务的项目约定与技能

Codex 启动时按工作目录发现项目约定。已知目标仓库时，给只读任务指定该仓库的工作目录。代码写入任务从所选提交的独立工作树启动，只能自动获得该版本已提交的 `AGENTS.md` 和仓库技能（`.agents/skills/<名称>/SKILL.md`）。原工作区里尚未提交的约定，以及 Git 仓库外层的跨仓说明，按需在交办时提供。启动后在某条命令中切换目录不会重建会话的指令上下文。

若要在独立的 Codex 配置目录中复用个人约定或技能，可按需放入经过核对的独立副本：

- **先确认目标目录**。内置 Codex 依次使用 `PERSONAL_AGENT_CODEX_HOME`、Neko 配置中 `[runtimes.codex]` 的 `codex_home`、`CODEX_HOME`、已存在的 `$AGENT_HOME/native/codex-local`，最后才使用 `~/.codex`。插件提供的 Codex 配置可能使用各自的目录。
- **只复制需要的内容**。将适用于该目录所有会话的偏好放入 `AGENTS.md`，单项技能放入 `skills/<名称>/`，包含 `SKILL.md` 及其需要的资源。保留已有文件，避免用符号链接让改动写回个人目录。无需共享整个配置目录、登录凭据、会话历史或外部工具配置。
- **新开会话验证**。约定和技能说明可能发送给所选模型，请先移除私人信息。只适用于某个仓库的内容应留在仓库内。独立副本不会随原文件自动更新。

### 会话图片存储

每条消息最多 5 件附件，每件最多 30 MiB。浏览器会尝试缩小超过 4 MiB 的 JPEG/PNG 并提示；不支持压缩时仍按原大小检查。Codex 的单帧读取上限为 96 MiB，提供方仍可能限制图片数量、总请求大小或回显帧长度。

助手附图与后台任务回传的图片会复制到 `$AGENT_HOME/media/`。每条回复最多 4 张，每张最多 30 MiB，支持 PNG、JPEG、WebP 和 GIF。备份历史图片时请同时备份媒体目录和 SQLite。

默认来源包括仓库工作目录、系统临时目录和 `$AGENT_HOME` 下的 `outputs`、`reports`、`uploads`、`router_workspace`。临时目录的图片必须属于服务进程的用户。可在 `$AGENT_HOME/config.toml` 中追加具体的绝对来源目录。启动时和之后每天回收孤儿文件，并在超出软上限时清理最旧的图片文件。聊天记录保留原文字及图片占位。将 `max_bytes` 设为 `0` 会在清理时回收所有已交付图片文件。仍待交付的图片保留至交付结算。图片缓存重用前会通过 Bearer 鉴权重新验证。

```toml
[reply_media]
max_bytes = 1073741824
# allowed_roots = ["~/Pictures"]
```

---

## 后台每日额度与夜间整理预算

在「模型与额度」中选择保护档位，或用 `/api/settings` 设置 `budget_preset: "custom"`。后台每日额度按本地午夜重置，主聊天不计入。Dreaming 的单次限额覆盖 Wiki 整理等阶段，计费 Token 同时受后台每日总额保护，调用次数单独计算。

| 档位 | 每日后台 Token / 运行次数 | 每次 Dreaming Token / 调用次数 |
| --- | ---: | ---: |
| 轻量省用 | 10,000,000 / 100 | 500,000 / 15 |
| 日常默认 | 120,000,000 / 900 | 4,500,000 / 90 |
| 重度开发 | 360,000,000 / 2,400 | 15,000,000 / 180 |

自定义项依次为 `budget_daily_tokens`、`budget_daily_runs`、`budget_dreaming_tokens`、`budget_dreaming_calls`。升级保留自定义数值。提高上限可能增加按量付费，第三方服务配额不变；`budget_dreaming_cloud_fallback` 默认仍关闭。单任务链与单次执行防循环限制不变。

### 每日整理与每周维护

- 每日 03:00 的 `dreaming` 只归类近 24 小时对话、对近 48 小时的 Wiki 做可撤销的轻量合并、核对变动的偏好，并保存 `memory/dreams/YYYY-MM-DD.json`。`GET /api/dreams` 按需渲染 Markdown，仍可读历史 Markdown。默认不按词频建议新空间；可用 `[dreaming] space_discovery = true` 显式启用。
- 每周日 03:30 的 `weekly_maintenance` 独立于每周简报。它归纳近一周的 Skill、复核长期偏好、归档冷 Wiki、按需压缩 Wiki 仓库，然后维护 SQLite。可在定时任务面板调整或关闭，`GET /api/routine-runs` 可查阶段结果。
- 备份应同时包含数据库、`uploads/`、报告目录和 Wiki（包括 `wiki/archive/`、`.git/`）。新附件只写上传目录；老附件只有在磁盘副本可读且内容一致时才清理冗余 BLOB。仅清理超过七天的终态任务步骤与上下文快照，不删除任务、报告或消息。旧库从 NONE 转为 INCREMENTAL 需要一次 `VACUUM`，周维护仅在磁盘余量充足时执行。
- 已鉴权的 `GET /api/system/health` 返回即时问题及上一次深度检查时间。普通请求不做完整性扫描；`quick_check(1)` 仅周维护运行（60 秒）。这些诊断不进入晨报，也不替代服务存活探针。

## 声明式盯梢与本机事件

- 通过 `POST /api/schedules` 或 `manage_schedule` 新建 `kind: "custom_watch"`。在 `watch` 中提供 `name`、`instruction`、`gate_type` 和 `gate_config`，例如 `gate_type: "json_field"` 配合 `gate_config: {"url":"https://example.org/status.json","json_path":"/status"}`。`daily` / `weekly` 使用 `at`，`weekly` 还需指定 `watch.weekdays`（周一为 0）；`interval` 提供 `watch.interval_minutes`（15–1440）。`POST /api/schedules/{id}/run` 手动检查，`GET /api/schedules/{id}/runs` 查看回执。
- 网页盯梢只访问公开地址；支持简单 CSS 选择器或 JSON Pointer。新建盯梢每项每天默认最多调用 AI 18 次（`max_llm_runs_per_day` 可设 1–24，已有盯梢不变）。默认首轮只建基线，304、同哈希及条件未命中不调用模型。只有宿主管理员通过 `HUB_CLI_CHECKS` 批准的固定探针可以运行；不能在盯梢参数中填写命令或任意参数。语义判定和触发分析使用已配置的无工具 HTTP 模型（内置 Ollama 或 DeepSeek 兼容接口），不会退回到可继承本机工具的 CLI。
- `/api/settings` 的 `delivery_*` 项统一配置免打扰（默认本地时间 `23:00`–`08:00`）、24 小时去重和每日推送额度（`delivery_daily_preset` 克制 5 条、日常默认 30 条、宽松 60 条，`custom` 可用 `delivery_daily_limit` 自定义），普通名额用完后另有 `delivery_urgent_reserve` 紧急名额（默认 9 条）。`push_now` 仍受宿主门禁约束；安全审批不受免打扰和配额限制。延后项由已启用的定时晨报消费，手动预览不消费。

本机定时脚本可自行运行，再把已产生的结果传给 Neko，默认 `notify` 不调用模型：

```bash
printf '%s\n' '备份已完成' | .venv/bin/python -m backend.ops.server_ctl trigger \
  --title '夜间备份' --source cron:backup --dedup-key "backup:$(date +%F)" --delivery auto
```

`--json` 可从 stdin 读取事件对象；`--action analyze` 显式排入只读研究子任务，仍受后台预算约束。CLI 从 `server_runner` 的私有运行登记定位服务并校验实例身份，仅直连回环地址，且必须使用显式主令牌或 `$AGENT_HOME/token`。`POST /api/local/trigger` 不接受代理与浏览器头或配对令牌；**不要将此路径配置为反向代理路由**。仅开发时裸跑 Uvicorn 可用直连接口，但没有 CLI 所需的运行登记。

---

## 外部 PR 评审与可信基线

自动评审默认只看事件证据。可在路由偏好中加入 `代码评审：codex`，仅覆盖评审模式；未设置时依次沿用「复杂分析」和默认子任务执行器。支持推理深度的模型默认选 `high`，再回退到 `xhigh` 或 `medium`；可用 `config.toml` 的 `[subtasks.default_effort]` 设置 `review = "medium"`。

在宿主数据目录的 `config.toml` 中可选配：

```toml
[event_review.repos."gitlab:gitlab.example.org:engineering/widgets"]
path = "/path/to/trusted/widgets"
base_ref = "refs/remotes/origin/main"  # 可省略；省略时仅使用 refs/remotes/origin/HEAD 指向的分支
wiki_pages = ["engineering/review-redlines"]
# 可省略；填写空数组表示不加载治理文档
baseline_files = ["AGENTS.md", "CONTRIBUTING.md", ".neko/review-checklist.md"]
```

- 建议用 `forge:host:owner/repo` 区分实例；也可用 `owner/repo`，但简写会匹配同名目标仓。绑定以宿主在事件中选定的**目标仓**为准，不使用 PR 描述、源仓或工作目录中的文件。`path` 必须是管理员信任的普通或裸 Git 仓库，不支持 linked worktree、外接对象库或受保护路径。`base_ref` 只接受 `refs/remotes/origin/…` 或 `refs/heads/…` 下可信的目标分支；不会跟随当前 `HEAD`，也不会在任务中更新 refs 或读取 PR head 上的治理文档。
- 默认治理文档顺序为 `AGENTS.md`、`CONTRIBUTING.md`、`.github/PULL_REQUEST_TEMPLATE.md`、`.gitlab/merge_request_templates/Default.md`、`.neko/review-checklist.md`；注入总上限 24 KiB，超出预算的文档整份略过。
- 远端基线仅支持显式公开的 GitHub.com 目标仓，要求已授权的 `trusted_event_source`、目标仓位于 `trusted_event_repos`，且事件认领时钉住的 `base_sha` 与预取元数据一致并不同于 `head_sha`。仅信任作者不能开启远端基线。旧事件源缺少基线字段、私有仓或 GitLab 不会触发远端下载；私有仓及 GitLab 可使用本机绑定。
- `wiki_pages` 的 `空间 slug/页面 slug` 是管理员对**可交给评审模型**的非私密红线页的显式授权；Wiki 目前没有单独的页面可见性字段。只选择人工页或已置顶页的正文要点，不展开或注入来源引用，不读取历史、主聊或 Dreaming 记忆。检测到凭据会整页拒绝，单仓总上限 12 KiB。不要将个人、私密或不应发送给模型服务商的内容加入白名单。
- 加载本机文档或 Wiki 红线时，评审模型不会同时获得公网检索工具。报告中的 `context_mode` 为 `local_baseline`、`remote_baseline`、`wiki_baseline` 或 `diff_only`，**均不代表已核查全仓**。`base_match=behind` 只在本机基线可证实是事件基线祖先时显示；无法核对则为 `unknown`。

### 可选：两段式私密自动评审

也可在宿主网页「模型与额度 → 外部事件评审（安全与隐私）」添加或编辑目标仓。配对设备无权读取或保存此区块；已有的 Stage 1 路由和同仓高级选项仍由 `config.toml` 管理。删除仓库会移除该仓的绑定。

默认关闭。仅对显式设置布尔值 `two_stage_review = true` 的目标仓生效；请先在设置中固定 `trusted_event_source`（插件 ID 与包指纹）。支持 GitHub / GitLab 的公开或私有仓，要求事件与预取结果具有同一完整 head SHA。

```toml
[event_review.stage1]
provider = ""  # 留空使用可用的辅助模型；可显式选 provider 和 model
model = ""
timeout_sec = 30  # 5–60 秒
allow_cli = false  # 第一关默认只用 HTTP；CLI 必须支持隔离，始终不允许 AGY

[event_review.repos."github:github.com:org/repo"]
two_stage_review = true
stage2_full_access = false  # 默认关闭；仅在两段式评审与宿主 Full Access 同时开启时生效
stage1_provider = ""  # 可覆盖全局预审路由
stage1_model = ""
context_space = ""   # 非空时，只读取该空间下的 Topic 对话
context_filter = "relevant"  # relevant、recent 或 off；recent 无空间时会读取近期主聊
max_chat_turns = 6    # 0–8；0 表示不读主聊
path = "/path/to/trusted/repo"  # 可选；用于项目经验召回，也可作为 Full Access 复审的工作目录
delivery = "silent"  # summary 仅向本地主聊发一条不含正文的完成回执
dedup_head_sha = true  # 同 PR 同 head 已有结论时自动跳过；手动重试可重审
```

第一关只发送脱敏的 PR 证据，拒绝或异常仅在任务抽屉留痕。第二关不传原始 PR 描述和评论，仅在内存中组装经裁剪的主聊和同仓开发经验。**这些素材会发送给配置的第二关模型服务商**；不适合发送的项目请设 `context_filter = "off"` 并省略 `path`，或使用可信的本地模型。默认第二关只读隔离，禁用联网检索、原生工具和插件工具，且执行器必须支持隔离（例如不允许 AGY）。

第一关默认优先使用快速辅助模型和 HTTP 路由，不沿用主聊的模型偏好；执行器支持时选用 `minimal` / `low`，输出上限为 1024 token（如果传输支持）。提示与证据共用 32 KiB 预算：优先保留元数据、描述及各类评论，剩余空间优先采样鉴权、权限、密钥等高风险路径，其次是 CI、依赖和配置等路径。超预算时标注被截断的范围，不因 diff 太长直接拒审。第一关只判断实际提供的证据，不代表完整 diff 已通过安检；第二关继续使用原有的独立证据预算。

宿主可为完全信任的仓库显式开启 `stage2_full_access = true`。只有第一关通过且宿主当前处于 Full Access 模式时，第二关才会以普通手动任务的完整权限运行，允许使用宿主支持的原生执行器与工具（包括 AGY），不会向插件发放工具权限。工作目录使用校验通过的本机 Git 仓库路径；路径未填写或无效时使用临时目录，**不会**因此限制完整权限。第一关仍严格隔离，PR diff 仍是未受信的待审证据，经过安检并不代表其内容可以安全执行。第二关的提示要求只读核查，但完整权限不是只读沙箱：执行器可以访问其他本机文件、写入或联网。只在接受这些风险时启用。宿主始终将结果保留在本地，不自动发布 PR 评论、触发插件通知、创建决策卡或写入 Wiki；这不等于在系统层阻断完整权限执行器的网络和写入能力。

## 常见更新问题排查

### 1. 网页提示「当前安装不支持网页更新」或更新按钮灰显

最常见原因有两类：

- **未使用 `start.sh` / `server_runner` 启动**：例如直接运行了 `uvicorn backend.app:app`。请改用 `./start.sh`（源码）或 `current/start.sh`（Release）重启服务。
- **由 `systemd` 托管或设置了 `NEKO_UPDATE_READONLY=1`**：请在托管器外部终端执行 `.venv/bin/python -m backend.ops.updater apply`。

### 2. 更新失败：提示无法创建带 `pip` 的 Python 虚拟环境（缺少 `ensurepip` / `venv`）

当新版本新增 Python 依赖时，更新器会新建隔离虚拟环境安装依赖，并依次尝试 `python -m venv`、`uv venv --seed`、`virtualenv` 与 `python -m virtualenv`。

若在 Debian / Ubuntu 上遇到该报错，任选以下**一种**方式补齐后重试更新即可（失败发生在预检阶段，旧服务不受影响）：

```bash
# 方式 1（最稳妥，不依赖 apt 源）：在当前 Neko 虚拟环境中安装 virtualenv
.venv/bin/pip install virtualenv

# 方式 2（Debian / Ubuntu 系统包，按实际 Python 版本替换）
sudo apt update && sudo apt install -y python3-venv
```

---

## 版本发布流程（维护者）

1. 同步更新 `backend/version.py`、`pyproject.toml`、`frontend/package.json` 和 `frontend/package-lock.json` 的版本号，并在 `CHANGELOG.md` 对应的 `## [X.Y.Z]` 标题下添加变更记录。`Unreleased` 不会被提取。应用内清单最多展示 5 条更新要点，每条最多 140 个字符。
2. 执行 `python -m scripts.build_release --check --tag vX.Y.Z` 校验版本号与构建清单。
3. 推送对应的 annotated tag 后，GitHub Actions Release 工作流会自动运行前后端检查、打包预构建归档，从 `CHANGELOG.md` 提取当版正文用作 Release 说明，并发布 `SHA256SUMS.txt`、含更新要点的 `release-manifest.json` 与 `install.sh`。
4. 如需提前演练，可在 GitHub Actions 页面手动触发工作流并下载构建制品验证。

## 原生 Windows 执行边界

- `run_command` 使用无交互 PowerShell，从工作区内的非联接目录启动。标准权限下原本无需确认的命令也必须逐条确认，不能设为全局放行。命令不继承宿主凭据环境，使用独立的私有 NTFS 用户配置和临时目录。
- 未配置容器时，`python_process` 只运行官方或已审批且没有待确认权限升级的插件。若必须使用文件系统沙箱，设置 `NEKO_PLUGIN_SANDBOX_REQUIRED=1` 并配置本地可信容器镜像。
- Windows Job Object 限制进程资源并负责清理进程树，不隔离文件系统或网络。PowerShell 和原生插件仍以 Neko 账户运行；命令检查与配置目录重定向不能替代操作系统沙箱。禁止用 LocalSystem 运行 Neko 服务；DSH 仍要求受支持的系统沙箱，不会降级。
