<div align="center">

<img src="frontend/src/assets/avatar.png" alt="Neko Logo" width="88" />

# Neko

**本地优先的开源个人 AI 工作台——把日常对话、独立全屏 Living Wiki、后台多 CLI 执行器与开放插件平台融为一体**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/Version-0.9.3-d97757)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![React](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?logo=react&logoColor=111)](frontend/package.json)
[![Plugin Host](https://img.shields.io/badge/Plugin_Host-0.9.3-2f855a)](https://github.com/Browallia/neko-plugins)

在一条连贯的主会话里完成日常交流、待办推进与晨间简报阅读；所有个人资料、长期记忆与知识专页默认留在你自己的设备上，沉淀为带 SQLite FTS5 + 本地向量混合检索、独立全屏阅读编辑与双端交互式知识图谱的 **Living Wiki**。遇到改码、测试、代码评审或多步调研时，主会话会按 **Router / Worker** 分层交给后台并行调度 Codex CLI、Claude Code、DeepSeek 或本机 Ollama 执行，并支持 DAG 依赖续跑与中途纠偏。配合 **Plugin Host 0.9.3** 与独立插件配置页，你还可以安全接入苹果健康、Bark 推送以及自定义看板和简报，并在桌面浏览器与 iOS PWA 中获得一致体验。

[核心亮点](#核心亮点) · [快速开始](#快速开始) · [架构与目录](#架构与目录) · [运维与更新](#运维与更新) · [插件市场](https://github.com/Browallia/neko-plugins)

<br/>

<img src="assets/screenshots/hero-showcase.png" alt="Neko 桌面端插件设置与 iOS 健康看板" width="96%" />

</div>

---

## 核心亮点

| 能力模块 | 核心特性 |
| --- | --- |
| **独立全屏 Wiki 工作台** | 侧栏直达「Wiki」，支持桌面端三栏阅读/编辑、双链预览、右侧局部图谱与大纲、Git 快照回滚，顶部一键「返回主会话」 |
| **双端交互式知识图谱** | 桌面端与移动端触控均流畅可用的全局知识图谱，支持按空间与关系类型筛选、节点搜索定位与摘要预览 |
| **本地优先长期记忆** | 原始对话与附件索引默认存本机 SQLite，支持零依赖 FTS5（BM25 + CJK）与本机 Ollama 向量 RRF 混合检索 |
| **Dreaming 与晨间简报** | 夜间自动巡检停滞话题、收敛重复专页并提炼技能提案；晨间简报集成待办、话题待跟进操作（标记完成 / 暂停 / 恢复）与插件卡片 |
| **Router / Worker 多执行器** | 主会话负责轻快响应与分流，后台并行调度 Codex、Claude Code、DeepSeek、OpenAI 兼容接口及本机 Ollama，支持 DAG 依赖续跑与中途纠偏 |
| **开放插件平台（0.9.3）** | SHA-256 包校验、权限声明与密钥隔离存储；支持独立插件配置页、随包技能（Skill）、原生/沙箱看板与简报扩展 |
| **全端与自运维体验** | 适配 iOS PWA 沉浸式状态栏与安全区；内置优雅排水重启（`server_ctl`）、侧边栏版本提醒与可回滚升级器（`updater`） |

---

## 界面与功能展示

### 1. 独立全屏 Wiki 工作台与双端知识图谱

从左侧导航点击「**Wiki**」即可进入独立全屏工作台，顶部常驻「**返回主会话**」「目录」「阅读 / 图谱」模式切换与全局检索：

- **阅读与编辑工作台**：左侧按空间分组管理专页并提供结构巡检（冲突、断链、待复核等）；中间支持 CodeMirror 6 Markdown 编辑、实时预览与 `[[wikilink]]` 悬停/长按预览；右侧自动呈现局部图谱、大纲目录、出链/反链、原件溯源与演进日志。手工编辑的内容受保护，不被自动整理覆盖，且所有变更均可按 Git 快照一键回滚。
- **交互式全局知识图谱**：基于 `d3-force` 驱动，支持桌面端缩放拖拽与移动端触控手势；可按空间胶囊、连线类型（显式双链 / 语义关系 / 共现连线）与冲突状态筛选，点击节点即时预览摘要并直达专页。

<p align="center">
  <img src="assets/screenshots/desktop-wiki-workbench.png" alt="Neko 独立全屏 Wiki 阅读与编辑工作台" width="94%" />
</p>

<p align="center">
  <img src="assets/screenshots/desktop-wiki-graph.png" alt="Neko 独立全屏 Wiki 交互式知识图谱" width="94%" />
</p>

### 2. 主会话、晨间简报与话题生命周期

- **晨间简报与每周回顾**：汇总今日待办、活跃话题、昨夜 Wiki 整理进展以及已启用插件的健康/业务指标卡片，支持按历史日期回看。
- **话题生命周期与待跟进操作**：Dreaming 夜间整理会基于证据识别停滞或已收口的话题；在晨间简报、Dreaming 报告与空间面板中，可直接对单条待跟进执行忽略，或对整个话题「标记完成」「暂停」「恢复进行」。
- **侧边栏状态一目了然**：集中展示模型额度环、外观主题切换、PWA 安装入口与 `v0.9.3` 版本更新检查。

<p align="center">
  <img src="assets/screenshots/desktop-chat-briefing.png" alt="Neko 主会话、晨间简报与话题待跟进操作" width="94%" />
</p>

### 3. Router / Worker 多执行器编排与 DAG 续跑

- 主会话专注快响应问答、记忆检索与意图分流；需要读仓库、改代码、跑测试或深度调研的任务会交给后台并行执行，不阻塞当前对话。
- 支持自动检测并调用本机 `codex`、`claude` CLI，以及 DeepSeek、OpenAI 兼容接口和本机 Ollama；可用 `/dispatch` 显式指定执行器与模型，任务运行中支持中途追加或纠偏指令。
- 支持多子任务 **DAG 依赖续跑**（等待上游全部完成或全部成功后自动触发下游汇总）与结构化结项回传；全链路内置 L0–L3 操作风险分级、人工审批弹窗与敏感信息脱敏过滤。

<p align="center">
  <img src="assets/screenshots/desktop-subtask-orchestration.png" alt="主会话中的后台多执行器任务编排与结构化回传" width="94%" />
</p>

### 4. 插件中心、独立配置页与移动端 PWA

- **[官方插件市场（neko-plugins）](https://github.com/Browallia/neko-plugins)** 提供苹果健康、Bark 推送等官方与社区插件；安装与更新时自动校验 SHA-256 指纹、检查权限声明，并将各插件密钥隔离保存在本机数据目录。
- **独立插件配置页与看板预览**：支持内置声明式组件（KPI 卡片、双轴趋势图、堆叠条形图、热力图、提醒列表、数据表）及断网 CSP 沙箱 HTML 视图，可在配置页即时预览与按需启停插件技能（Skill）。
- **iOS / 桌面端 PWA**：支持添加到主屏幕，适配 iOS `black-translucent` 沉浸式状态栏与顶部安全区，在手机端同样可以流畅查看健康看板与操作知识图谱。

<p align="center">
  <img src="assets/screenshots/desktop-plugin-preview.png" alt="Neko 插件中心与独立插件配置看板预览" width="94%" />
</p>

---

## 快速开始

### Release 安装（预构建前端，推荐）

需要 Python `3.11+`（含 `venv` 或已安装 `virtualenv` / `uv`）、Bash 和 `curl`。Release 包已内置编译好的前端静态资源，安装和运行均**无需 Node.js**。

```bash
curl --fail --show-error --location -o install.sh \
  https://github.com/Browallia/neko-agent/releases/latest/download/install.sh
bash install.sh
```

- 默认安装到 `${XDG_DATA_HOME:-$HOME/.local/share}/neko-agent`，通过 `current/start.sh` 启动，持久数据位于安装目录的 `data/`。
- 常用参数：`--version v0.9.3` 指定版本、`--install-dir <目录>` 指定安装位置、`--dry-run` 预览操作、`--service systemd|launchd|runit` 输出托管配置示例。
- 离线或已有归档包时，可在含 `SHA256SUMS.txt` 与 `release-manifest.json` 的目录执行 `bash install.sh --archive ./neko-agent-v0.9.3.tar.gz`。

### 方式 A：交给编程助手一键部署（源码）

如果你正在使用 **Claude Code**、**Codex CLI**、**Cursor** 或其他能运行终端命令的编程助手，可直接复制以下指令：

```text
请帮我在当前工作目录部署并启动个人 AI 助手 Neko：

1. 如果当前已在仓库目录内，直接使用。如果需要克隆，请使用 `https://github.com/Browallia/neko-agent.git`。
2. 检查本机环境：确认 Python >= 3.11、Node.js >= 20、npm 与 git 可用；如有缺失请先提示我如何安装。
3. 创建虚拟环境 `.venv` 并安装后端依赖：`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`。
4. 进入 `frontend/` 执行 `npm ci && npm run build` 构建前端静态资源。
5. 如果根目录还没有 `.env`，从 `.env.example` 复制一份：
   - 保留默认数据目录（用户主目录下的 `.myagent`）和监听地址 `127.0.0.1:8000`；
   - 自动检测本机是否已安装并登录 `codex` / `claude` CLI，或运行着本机 Ollama（`http://127.0.0.1:11434`）；如果三者都没有，请询问我是否提供 `DEEPSEEK_API_KEY`（并把 `FAST_PROVIDER` 设为 `deepseek`），严禁把真实密钥打印到日志或提交进 Git；
   - 如需局域网或反向代理访问，帮我生成一段高强度随机 `AGENT_TOKEN` 写入 `.env`（仅本地回环访问可留空）。
6. 运行 `./start.sh` 启动服务（若 8000 端口被占用，改用 `PORT=8010 ./start.sh`），等待 `/api/health` 或首页返回 HTTP 200。
7. 完成后向我汇报：本地访问地址、当前使用的模型和服务，以及（如果设置了）`AGENT_TOKEN` 所在配置文件路径。
```

### 方式 B：手动 3 步本地启动（源码）

**环境要求**：Python `3.11+`、Node.js `20+`（含 `npm`）、Git。

```bash
# 1. 克隆仓库并安装 Python 后端依赖
git clone https://github.com/Browallia/neko-agent.git
cd neko-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 复制环境变量模板（可保持默认，启动后也可在「模型与额度」中图形化配置）
cp .env.example .env

# 3. 启动服务（frontend/dist 缺失或前端更新时会自动执行 npm ci && npm run build）
./start.sh
```

浏览器打开 `http://127.0.0.1:8000` 即可使用（更换端口可用 `PORT=8010 ./start.sh`）。

> **模型接入说明**：
> - 本机已安装并登录 `codex` 或 `claude` CLI 时，Neko 会自动发现并纳入模型选择器与后台执行器列表。
> - 使用 DeepSeek 或 OpenAI 兼容接口时，可在 `.env` 配置 `FAST_PROVIDER=deepseek` 与 `DEEPSEEK_API_KEY`，或在侧边栏「模型与额度」中绑定（保存在数据目录 `secrets.json`，不入库）。
> - 纯离线场景可启动本机 Ollama 并配置 `OLLAMA_FAST_MODEL`；额外设置 `OLLAMA_EMBED_MODEL=bge-m3` 即可开启消息与 Wiki 的本地混合向量检索。

---

## 架构与目录

### 分层概览

1. **交互与展示层（`frontend/`）**：React 19 + TypeScript + Vite 单页应用，内置独立全屏 Wiki 工作台（CodeMirror 6 + `d3-force` 双端图谱）、插件看板与 PWA 适配，通过 `/api/events` SSE 与后端实时同步。
2. **主会话与安全层（`backend/agent/`、`backend/safety/`）**：负责低延迟对话、上下文压缩、记忆调用与任务分流；所有工具与执行请求经过 L0–L3 风险分级、人工审批与脱敏过滤。
3. **执行器运行时（`backend/runtime/`）**：统一封装多 CLI（Codex / Claude Code）与 API/本地模型适配器，管理并发子任务队列、DAG 依赖续跑、额度查询与联网工具路由。
4. **本地记忆与知识引擎（`backend/core/`、`backend/knowledge/`）**：以 SQLite（含 FTS5）+ Markdown 文件 + 本地 Git 快照为核心，驱动 Living Wiki 编译、Dreaming 夜间整理、话题生命周期管理与晨间/每周简报生成。
5. **插件与运维层（`backend/plugins/`、`backend/ops/`）**：提供插件安装校验、密钥隔离、看板渲染与 Webhook 服务，以及优雅排水重启与事务化版本升级回滚。

### 仓库目录结构

```text
.
├── start.sh                    # 一键启动脚本（按需构建前端，默认监听 127.0.0.1:8000）
├── requirements.txt            # Python 后端依赖（FastAPI / Uvicorn / HTTPX / MCP / jsonschema）
├── pyproject.toml              # 项目元信息、Ruff 与 Pytest 配置（Python 3.11+）
├── .env.example                # 环境变量配置模板
├── backend/
│   ├── app.py                  # FastAPI 应用入口、鉴权中间件与路由装配
│   ├── version.py              # 应用版本（0.9.3）与构建标识
│   ├── api/                    # 主会话、Wiki、话题、审批、插件、技能与更新接口
│   ├── core/                   # 配置加载、SQLite 存储、混合检索与 SSE 事件分发
│   ├── agent/                  # 主会话循环、工具调用与上下文压缩
│   ├── runtime/                # 多模型/CLI 适配器、并发子任务、DAG 续跑与额度查询
│   ├── knowledge/              # Living Wiki、Git 快照、Dreaming、话题收口与简报
│   ├── plugins/                # Plugin Host、SHA-256 校验、密钥仓、看板与守护进程
│   ├── safety/                 # L0–L3 操作风险分级、审批与敏感信息脱敏
│   └── ops/                    # server_runner / server_ctl 优雅重启与 updater 升级回滚
├── frontend/                   # React 19 + TypeScript + Vite 前端（含独立 Wiki 与 PWA）
├── tests/                      # 后端自动化测试套件
└── assets/screenshots/         # README 展示截图（全部使用脱敏演示数据）
```

---

## 常用配置

完整配置项见 [`.env.example`](.env.example)，常用环境变量如下：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_HOME` / `PERSONAL_AGENT_HOME` | `~/.myagent` | 本地数据目录（存放 SQLite、Living Wiki、技能、快照与密钥） |
| `AGENT_TOKEN` / `PERSONAL_AGENT_TOKEN` | 空 | 访问令牌。仅本机 `127.0.0.1` 访问可留空；经反向代理或局域网访问时必填 |
| `AGENT_LAN` | 空 | 可选，服务端所在内网 IPv4 地址与掩码（如 `192.168.1.100/24`） |
| `FAST_PROVIDER` | `local` | 主会话默认提供方，可设为 `deepseek` 或 `local` |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | — | DeepSeek 或 OpenAI 兼容接口密钥与地址（也可在网页端绑定） |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` | 本机 Ollama 地址及可选向量模型（如 `bge-m3`） |
| `SUBTASK_CONCURRENCY` | `3` | 后台并发子任务上限 |
| `PERSONAL_AGENT_PLUGIN_REGISTRY` | 官方 `neko-plugins` 索引 | 自定义插件市场 HTTPS 索引地址或本地索引路径 |

---

## 运维与更新

### 健康探针与优雅安全重启

通过 `./start.sh` 或 `.venv/bin/python -m backend.ops.server_runner` 启动时，收到 `SIGTERM` / `SIGINT` 会提前通知并关闭 `/api/events`，前端自动无感重连并同步最新状态。

- `GET /api/health` 正常返回 `200 {"status":"ok"}`，进入关机排水时返回 `503 {"status":"draining"}`；本机直连或携带有效令牌可读取版本、PID、启动时间、主聊活跃状态与在途子任务数。反向代理请透传 `Forwarded` 或 `X-Forwarded-For`。
- 使用 `server_ctl` 可等待主会话与后台子任务空闲后再平滑重启：

```sh
.venv/bin/python -m backend.ops.server_ctl restart
.venv/bin/python -m backend.ops.server_ctl status
```

- 默认最多等待 60 秒（支持 `--wait-idle`、`--delay`、`--force`、`--detach`），超时记录 `deferred_busy`；`scheduled` 表示受理，`verified` 表示新实例已通过探针。
- 外部托管优先支持 `NEKO_RESTART_CMD`、`config.toml` 的 `[server].restart_cmd`、runit `runsv` 及 `NEKO_RESTART_MODE=supervised`；自托管支持原参数重建进程与 `NEKO_ROLLBACK_CMD` 失败回滚。环境变量按「启动环境 > 项目 `.env` > 数据目录 `server.env`（`0600` 权限）」顺序加载。

### 检查、更新与回滚

侧边栏底部显示当前版本号，点击即可检查更新；发现新版本时顶部会弹出提示，支持一键更新或忽略该版本。也可以直接使用 CLI：

```sh
python -m backend.ops.updater check
python -m backend.ops.updater apply
python -m backend.ops.updater status
python -m backend.ops.updater rollback
```

- 更新流程会等待会话、子任务、审批与简报排空后再切换；标准库 `venv` 不可用时自动回退至 `virtualenv` 或 `uv`。
- 涉及数据库 schema 变更时，回滚会自动保留当前快照至 `backups/pre-rollback-*.sqlite3` 后再恢复升级前快照。
- 可通过 `NEKO_UPDATE_ENABLED=0` 关闭检查、`NEKO_UPDATE_READONLY=1` 禁用网页触发更新（systemd 默认只读），或用 `NEKO_UPDATE_MANIFEST_URL` 指定自定义 HTTPS 发布源。

---

## 开发测试与协作

### 开发与测试命令

```bash
# 安装代码检查与测试依赖
.venv/bin/python -m pip install ruff pytest

# 后端静态检查与单元测试
.venv/bin/ruff check backend tests
.venv/bin/python -m pytest -q

# 前端类型检查、生产构建、单元测试与浏览器测试
(cd frontend && npm run build && npm test)
(cd frontend && npm run test:browser)
```

### 版本发布

更新 `backend/version.py`、`pyproject.toml`、`frontend/package.json` 和 `frontend/package-lock.json` 的版本号，并在 `CHANGELOG.md` 增加对应条目后，运行 `python -m scripts.build_release --check --tag vX.Y.Z` 校验一致性。推送对应的 annotated tag 后，GitHub Actions Release 工作流会自动运行前后端检查、构建预编译归档，并发布 `SHA256SUMS.txt`、`release-manifest.json` 与 `install.sh`。

### 插件生态与参与贡献

- **官方插件市场**：**[https://github.com/Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)**（MIT 协议）——收录苹果健康、Bark 推送等官方与社区插件，以及插件清单（`manifest.json`）开发规范。
- **参与贡献**：欢迎提交 Issue 或发起 Pull Request。提交前请确保后端 `ruff check` / `pytest` 与前端 `npm run build` / `npm test` 全部通过，且不要在代码、测试、截图或文档中引入真实密钥、隐私数据或本机绝对路径。
