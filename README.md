<div align="center">

<img src="frontend/src/assets/avatar.png" alt="Neko Logo" width="88" />

# Neko

**可自部署的开源个人 AI 助手——把日常对话、本地长期记忆、后台多模型任务与开放插件装进同一个工作台**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![React](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?logo=react&logoColor=111)](frontend/package.json)
[![Plugin Host](https://img.shields.io/badge/Plugin_Host-0.9.3-d97757)](https://github.com/Browallia/neko-plugins)

在一个连贯的主会话里完成日常交流、待办跟进与晨间简报阅读；值得留存的个人偏好、研究笔记和项目决策会默认保存在本机，整理成可检索、可回溯的 SQLite 索引与独立全屏 Living Wiki 知识库。遇到代码改动、测试评审或多步调研，可以直接交由后台并行调度 Codex、Claude Code、DeepSeek 或本机 Ollama 执行，不打断当前对话。基于 Plugin Host 0.9.3 开放插件架构，你还可以接入苹果健康、Bark 推送以及自定义看板与简报，让助手贴合自己的生活与工程节奏。

[核心功能](#核心功能) · [快速开始](#快速开始) · [配置与测试](#常用配置与开发测试) · [插件市场](https://github.com/Browallia/neko-plugins)

<br/>

<img src="assets/screenshots/hero-showcase.png" alt="Neko 桌面端插件设置和 iOS 健康看板" width="96%" />

</div>

---

## 核心功能

### 本地记忆与知识库

1. **原始会话**：历史消息和附件信息保存在 SQLite 中，原文以只读文件保存。
2. **个人资料与交互规则**：分别保存在 `memory/profile.md` 和 `memory/behavior.md`。个人资料默认留在设备上。
3. **知识库（Living Wiki）**：将值得长期保留的研究、规范和决策归入 Markdown 专页，相同主题会合并。自动整理会保留手工编辑的内容，知识库可通过本地 Git 快照恢复。
4. **独立全屏工作台与知识图谱**：从侧边栏「Wiki」直达全屏阅读/编辑工作台，顶部一键「返回主会话」；支持中英文全文搜索、局部/全局交互式知识图谱（桌面端与移动端触控均可用），可选用 Ollama 在本机按语义搜索。

夜间整理（界面中的「Dreaming 记忆」）会先检查停滞事项、过期待办和失效的知识库链接，再找出重复条目和互相矛盾的记录。需要确认的事项会汇入晨间简报或每周回顾，并支持在简报与空间面板中直接对跟进事项执行标记完成、暂停或恢复。

<p align="center">
  <img src="assets/screenshots/desktop-wiki-graph.png" alt="独立全屏 Wiki 工作台与交互式知识图谱" width="94%" />
</p>

### 主会话与后台任务

- 日常问答、待办和偏好设置在主会话中完成。修改代码、运行测试、评审和多步调研可以交给后台处理，期间仍可继续聊天。
- 后台任务会推送进度和结果，隐藏令牌、邮箱和其他敏感信息。任务运行中可追加或修正指令，也可用 `/dispatch` 手动指定执行工具和模型。
- 支持 Codex、Claude Code、DeepSeek、OpenAI 兼容接口和本机 Ollama。
- 系统按操作风险决定是否放行、请求确认或直接阻止。iOS 用户可将网页应用添加到主屏幕。

<p align="center">
  <img src="assets/screenshots/desktop-subtask-orchestration.png" alt="主会话中的后台任务进度与结果" width="94%" />
</p>

### 插件平台（Plugin Host 0.9.3）

[官方插件市场](https://github.com/Browallia/neko-plugins)提供苹果健康、Bark 推送等插件。宿主在安装和更新时校验包的 SHA-256 指纹，检查声明的权限，并分别保存各插件的密钥。

- **插件技能（Skill）**：插件启用后可载入随包提供的操作说明，用户可单独启停或用本地同名技能覆盖。
- **看板**：插件可用内置组件展示指标、双轴趋势图、堆叠条形图、热力图、提醒列表和数据表，也可用隔离且无法联网的 HTML 展示自定义图表。各视图可设置为立即显示或点击后加载，并在配置页预览。
- **简报**：插件可在晨间简报和每周回顾中加入自己的内容，单个插件超时或失败时其余内容仍可生成。可按日期查看历史简报。

例如，苹果健康插件可通过本地 Webhook 或 WebDAV 同步睡眠、静息心率、步数和心率变异性。顶部主图展示了桌面端的插件看板设置和 iOS 上的健康看板。

---

## 快速开始

### Release 安装（预构建前端）

需要 Python 3.11+（含带 pip 的 `venv`，或安装了 `virtualenv`）、Bash 和 `curl`。Release 已包含前端制品，安装和运行均无需 Node.js。

```bash
curl --fail --show-error --location -o install.sh \
  https://github.com/Browallia/neko-agent/releases/latest/download/install.sh
bash install.sh
```

按安装脚本输出的启动命令运行。默认安装到 `${XDG_DATA_HOME:-$HOME/.local/share}/neko-agent`，通过 `current/start.sh` 启动，持久数据放在安装目录的 `data/`。使用 `--version v0.9.3` 选择指定发行版，`--install-dir <目录>` 指定位置，`--dry-run` 预览。已有 Release 包、`SHA256SUMS.txt` 和 `release-manifest.json` 时，可在同一目录使用 `bash install.sh --archive ./neko-agent-v0.9.3.tar.gz`。Python 依赖仍通过 pip 安装，可按需预配本地包索引。

使用 `--service systemd`、`--service launchd` 或 `--service runit` 查看托管示例。安装器用于新安装，可重复执行同一版本的安装。源码部署与开发可使用下面的方式。

### 方式 A：交给编程助手安装

如果你正在使用 **Claude Code**、**Codex CLI**、**Cursor** 或其他能运行终端命令的编程助手，可复制下面的安装指令：

```text
请帮我在当前工作目录部署并启动个人 AI 助手 Neko：

1. 如果当前已在仓库目录内，直接使用。如果需要克隆，请使用 `https://github.com/Browallia/neko-agent.git`。
2. 检查本机环境：确认 Python >= 3.11、Node.js >= 20、npm 与 git 可用；如有缺失请先提示我如何安装。
3. 创建虚拟环境 `.venv` 并安装后端依赖：`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`。
4. 进入 `frontend/` 执行 `npm ci && npm run build` 构建前端静态资源。
5. 如果根目录还没有 `.env`，从 `.env.example` 复制一份：
   - 保留默认数据目录（用户主目录下的 `.myagent`）与默认监听地址 `0.0.0.0:8000`（首次启动会自动在 `$AGENT_HOME/token` 生成 `0600` 强主令牌，本机 `127.0.0.1:8000` 免密直开，局域网/反代强制令牌或扫码设备配对；如需仅监听本机可设 `HOST=127.0.0.1`）；
   - 自动检测本机是否已安装并登录 `codex` / `claude` CLI，或运行着本机 Ollama（`http://127.0.0.1:11434`）；如果三者都没有，请询问我是否提供 `DEEPSEEK_API_KEY`（并把 `FAST_PROVIDER` 设为 `deepseek`），严禁把真实密钥打印到日志或提交进 Git；
   - 如需在服务器或共享开发机上强制本机也输入令牌，设置 `AGENT_TOKEN` 或 `NEKO_LOCAL_NO_AUTH=1`。
6. 运行 `./start.sh` 启动服务（若 8000 端口被占用，改用 `PORT=8010 ./start.sh`），等待 `/docs` 或首页返回 HTTP 200。
7. 完成后向我汇报：本地访问地址、当前使用的模型和服务，以及主令牌文件路径（严禁输出令牌明文）。
```

### 方式 B：手动 3 步本地启动

**环境要求**：Python `3.11+`、Node.js `20+`（含 `npm`）、Git。

```bash
# 1. 克隆仓库并安装 Python 后端依赖
git clone https://github.com/Browallia/neko-agent.git
cd neko-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 复制最小环境变量模板（可先保持默认，启动后在「模型与额度」页面图形化配置密钥与 CLI）
cp .env.example .env

# 3. 启动服务（start.sh 会在 frontend/dist 缺失或前端源码更新时自动执行 npm ci && npm run build）
./start.sh
```

启动完成后，本机浏览器打开 `http://127.0.0.1:8000` 即可免密直开；前台终端会同时显示一次性手机扫码配对二维码（后台守护进程可随时运行 `.venv/bin/python -m backend.ops.server_ctl pair` 生成配对码）。如需仅监听本机可设 `HOST=127.0.0.1`，如需更换端口可执行 `PORT=8010 ./start.sh`。

> **接入模型提示**：
> - 本机已登录 `codex` 或 `claude` CLI 时，Neko 会自动检测并纳入模型选择器；
> - 使用 DeepSeek 或其他 OpenAI 兼容接口，可在 `.env` 中设置 `FAST_PROVIDER=deepseek` 与 `DEEPSEEK_API_KEY`，或启动后在左侧底部的「模型与额度」中填写；
> - 使用纯离线模式时，启动本机 Ollama 并配置 `OLLAMA_FAST_MODEL`（可选配置 `OLLAMA_EMBED_MODEL=bge-m3` 启用本机语义搜索）。

---

## 常用配置与开发测试

### 局域网访问与手机扫码直连

- **默认监听与回环模式**：默认监听 `0.0.0.0:8000` 全网卡，同局域网设备可直接访问；如需仅限本机访问，可设置 `HOST=127.0.0.1` 切回纯回环模式。
- **自动主令牌与覆盖方式**：未显式配置 `AGENT_TOKEN` / `PERSONAL_AGENT_TOKEN` 时，首次启动会在 `$AGENT_HOME/token` 以 `0600` 权限原子落盘强随机主令牌；此时本机回环（`127.0.0.1` / `::1`）免密直开，局域网与反向代理来源强制鉴权。显式设置 `AGENT_TOKEN` 后将覆盖文件令牌并对所有来源强制鉴权；若希望自动令牌模式下本机也强制鉴权，可设置 `NEKO_LOCAL_NO_AUTH=1`。
- **终端半块字符二维码与 CLI 配对**：通过 `./start.sh` 或 `server_runner` 在交互式终端前台启动时，会自动打印紧凑的半块字符（UTF-8 half-block）手机扫码配对二维码（设置 `NEKO_NO_BANNER=1` 可关闭）；后台运行时可随时执行 `.venv/bin/python -m backend.ops.server_ctl pair` 生成一次性配对二维码与 8 位配对码。
- **前端四场景出码与 8 位配对码直连**：在左侧边栏「设备」弹窗中，系统会按当前网络环境自动适配四类接入场景——局域网 IP、VPN/私有网络地址、远程隧道或 `NEKO_PUBLIC_URL` 自定义 HTTPS 反向代理地址（含当前浏览器反代地址），以及纯回环 `HOST=127.0.0.1` 受限提示。手机扫码可直接换取独立设备令牌；不便扫码时，也可在登录页输入框直接输入 8 位一次性配对码（与主令牌共用输入框，支持自动识别并在令牌冲突时安全回退）完成直连。

### 健康探针与安全重启

用 `./start.sh` 或 `.venv/bin/python -m backend.ops.server_runner` 启动后端。两者都在收到 `SIGTERM` 或 `SIGINT` 时通知并关闭 `/api/events`，浏览器会自动重连并同步状态。直接使用 `python -m uvicorn backend.app:app` 仍可运行应用和健康探针。启用重启 CLI 和提前关闭 SSE 需要使用 `server_runner`。

`GET /api/health` 正常时返回 HTTP 200 和 `{"status":"ok"}`，进入关机时仍能接收的探针返回 HTTP 503 和 `{"status":"draining"}`。直连回环或携带有效令牌的调用还会得到版本、PID、启动时间、主聊活跃状态和在途子任务数。反向代理转发请求时应带上 `Forwarded` 或 `X-Forwarded-For`，以便区分代理与本机直连。

```sh
.venv/bin/python -m backend.ops.server_ctl restart
.venv/bin/python -m backend.ops.server_ctl status
.venv/bin/python -m backend.ops.server_ctl pair
```

- 默认最多等待 60 秒，待主聊与子任务稳定空闲后再停旧服务。超时会记录 `deferred_busy`。可用 `--wait-idle` 调整等待时间，`--delay` 延后开始等待，`--force` 跳过等待。子任务内自动异步提交，手动调用也可加 `--detach`。看到 `scheduled` 表示重启申请已受理，`verified` 表示新实例已通过探针。
- 外部托管优先。在**服务启动环境**配置 `NEKO_RESTART_CMD`，或在数据目录的 `config.toml` 里配置 `[server]` 的 `restart_cmd`。命令按参数拆分后直接执行。直接由 runit 的 `runsv` 托管时会使用其自动拉起行为。其他托管器若已配置在进程正常退出后自动拉起，可设置 `NEKO_RESTART_MODE=supervised`。托管器替换整个进程组、控制组或容器时，应在新实例中保留同一数据目录和监听配置，以便接续探活和状态落盘。容器内的 PID 1 可以重复，接续校验会同时核对启动时间。
- 自托管时，独立会话会按原工作目录、启动参数和环境重建进程并追加写入数据目录的 `server.log`。可设置 `NEKO_ROLLBACK_CMD`，在替换启动失败后恢复部署，再用同一启动入口验证回滚结果。`--timeout` 默认 30 秒，分别限制停止和探活阶段。`--force-kill` 需要 Linux pidfd 支持。默认的 HTTP 优雅关机等待上限为 15 秒，可用 `GRACEFUL_SHUTDOWN_TIMEOUT` 调整。
- 环境变量按启动环境、项目 `.env`、数据目录 `server.env` 的优先级加载。请事先用 `AGENT_HOME` 或 `PERSONAL_AGENT_HOME` 选定数据目录，`server.env` 须属于当前用户且采用 `0600` 权限。每个数据目录运行一个受控后端，重启状态和控制器日志位于数据目录的 `runtime/restart_status.json` 和 `runtime/restart.log`。

### 检查、更新与回滚

在侧边栏底部版本号或「模型与额度」的「应用版本」检查并发起更新，也可从运行中的安装目录用当前 Python 环境执行以下命令。更新会等待主会话、子任务、审批和简报等操作排空。排队期间可在网页取消。

```sh
python -m backend.ops.updater check
python -m backend.ops.updater apply
python -m backend.ops.updater status
python -m backend.ops.updater rollback
```

- Release 托管服务从固定入口 `current/start.sh` 启动。Git 安装使用 `start.sh`，要求跟踪上游分支、工作区干净且能快进到发布标签。容器镜像等外部托管安装支持版本发现。
- 更新进程必须在重启后继续运行。托管器应在服务退出后自动拉起。systemd 默认为网页只读。systemd 或其他在重启时清理整个控制组的托管器应从其外部使用 CLI 发起更新。若已配置托管器保留更新进程，可用 `NEKO_UPDATE_READONLY=0` 开启网页更新。发生中断时用 `updater status` 读取事务状态，再用 `updater rollback` 恢复切换。
- 回滚升级后的数据库 schema 时，系统先保留当前数据库快照，再恢复升级前快照。升级后新增的数据保留在 `backups/pre-rollback-*.sqlite3` 中。
- 网页更新需要本机直连（自动令牌且未设 `NEKO_LOCAL_NO_AUTH=1`）或有效主令牌（普通扫码设备令牌不可触发更新）。设置 `NEKO_UPDATE_READONLY=1` 可关闭网页应用与取消操作。设置 `NEKO_UPDATE_ENABLED=0` 可关闭版本发现和更新。配置镜像时，由管理员通过 `NEKO_UPDATE_MANIFEST_URL` 指定可信的公开 HTTPS 发布源。

### 常用环境变量（`.env`）

完整说明见 [`.env.example`](.env.example)，常用项如下：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址与端口。设为 `HOST=127.0.0.1` 可切回纯本机回环监听 |
| `AGENT_HOME` / `PERSONAL_AGENT_HOME` | 用户主目录下的 `.myagent` | 存放 SQLite、Markdown 知识库、技能与密钥 |
| `AGENT_TOKEN` / `PERSONAL_AGENT_TOKEN` | 自动生成 | 留空时首次启动自动在 `$AGENT_HOME/token`（`0600`）生成强主令牌（本机回环免密、局域网/反代强制鉴权）；显式设置时全来源强制鉴权 |
| `NEKO_LOCAL_NO_AUTH` | `0` | 设为 `1` 时，即使使用自动主令牌，本机回环也必须携带令牌（推荐用于多用户共享开发机或本机反代未透传代理头的场景） |
| `NEKO_NO_BANNER` | `0` | 设为 `1` 时禁用交互式终端启动横幅与二维码输出 |
| `AGENT_LAN` | 空 | 历史兼容项：局域网免密模式（如 `192.168.1.100/24`）；留空即可使用自动强令牌 + 扫码配对 |
| `NEKO_PUBLIC_URL` | 空 | 可选，自定义 HTTPS 反向代理基址（多个用逗号分隔）；部署反代时请透传 `Host` 与 `X-Forwarded-For` / `Forwarded` 头 |
| `FAST_PROVIDER` | `local` | 默认模型服务，可设为 `deepseek` 或 `local` |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | — | DeepSeek 或 OpenAI 兼容接口密钥与地址（也可在界面中设置） |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` | 本机 Ollama 地址与可选本地向量模型（如 `bge-m3`） |
| `SUBTASK_CONCURRENCY` | `3` | 可同时运行的后台任务上限 |
| `PERSONAL_AGENT_PLUGIN_REGISTRY` | 官方 `neko-plugins` 索引 | 自定义插件市场 HTTPS 索引地址或本地索引路径 |

### 仓库目录结构

```text
.
├── start.sh                    # 一键启动脚本（按需构建前端，默认绑定 0.0.0.0:8000）
├── requirements.txt            # Python 后端依赖（FastAPI / Uvicorn / HTTPX / MCP / jsonschema）
├── pyproject.toml              # Ruff 与 Pytest 配置（Python 3.11+）
├── .env.example                # 环境变量配置模板
├── backend/
│   ├── app.py                  # FastAPI 应用入口、鉴权与路由装配
│   ├── api/                    # 主会话、消息、审批、插件、技能、待办和话题接口
│   ├── core/                   # 配置、SQLite 存储、搜索和事件分发
│   ├── agent/                  # 主会话、工具调用和上下文管理
│   ├── runtime/                # 模型接入、后台任务、联网搜索和用量查询
│   ├── knowledge/              # 知识库、Git 快照、夜间整理和简报
│   ├── plugins/                # 插件安装、权限校验、看板、密钥和 Webhook
│   └── safety/                 # 操作风险分级、审批和敏感信息处理
├── frontend/                   # React 19、TypeScript 和 Vite 前端（可添加到主屏幕）
├── tests/                      # 后端自动化测试套件
└── assets/screenshots/         # README 展示截图（使用示例数据）
```

### 开发与测试命令

```bash
# 安装代码检查与测试依赖
.venv/bin/python -m pip install ruff pytest

# 后端静态检查与单元测试
.venv/bin/ruff check backend tests
.venv/bin/python -m pytest -q

# 前端类型检查、构建与单元测试
(cd frontend && npm run build && npm test)
```

---

## 版本发布

更新 `backend/version.py`、`pyproject.toml`、`frontend/package.json` 和 `frontend/package-lock.json` 的版本号，并在 `CHANGELOG.md` 增加对应条目。用 `python -m scripts.build_release --check --tag vX.Y.Z` 校验版本。推送对应的 annotated tag 后，Release 工作流会运行后端与前端检查，构建归档，并发布 SHA-256 校验文件、机器可读清单和安装脚本。可先在 Actions 手动运行工作流演练打包并下载制品。

## 插件与贡献

- **官方插件市场**：**[https://github.com/Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)**（MIT 协议）——收录苹果健康、Bark 推送等官方与社区插件，以及插件清单（`manifest.json`）开发规范。
- **参与贡献**：欢迎提交 Issue 反馈使用问题或发起 Pull Request。提交前请确保后端 `ruff check` / `pytest` 与前端 `npm run build` / `npm test` 全部通过，且不要在代码、测试或文档中引入真实密钥与本机绝对路径。
