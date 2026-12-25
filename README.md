<div align="center">

<img src="frontend/src/assets/avatar.png" alt="Neko Logo" width="88" />

# Neko

**可自部署的开源个人 AI 助手：一边对话，一边整理知识、编排后台任务，还能通过插件接入更多工具。**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![React](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?logo=react&logoColor=111)](frontend/package.json)
[![Plugin Host](https://img.shields.io/badge/Plugin_Host-neko--plugins-d97757)](https://github.com/Browallia/neko-plugins)

[核心功能](#核心功能) · [快速开始](#快速开始) · [版本检查与更新](#版本检查与更新) · [部署与运维](docs/deployment-and-ops.md) · [更新日志](CHANGELOG.md)

<img src="assets/screenshots/tide-chat.webp" alt="桌面端主会话，左侧显示自动归类空间，会话内实时呈现后台任务进度" width="100%" />

<sub>桌面端主会话 · 所有产品截图均取自本地构建，使用虚构演示数据。</sub>

</div>

---

## 核心功能

### 主会话与实时主题聚合

- **轻量主会话**：在单一主会话中完成日常问答、待办跟进与晨报阅读；复杂任务异步交给后台执行，零散对话则按主题自动沉淀到对应空间。
- **实时主题聚合**：配置辅助模型后，符合条件的回合在答复结束（如有后台任务，则等任务结束）后异步归类到空间，延续或新建主题并更新进展。空间面板汇集相关回合、子任务和待办，不必等到夜间整理。
- **Dreaming 与简报**：夜间整理会补聚合近期漏归类的记录，检查停滞事项、过期待办和知识库链接；可在晨报或空间面板将跟进主题标记完成、暂停或恢复。已有数据可按[存量会话补聚合指南](docs/deployment-and-ops.md#存量会话主题补聚合)处理。

### 本地记忆与 Living Wiki

历史消息和附件索引存放在本机 SQLite；个人资料与交互规则分别保存在 `memory/profile.md` 和 `memory/behavior.md`。使用外部模型或插件时，被发送的上下文仍受相应服务的数据政策约束。

把值得长期保留的研究、规范和决策写成 Markdown 专页。独立全屏 Wiki 工作台支持搜索、阅读、编辑、双链预览及局部／全局交互式知识图谱，图谱也支持移动端触控。可配置 Ollama 做本地语义检索，通过 Git 快照恢复知识库内容。

<p align="center">
  <img src="assets/screenshots/tide-wiki-graph.webp" alt="独立 Wiki 工作台的全局知识图谱，显示专页之间的连线及节点详情" width="100%" />
</p>

### 后台任务与多模型编排

- 把代码改动、测试、只读评审或多步调研派给后台，按需选择执行器与模型，主会话仍可继续使用。支持 Codex、Claude Code、DeepSeek（含可选的 DSH 执行器）等，见[接入模型](#接入模型)。
- 独立任务可并发执行，也可声明上游依赖串成流水线。子任务看板按编排分组，按状态筛选时保留可展开的上下游上下文；点开任务可查看执行记录、追加指令或阅读已生成的报告。
- 执行过程会回传进度与结果。宿主对文本进行敏感信息处理，并按操作风险放行、要求确认或阻止；请仍然避免在提示词、日志及报告中写入密钥。

<p align="center">
  <img src="assets/screenshots/tide-subtask-board.webp" alt="子任务看板，显示流水线分组、上游依赖、进行中与失败等状态" width="100%" />
</p>

### 插件中心与官方生态

在「已安装」管理插件，在「插件市场」浏览[官方插件仓库](https://github.com/Browallia/neko-plugins)，也可使用自定义索引。官方插件包括：

- [**自定义主题**](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-custom-theme)：不用写后台代码，就能 DIY 浅色与深色配色、字体和圆角；还能上传头像插画与聊天壁纸，一键调整界面质感。
- [**苹果健康**](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-apple-health)：同步 Apple Health 的睡眠、心率和运动数据，获得日常恢复建议、健康早报和每周趋势回顾。
- [**远程连接 / 跨网访问**](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-tunnel)：将本机 Neko 安全映射到外网 HTTPS，方便手机扫码直连、随时跨网使用。

另有 Bark 推送、自定义模型与代理等官方插件。安装时会校验插件包、检查权限，并隔离保存密钥。

- **展示与提醒**：插件可提供技能、指标看板、晨间简报／每周回顾区块，以及主会话提醒或待确认卡片。提醒不会作为普通对话排队调用模型。
- **独立工作台与接口**：可注册导航和角标，加载随包提供的 UI；插件也可提供宿主路由或在声明 `runtime:invoke` 权限后调用宿主模型。自定义 HTML 看板在离线沙箱中渲染；独立工作台的脚本以宿主同源权限执行，**只安装和启用可信插件**。
- **宿主兼容性**：安装前检查 `min_pa_version`。`api`、`attention`、`workspace.nav`、`runtime:invoke` 要求宿主 ≥ 1.2.0；[`runtime_provider`](docs/runtime-providers.md) 要求 ≥ 1.1.0。提醒须声明 `attention:publish`；插件 API 响应需显式设置对应的 `Content-Type` 才能进入宿主的文本脱敏流程。
- **插件开发**：新插件使用 [`neko_plugin_sdk` 与受管 `ctx.http`](docs/plugin-sdk.md)；宿主继续兼容旧清单和导入入口。

<p align="center">
  <img src="assets/screenshots/tide-plugin-center.webp" alt="插件中心已安装页，显示健康、推送和示例工作台插件的状态与配置入口" width="100%" />
</p>

---

## 快速开始

> **启动建议**：请始终通过 **`./start.sh`**（源码安装）或 **`current/start.sh`**（Release 安装）启动。
> 它会自动拉起受控运行器 `server_runner`，支持本机免密访问、手机扫码配对，并在符合条件的安装中支持网页发起更新。
> 请勿直接裸跑 `uvicorn backend.app:app`，否则将无法使用网页平滑更新与安全重启。

### 方式 1：Release 一键安装（推荐，无需 Node.js）

只需 Python `3.11+`（含带 pip 的 `venv`，或已装 `virtualenv`）、Bash 和 `curl`：

```bash
curl --fail --show-error --location -o install.sh \
  https://github.com/Browallia/neko-agent/releases/latest/download/install.sh
bash install.sh
```

默认安装到 `${XDG_DATA_HOME:-$HOME/.local/share}/neko-agent`，按脚本末尾提示执行 `current/start.sh` 即可启动（数据存放在安装目录的 `data/`）。常用选项：`--version <Release 标签>`、`--install-dir <目录>`、`--dry-run`、`--archive <Release 压缩包路径>`、`--service systemd|launchd|runit`。

### 方式 2：源码手动 3 步启动

需要 Python `3.11+`、Node.js `22.12+`（含 `npm`，建议使用 LTS）和 Git：

```bash
# 1. 克隆仓库并安装 Python 依赖
git clone https://github.com/Browallia/neko-agent.git
cd neko-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 复制最小配置模板（也可保持默认，启动后在「模型与额度」页面图形化配置）
cp .env.example .env

# 3. 启动服务（缺少或更新前端代码时会自动构建 frontend/dist）
./start.sh
```

启动后，本机浏览器打开 `http://127.0.0.1:8000` 即可免密直开；如需换端口可用 `PORT=8010 ./start.sh`，仅限本机访问可设 `HOST=127.0.0.1`。

<details>
<summary><strong>方式 3：复制指令交给编程助手（Claude Code / Codex / Cursor）自动安装</strong></summary>

```text
请帮我在当前工作目录部署并启动个人 AI 助手 Neko：

1. 如果当前已在仓库目录内，直接使用；否则克隆 `https://github.com/Browallia/neko-agent.git`。
2. 检查本机环境：确认 Python >= 3.11、Node.js >= 22.12、npm 与 git 可用；如有缺失请先提示我安装。
3. 创建虚拟环境并安装后端依赖：`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`。
4. 进入 `frontend/` 执行 `npm ci && npm run build` 构建前端静态资源。
5. 如根目录还没有 `.env`，从 `.env.example` 复制一份：
   - 保留默认数据目录 `~/.myagent` 与监听地址 `0.0.0.0:8000`（首次启动会自动在 `$AGENT_HOME/token` 生成 `0600` 强主令牌，本机免密直开，局域网/反代强制鉴权）；
   - 自动检测本机是否已登录 `codex` / `claude` CLI 或运行本机 Ollama（`http://127.0.0.1:11434`）；若三者都没有，询问我是否提供 `DEEPSEEK_API_KEY`（并将 `FAST_PROVIDER` 设为 `deepseek`），严禁打印真实密钥或提交进 Git。
6. 运行 `./start.sh` 启动服务（8000 端口被占用则改用 `PORT=8010 ./start.sh`），等待 `/api/health` 返回 HTTP 200。
7. 完成后向我汇报本地访问地址、当前模型服务以及主令牌文件路径（严禁输出令牌明文）。
```

</details>

### 接入模型

- 本机已登录 `codex` 或 `claude` CLI 时，Neko 会自动检测并加入模型选择器；
- 使用 DeepSeek 或 OpenAI 兼容接口，可在启动后进入「模型与额度」图形化填写，或在 `.env` 中设置 `FAST_PROVIDER=deepseek` 与 `DEEPSEEK_API_KEY`；
- 使用独立的 DeepSeek DSH 执行器时，在目标机器安装支持的 Node.js（`^24.22.3` 或 `>=26.13.1`）与 `@deepseek-ai/dsh`（`npm i -g @deepseek-ai/dsh`），并确保 Linux 的 `bwrap` 用户命名空间或 macOS 的 Seatbelt 可用。DSH 复用已绑定的 DeepSeek API Key，使用独立的 `native/dsh-local` 数据目录。环境探测通过后才会出现在主会话与子任务模型选择器；后台执行使用 Headless，主会话按需启动 ACP。
- 不使用外部模型服务时，可启动本机 Ollama 并配置 `OLLAMA_FAST_MODEL`（可选 `OLLAMA_EMBED_MODEL=bge-m3` 开启本地语义检索）。

### 远程与移动端访问

Neko 默认监听 `0.0.0.0:8000` 并自动生成主令牌（本机回环免密直开）；在局域网、VPN 或配置 `NEKO_PUBLIC_URL` 的反代/隧道环境下，可通过网页「设备」或 `server_ctl pair` 生成二维码与一次性配对码供手机端扫码访问，详细配置见[部署与运维进阶指南](docs/deployment-and-ops.md)。

---

## 版本检查与更新

进入「模型与额度 → 应用版本」，可检查 Release 版本、查看发布清单中的更新要点并打开完整发布说明。符合条件的安装可从网页发起更新：更新器会校验发布信息、等待会话与后台工作排空，再平滑重启；排队期间可取消。

| 安装方式 | 更新方式 |
| --- | --- |
| Release（`current/start.sh`） | 更新器切换 Release 槽位，持久化数据留在槽位之外。 |
| Git 源码（`./start.sh`） | 跟踪上游且工作区干净时，可快进到目标 Release 标签。若源码已到目标提交而进程仍是旧版，可重新准备产物和依赖后原地切换；此时没有旧源码可供自动回滚。 |
| 托管服务与容器 | `systemd` 默认在网页仅允许检查，可在服务外部终端执行更新；容器镜像等外部管理的安装应通过原部署方式更新。 |

网页发起更新需从允许本机免密访问的回环地址直连，或使用主令牌；普通配对设备令牌无权操作。也可在当前安装目录执行：

```bash
.venv/bin/python -m backend.ops.updater check
.venv/bin/python -m backend.ops.updater apply
.venv/bin/python -m backend.ops.updater status
.venv/bin/python -m backend.ops.updater rollback
```

托管服务、HTTPS 反代、安全重启、虚拟环境预检和数据恢复见[部署与运维进阶指南](docs/deployment-and-ops.md)及[更新与回滚限制](docs/deployment-and-ops.md#检查无感更新与回滚机制)。

---

## 常用配置与开发测试

### 核心环境变量（`.env`）

以下为日常最常用的配置项，全量运维与托管参数见 [`.env.example`](.env.example) 与 [部署与运维进阶指南](docs/deployment-and-ops.md#环境变量与配置加载优先级)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址与端口；设为 `HOST=127.0.0.1` 仅限本机访问 |
| `AGENT_HOME` | `~/.myagent` | 数据目录（SQLite、Living Wiki、技能与密钥） |
| `AGENT_TOKEN` | 自动生成 | 留空时自动生成主令牌（本机免密、外部鉴权）；显式设置后全来源强制鉴权 |
| `NEKO_PUBLIC_URL` | 空 | 可选，自定义 HTTPS 反代基址（用于手机扫码出码） |
| `FAST_PROVIDER` | `local` | 默认模型服务，可选 `deepseek` 或 `local` |
| `DEEPSEEK_API_KEY` | — | DeepSeek / OpenAI 兼容密钥（推荐在「模型与额度」中填写） |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` / 空 | 本机 Ollama 地址与可选本地向量模型（如 `bge-m3`） |
| `SUBTASK_CONCURRENCY` | `3` | 后台并发子任务上限 |

### 仓库目录结构

```text
.
├── start.sh                    # 推荐启动入口（自动拉起 server_runner，按需构建前端）
├── requirements.txt            # Python 后端依赖
├── pyproject.toml              # 项目元数据、Ruff 与 Pytest 配置（Python 3.11+）
├── .env.example                # 环境变量配置模板
├── docs/                       # 部署运维与运行时插件接入
├── scripts/                    # Release 打包及安装
├── backend/
│   ├── app.py                  # FastAPI 应用入口、鉴权与路由装配
│   ├── api/                    # 主会话、消息、审批、插件、技能、待办和话题接口
│   ├── core/                   # 配置、SQLite 存储、搜索和事件分发
│   ├── agent/                  # 主会话、工具调用和上下文管理
│   ├── runtime/                # 模型接入、后台任务、联网搜索和用量查询
│   ├── knowledge/              # 实时归类、Wiki、Git 快照、Dreaming 和简报
│   ├── ops/                    # 受控运行器、安全重启、更新器与主题补聚合命令
│   ├── plugins/                # 插件安装、权限校验、看板、密钥和 Webhook
│   └── safety/                 # 操作风险分级、审批和敏感信息处理
├── frontend/
│   ├── src/                    # Web 前端源码（React / TypeScript）
│   └── test/                   # 前端单元与 Playwright 浏览器测试
├── tests/                      # 后端自动化测试套件
└── assets/screenshots/         # README 展示截图
```

### 开发与测试命令

```bash
# 安装代码检查与测试依赖
.venv/bin/python -m pip install ruff pytest

# 后端静态检查与单元测试
.venv/bin/ruff check backend tests scripts
.venv/bin/python -m pytest -q

# 前端类型检查、构建与单元测试
(cd frontend && npm ci && npm run build && npm test)

# 浏览器测试（首次执行需安装浏览器及系统依赖）
(cd frontend && npx playwright install chromium webkit && npm run test:browser)
```

`test:browser` 会自动构建前端，并用仓库的 `.venv/bin/python` 启动隔离的本机后端来验证主题图片上传。
请先安装后端依赖；也可用 `NEKO_TEST_PYTHON` 指定已安装依赖的 Python。只验证上传流程可运行 `npm run test:theme-uploads`。

---

## 插件与贡献

- **官方插件市场**：**[https://github.com/Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)**（MIT 协议）——收录苹果健康、Bark 推送等官方与社区插件，以及插件清单（`plugin.json`）开发规范。
- **参与贡献**：欢迎提交 Issue 反馈问题或发起 Pull Request。提交前请确保后端 `ruff check` / `pytest` 与前端 `npm run build` / `npm test` 全部通过，且不要在代码、测试或文档中引入真实密钥与本机绝对路径。版本发布流程见 [部署与运维进阶指南](docs/deployment-and-ops.md#版本发布流程维护者)。
