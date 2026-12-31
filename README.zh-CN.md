<div align="center">

[English](./README.md) | **简体中文**

<img src="frontend/src/assets/avatar.png" alt="Neko Logo" width="88" />

# Neko

**可自部署的开源 Personal Agent 与本地 AI 工作台**

从日常对话与协作中持续习得个人偏好与工作规则；以轻量主会话承接即时交流与决策，由多模型后台引擎异步编排复杂任务，并将长期记忆分层沉淀为本地 Living Wiki 与知识图谱。

<sub><em>Neko（猫）：像一只独立安静的猫，平时不打扰，复杂任务在后台自主推进，越用越懂你的习惯——交给 Neko，放空大脑去撸猫。</em></sub>

[![Release](https://img.shields.io/github/v/release/Browallia/neko-agent)](https://github.com/Browallia/neko-agent/releases/latest)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?logo=react&logoColor=111)](frontend/package.json)
[![Plugins](https://img.shields.io/badge/Plugins-neko--plugins-d97757)](https://github.com/Browallia/neko-plugins)

[核心特性](#核心特性) · [插件扩展](#插件扩展) · [快速开始](#快速开始) · [版本与更新](#版本检查与更新) · [运维文档](docs/deployment-and-ops.md) · [更新日志](CHANGELOG.md)

<br />

<img src="assets/screenshots/hero-showcase.webp" alt="Neko v1.5.0 双端视图：左侧为桌面端主会话，右侧为 iPhone 上的深色全屏 PWA" width="100%" />

<sub>桌面端主会话与 iPhone PWA 双端视图 · 截图取自 v1.5.0 本地构建，使用虚构演示数据。</sub>

</div>

---

## 核心特性

### 持续习得个人习惯的 Personal Agent

Neko 并非无状态的被动问答客户端，而是能从日常对话与协作反馈中持续适配个人工作方式的 **Personal Agent**：

- **从会话中持续沉淀偏好**：在日常交流中表达的个人背景、协作与输出习惯以及模型分工偏好，会自动维护为可读可改的本地 Markdown 文件（`memory/profile.md`、`memory/behavior.md` 与 `memory/instructions.md`），无需反复手动编写系统提示词。
- **默认遵循并贯通任务派发**：已沉淀的协作规则与路由偏好会在后续主会话与后台子任务派发中默认生效（例如按个人习惯自动为代码修改、深度分析或轻量任务匹配执行器与模型）。
- **冲突主动确认与定期复核**：当新请求与既有偏好冲突时，Neko 会先通过交互确认卡征询处理方式（仅本次例外、沿用原偏好或更新记忆）再执行；长期未复核的画像与规则条目也会在定期整理中提示确认，防止记忆静默过时。

### 轻量主会话与异步后台编排

- **非阻塞主会话**：单一主会话专注即时问答、上下文调度与关键决策；代码修改、测试验证、只读评审和多步调研等耗时工作异步派发到后台执行，主会话持续保持即时响应。
- **并发执行与依赖流水线**：独立子任务并发运行（并发数可由 `SUBTASK_CONCURRENCY` 控制）；存在前后置关系的任务可声明上游依赖自动串接为流水线，在子任务看板按编排分组展示上下游上下文、运行状态与完整报告。
- **同角色接力**：子任务和接续计划组成统一 DAG。以「施工 → 评审 → 返工 → 复审」为例，两种角色各用独立会话；同链切回相同执行器、模型和角色时，可自动 `resume` 原会话并读取交接摘要。Pipeline 时间线可预填返工或独立评审指令。[工作树与基线](docs/subtask-workspaces.md)
- **任务内追问与中途纠偏**：点开任意子任务卡片即可在独立上下文中继续追问，不干扰主对话流。任务运行中默认采用「等当前步骤结束」（`queue` 模式）顺序处理追问，需要调整方向时可切换为「立刻调整方向」（`steer` 模式）软中断当前步骤；已完成任务则保留既有源码与推演上下文继续延展。
- **交互确认与安全边界**：需要人工方案选择或触及高风险操作时，后台通过交互确认卡或风险审批卡回到主会话等待确认。宿主在回传阶段对文本执行敏感信息处理，并按风险级别放行、要求确认或阻止（仍应避免在提示词、日志与报告中写入密钥）。

<p align="center">
  <img src="assets/screenshots/tide-subtask-board.webp" alt="子任务编排看板：按编排分组展示多步依赖流水线、并发派发、多模型分工与执行报告入口" width="100%" />
</p>

### 分层记忆与 Living Wiki

为兼顾主会话低延迟与跨多轮、跨话题的长期连续性，Neko 采用四层本地记忆与按需检索机制，而非将历史原文全量灌入上下文：

| 记忆层级 | 本地载体 | 上下文组装与检索策略 |
| --- | --- | --- |
| **长期规则与画像** | `memory/behavior.md`、`memory/instructions.md`、`memory/profile.md` | 协作规则与路由偏好常驻静态系统前缀（利于提示缓存复用）；个人画像按相关性与字符预算注入，默认仅本地模型携带（云端需显式开启） |
| **短期对话与压缩摘要** | 本机 SQLite 消息表、`session_compactions`（镜像 `memory/session_summary.md`） | 仅保留最近活跃回合；达到阈值或执行 `/compact` 时自动将早期历史压缩为结构化摘要，切换模型时自动附带上下文交接摘要 |
| **活跃主题与实时账本** | SQLite 话题空间、子任务、待办与复盘记录 | 每轮动态注入轻量指针：近期活跃主题进展，以及实时未闭环账本（进行中子任务、待确认选项、未完成待办与近期到期复盘） |
| **Living Wiki 知识库** | 互联 Markdown 专页、双链索引与 Git 快照 | 默认仅注入热点索引与本轮命中摘要；采用 **SQLite FTS5（中文二元分词 + 英文词干 BM25）与可选本机 Ollama 向量的混合检索（RRF 融合）** 并支持一跳双链扩展，查阅完整论据时再按需读取专页全文 |

- **实时话题归类与夜间 Dreaming**：配置辅助模型后，符合条件的对话回合及其关联后台任务结果会在结束后异步归入对应空间并更新进展；夜间空闲时段自动补聚合漏归类记录、核查停滞事项与过期待办，将值得长期留存的研究、规范与关键决策沉淀为互联 Markdown 专页并按需提出技能建议，晨报每日汇总核心进展与待处理项。存量历史数据可按 [存量会话主题补聚合指南](docs/deployment-and-ops.md#存量会话主题补聚合) 处理。
- **全屏 Wiki 工作台与知识图谱**：独立全屏 Wiki 工作台支持检索、阅读、编辑、双链预览、支持移动端触控的局部／全局交互式知识图谱及 Git 快照版本恢复。
- **Guardian**：只有本轮决策与相关专页的原则或待核对事项冲突时才提醒，同一问题 24 小时内最多一次。在主聊或专页点击「已核对」不会锁定正文。
- **数据本地优先**：历史消息、压缩摘要与附件索引存放在 `$AGENT_HOME` 下的本机 SQLite，画像、规则与专页均为明文 Markdown，随时可读可改。主动调用外部云端模型或第三方插件时，发送的上下文仍受对应服务的数据政策约束。

<p align="center">
  <img src="assets/screenshots/tide-wiki-graph.webp" alt="独立全屏 Wiki 工作台中的高密度全局知识图谱，展示跨主题节点与连线" width="100%" />
</p>

### 多模型协作

- **主流模型生态无感接入**：自动发现本机已登录的 Codex、Claude Code CLI，原生支持 GitHub Copilot CLI（ACP v1）与可接入 Gemini 的 AGY CLI；支持 DeepSeek（含可选 DSH）、OpenAI 兼容接口与本机 Ollama，并可通过 `runtime_provider` 插件扩展自定义模型或网关。
- **按任务分工协作**：同一话题或后台流水线的子任务可按个人偏好编排，为方案设计、代码实现、分析调研与独立只读评审分别匹配不同模型与不同推理强度，兼顾效果、响应速度与额度开销；本机 Ollama 向量模型还可用于本地语义检索。

### 执行权限、联网与用量

- **执行权限**：默认 `standard` 下，宿主按 L0 自动执行、L1 轻确认、L2 强审批、L3 拒绝处理。L2 一次性动作令牌只批准指定资源和参数。仅在可信设备开启 `full_access`；宿主 L3 底线仍有效。调研、设计和评审可调用本机工具、写入 `/tmp`，不改仓库由任务契约约束，不再由只读沙箱强制。
- **联网**：主聊和子任务默认联网。内置网页工具（`web_tools`）支持代理 Fake-IP（`198.18.0.0/15`）；内网与回环可关闭（`off`）、仅限白名单（`allowlist`）或全部允许（`allow_all`）。云元数据始终禁止。
- **附件与用量**：单件附件上限 30 MiB，浏览器会尝试压缩超过 4 MiB 的 JPEG/PNG。上下文默认按模型窗口的 70% 轮转，旧上限可在设置中一键恢复自动。后台每日额度、每次 Dreaming 预算、盯梢与推送默认额度提高到原来的 3 倍，保留已存自定义值。

### 跨设备与远程访问

- **本机免密与外网强鉴权**：默认监听 `0.0.0.0:8000`，首次启动自动在 `$AGENT_HOME/token` 生成 `0600` 权限的 32 字节强主令牌——本机回环浏览器直接免密打开，局域网与外部访问强制令牌鉴权。
- **扫码配对与 PWA**：前台终端启动自动打印一次性二维码，也可通过网页「设备与连接」或 `.venv/bin/python -m backend.ops.server_ctl pair` 生成二维码与 8 位一次性配对码，供移动端扫码接入并安装为桌面 PWA。
- **跨网协作**：搭配官方「远程连接（跨网访问）」插件（macOS / Linux）或配置 `NEKO_PUBLIC_URL` 的自有 HTTPS 反向代理，离开桌面后仍可在手机端阅读晨报、查看后台流水线进展并响应交互确认卡。

---

## 插件扩展

在「插件中心 → 插件市场」可浏览并一键安装 [官方插件仓库（Browallia/neko-plugins）](https://github.com/Browallia/neko-plugins) 中的扩展，也支持接入自定义索引。插件工具采用按需发现机制，不占用主会话首屏上下文，密钥按插件隔离存储；Python 进程内插件作为宿主可信代码运行，**请仅安装和启用可信插件**。

插件升级新增权限时会停用并展示 `permission_diff`，请核对指纹与新增权限后再启用。支持的插件可选用 `python_process`，通过沙箱进程与 JSON-RPC 隔离运行。

| 官方插件 | 能力概览 | 仓库 |
| --- | --- | --- |
| **自定义主题** | 无需后台代码的纯外观扩展，支持配色、质感预设与本地图片自定义 | [neko-plugin-custom-theme](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-custom-theme) |
| **苹果健康** | 同步 Apple Health 睡眠、心率与运动数据，生成健康早报与周趋势回顾 | [neko-plugin-apple-health](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-apple-health) |
| **远程连接（跨网访问）** | **高危**（仅支持 macOS / Linux）：通过 HTTPS 公开本机服务，公网访问需手动确认启动 | [neko-plugin-tunnel](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-tunnel) |
| **Bark 推送** | 将重要提醒、待办与任务完成通知推送至已配对的 iOS Bark 客户端 | [neko-plugin-bark](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-bark) |
| **研发项目与桌面伴侣** | 受信同源工作台（`trusted_esm`），可选宿主任务会话；桌面扩展与旧执行器默认关闭 | [neko-plugin-dev-projects](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-dev-projects) |
| **接入自定义 AI 模型** | 通过 `runtime_provider` 接入 OpenAI / Anthropic 兼容服务、本地模型网关或独立 Codex 配置 | [neko-plugin-custom-providers](https://github.com/Browallia/neko-plugins/tree/main/plugins/neko-plugin-custom-providers) |

插件开发接口与运行时模型接入规范见 [插件 SDK 文档](docs/plugin-sdk.md) 和 [运行时模型插件指南](docs/runtime-providers.md)。

---

## 快速开始

> **启动建议**：Linux/macOS 使用 **`./start.sh`**（源码）或 **`current/start.sh`**（Release），Windows 使用 **`.\start.ps1`** 或 **`.\current\start.ps1`**。
> 它会自动拉起受控运行器 `server_runner`，支持本机免密访问、手机扫码配对，并在符合条件的安装中支持网页发起更新。
> 请勿直接裸跑 `uvicorn backend.app:app`，否则将无法使用网页平滑更新与安全重启。

### Windows（PowerShell 5.1+、NTFS）

需要 Python **3.11+**（含 `venv` 和 `pip`）。先在 PowerShell 会话中启用 UTF-8：

```powershell
$env:PYTHONUTF8 = '1'
$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
```

**Release 安装（无需 Node.js）**：下载独立安装脚本，核对校验和后再运行。若未启用 Windows 长路径支持，请使用较短的安装目录。

```powershell
$base = 'https://github.com/Browallia/neko-agent/releases/latest/download'
Invoke-WebRequest -UseBasicParsing "$base/install.ps1" -OutFile install.ps1
Invoke-WebRequest -UseBasicParsing "$base/SHA256SUMS.txt" -OutFile SHA256SUMS.txt
$hash = (Get-FileHash .\install.ps1 -Algorithm SHA256).Hash
if ((Get-Content .\SHA256SUMS.txt) -notcontains "$hash  install.ps1") { throw '安装脚本校验失败' }
$root = Join-Path $env:LOCALAPPDATA 'neko-agent'
.\install.ps1 -InstallDir $root
if ($LASTEXITCODE) { throw '安装失败' }
$env:PERSONAL_AGENT_HOME = Join-Path $root 'data'
& "$root\current\start.ps1"
```

**源码启动**：另需 Git、Node.js 22.12+ 和 npm。在新会话中先按上文设置 UTF-8，再运行：

```powershell
git clone https://github.com/Browallia/neko-agent.git
Set-Location neko-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start.ps1
```

启动后访问 `http://127.0.0.1:8000`。Windows 可使用受工作区边界保护的文件工具，也可通过 `run_command` 运行原生 PowerShell。标准权限下需逐条确认命令。命令在工作区启动，使用独立的临时用户目录和 Windows 作业对象，但**没有文件系统沙箱**。详见[部署指南](docs/deployment-and-ops.md#原生-windows-执行边界)。

**升级**：重启策略允许时，受管理的 Windows Release 安装支持在网页中平滑更新与回滚。源码安装和未受管理的副本需手工升级。手工升级前，先停止 Neko 并备份数据目录。Release 安装在安装根目录执行 `.\current\scripts\install.ps1 -InstallDir .`；源码安装依次执行 `git pull --ff-only`、`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`、`npm --prefix frontend ci`、`npm --prefix frontend run build`。各步成功后，用原数据目录或原服务管理器重新启动。

Windows 安装脚本优先使用 `py -3`，跳过 Microsoft Store 占位程序，并在复用缓存环境前检查 Python 是否能正常启动。更换 Python 后，请重新运行安装脚本为新解释器准备环境。

Windows 资料目录须位于 NTFS 的可信父目录下。目录不存在时，Neko 会为当前运行账户创建私有目录。已有目录须由运行账户拥有，关闭从父目录继承，并授予该账户可由文件和子目录继承的完全控制权限；可同时允许 SYSTEM 与管理员访问。资料根目录、SQLite 文件或上传文件权限过宽时，Neko 会拒绝启动。请先停服再检查受影响文件，或用服务账户迁移至新的私有目录；不要盲目递归重置权限。

**可选的后台服务**：将 WinSW **3** 加入 `PATH`。在管理员 PowerShell 中显式指定拥有数据目录和 CLI 凭据的 Windows 账户，**不要使用 LocalSystem**。Release 安装先按上文设置 `$root`，再运行：

```powershell
& "$root\current\scripts\windows\install-service.ps1" -Manager winsw `
  -RepoRoot "$root\current" -AgentHome "$root\data" `
  -ServiceUser ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
  -OutputPath "$root\neko-agent.xml" -Apply
```

`-Apply` 通过 WinSW 交互提示输入密码并启动服务；不加该参数时仅生成带空密码占位符的 XML 预览。请勿提交密码。`Restart-Service neko-agent` 和 `Stop-Service neko-agent` 均通过鉴权控制通道平滑停服，由服务管理器接管下一实例。也可用 `-Manager startup-task -TaskXml` 预览开机任务，或用 `-Apply` 按提示注册。

并行部署多个 WinSW 或 NSSM 服务时，可为 `install-service.ps1` 指定 `-ServiceName`（默认 `neko-agent`，限 1–64 个英文字母、数字、`.`、`_` 或 `-`）。每个实例请使用独立端口、数据目录和配置文件。计划任务名称仍用 `-TaskName` 指定。

`-Manager nssm` 和 `scripts\install.ps1 -Service nssm` 仅预览命令。同样须用 `-ServiceUser` 指定非 SYSTEM 账户，将源码或安装目录的写权限限制为该账户和管理员，并在本机替换密码占位符。仅在成功设置 `ObjectName` 后启动服务。

### 方式 1：Release 一键安装（Linux / macOS，推荐，无需 Node.js）

需要 Python `3.11+`（含带 `pip` 的 `venv`，或已安装 `virtualenv`）、Bash 与 `curl`：

```bash
curl --fail --show-error --location -o install.sh \
  https://github.com/Browallia/neko-agent/releases/latest/download/install.sh
bash install.sh
```

默认安装至 `${XDG_DATA_HOME:-$HOME/.local/share}/neko-agent`（持久化数据存放在安装目录的 `data/`），按脚本末尾提示运行 `current/start.sh` 即可启动。常用参数：`--version <Release 标签>`、`--install-dir <目录>`、`--dry-run`、`--archive <Release 压缩包路径>`、`--service systemd|launchd|runit`。

### 方式 2：源码启动（Linux / macOS）

需要 Python `3.11+`、Node.js `22.12+`（含 `npm`，建议使用 LTS）与 Git：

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

启动后，本机浏览器访问 `http://127.0.0.1:8000` 即可免密进入；如需更换端口可使用 `PORT=8010 ./start.sh`，仅限本机访问可设置 `HOST=127.0.0.1`。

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

- **本机 CLI**：已登录 `codex` 或 `claude` CLI 时，Neko 启动时自动检测并加入模型选择器。
- **GitHub Copilot CLI**：安装 `@github/copilot`（或在 `[runtimes.copilot]` 中配置 `bin`）即可通过原生 ACP v1（`copilot --acp`）接入。Neko 使用独立的 `COPILOT_HOME`（默认 `$AGENT_HOME/native/copilot`，不导入本机 `~/.copilot` 凭据）；可在「模型与额度」中通过本机浏览器或设备码登录，无人值守服务可配置 `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`。详见 [运行时模型插件指南](docs/runtime-providers.md#native-github-copilot-cli-acp-v1)。
- **DeepSeek / OpenAI 兼容接口**：启动后在「模型与额度」中图形化验证并绑定密钥（保存于项目外的 `$AGENT_HOME/secrets.json`），或在 `.env` 中配置 `FAST_PROVIDER=deepseek` 与 `DEEPSEEK_API_KEY`。
- **本机 Ollama**：启动本地 Ollama 并配置 `OLLAMA_FAST_MODEL`；额外设置 `OLLAMA_EMBED_MODEL=bge-m3` 可开启本地语义检索。
- **更多模型**：可通过 OpenAI 兼容网关或基于 `runtime_provider` 机制的插件接入；官方「接入自定义 AI 模型」插件可配置兼容服务与自定义执行器。

<details>
<summary>可选：启用独立的 DeepSeek DSH 执行器</summary>

在目标机器安装支持的 Node.js（`^24.22.3` 或 `>=26.13.1`）与 `@deepseek-ai/dsh`（`npm i -g @deepseek-ai/dsh`），并确保 Linux 的 `bwrap` 用户命名空间或 macOS 的 Seatbelt 可用。DSH 复用已绑定的 DeepSeek API Key，使用独立的 `native/dsh-local` 数据目录。环境探测通过后才会出现在主会话与子任务模型选择器；后台执行使用 Headless，主会话按需启动 ACP。

</details>

### 远程与移动端访问

Neko 默认监听 `0.0.0.0:8000` 并自动生成主令牌（本机回环免密直开）。在局域网、VPN、自有 HTTPS 反代（`NEKO_PUBLIC_URL`）或隧道插件（macOS / Linux）环境下，可通过前台启动二维码、网页「设备与连接」或命令行 `.venv/bin/python -m backend.ops.server_ctl pair` 生成二维码与一次性配对码供移动端扫码访问，详细配置见 [部署与运维进阶指南](docs/deployment-and-ops.md)。

---

## 版本检查与更新

点击侧边栏底部版本号或进入「模型与额度 → 应用版本」，可检查新 Release、查看发布清单中的更新要点并打开完整发布说明。符合条件的安装支持从网页直接发起更新：更新器会校验发布信息、等待主会话与后台工作排空后平滑重启；排队期间可随时取消。

| 安装方式 | 更新机制 |
| --- | --- |
| Release（`current/start.sh`） | 更新器切换 Release 槽位，持久化数据留在槽位之外，支持回滚。 |
| Git 源码（`./start.sh`） | 跟踪上游且工作区干净时，可快进至目标 Release 标签。若源码已到目标提交而进程仍为旧版，可重新准备产物和依赖后原地切换（此时无旧源码可供自动回滚）。 |
| 托管服务与容器 | `systemd` 默认在网页仅允许检查，请在服务外部终端执行更新；容器镜像等外部管理的安装应通过原部署方式升级。 |
| Windows（`.\start.ps1` / `.\current\start.ps1`） | 受管理的 Release 版本槽支持更新与回滚，其他安装方式请手工升级（步骤见上方 Windows 说明）。 |

网页发起更新需从允许本机免密访问的回环地址直连，或使用主令牌；普通配对设备令牌无权操作。也可在当前安装目录执行 CLI 命令：

```bash
.venv/bin/python -m backend.ops.updater check
.venv/bin/python -m backend.ops.updater apply
.venv/bin/python -m backend.ops.updater status
.venv/bin/python -m backend.ops.updater rollback
```

托管服务、HTTPS 反代、安全重启、虚拟环境预检与数据恢复详见 [部署与运维进阶指南](docs/deployment-and-ops.md) 及 [更新与回滚限制](docs/deployment-and-ops.md#检查无感更新与回滚机制)。

---

## 配置与开发

### 核心环境变量（`.env`）

以下为常用配置项，全量运维参数与加载优先级见 [`.env.example`](.env.example) 与 [部署与运维进阶指南](docs/deployment-and-ops.md#环境变量与配置加载优先级)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址与端口；设为 `HOST=127.0.0.1` 仅限本机访问 |
| `AGENT_HOME` | `~/.myagent` | 数据目录（SQLite、Living Wiki、插件数据、技能与密钥；Release 安装默认为 `<安装目录>/data`） |
| `AGENT_TOKEN` | 自动生成 | 留空时首次启动自动生成主令牌（本机免密、外部鉴权）；显式设置后全来源强制鉴权 |
| `NEKO_LIGHT_CHAT` | `0` | 设为 `1` 使用日常问答轻量工具集；其余工具通过 `search_tools` 发现，不改变模型和推理强度。 |
| `NEKO_CONTEXT_ROTATE_MAX_TOKENS` | 未设置 | 默认按模型上下文窗口的 70% 轮转。设为正整数可覆盖已保存的 Token 上限；原生 CLI 压缩阈值的 90% 仍为上限。 |
| `NEKO_PUBLIC_URL` | 空 | 可选，自定义 HTTPS 反代基址（用于移动端扫码出码） |
| `FAST_PROVIDER` | `local` | 默认模型服务，可选 `deepseek` 或 `local` |
| `DEEPSEEK_API_KEY` | — | DeepSeek / OpenAI 兼容密钥（推荐在「模型与额度」中绑定） |
| `OLLAMA_URL` / `OLLAMA_EMBED_MODEL` | `http://127.0.0.1:11434` / 空 | 本机 Ollama 地址与可选本地向量模型（如 `bge-m3`） |
| `SUBTASK_CONCURRENCY` | `16` | 后台并发子任务上限（限制在 `1`–`16`） |

<details>
<summary><strong>仓库目录结构</strong></summary>

```text
.
├── start.sh                    # Linux/macOS 推荐启动入口（自动拉起 server_runner，按需构建前端）
├── start.ps1                   # Windows 启动入口（PowerShell 5.1+，拉起 server_runner）
├── requirements.txt            # Python 后端依赖
├── pyproject.toml              # 项目元数据、Ruff 与 Pytest 配置（Python 3.11+）
├── .env.example                # 环境变量配置模板
├── neko_plugin_sdk/            # 插件公共 SDK 入口
├── docs/                       # 运维部署、插件 SDK 与运行时模型插件文档
├── scripts/                    # Release 打包与安装脚本
├── backend/
│   ├── app.py                  # FastAPI 应用入口、鉴权与路由装配
│   ├── api/                    # 主会话、消息、审批、插件、技能、待办与话题接口
│   ├── core/                   # 配置、SQLite 存储、检索与事件分发
│   ├── agent/                  # 主会话、工具调用与上下文管理
│   ├── runtime/                # 多模型接入、后台子任务编排、联网搜索与用量查询
│   ├── knowledge/              # 实时归类、Living Wiki、Git 快照、Dreaming 与简报
│   ├── ops/                    # 受控运行器、安全重启、更新器与主题补聚合命令
│   ├── plugins/                # 插件宿主、权限与指纹校验、主题引擎与隔离密钥
│   └── safety/                 # 操作风险分级、审批与敏感信息处理
├── frontend/
│   ├── src/                    # Web 前端源码（React 19 / TypeScript / Vite）
│   └── test/                   # 前端单元与 Playwright 浏览器测试
├── tests/                      # 后端自动化测试套件
└── assets/screenshots/         # README 展示截图
```

</details>

### 开发与测试

> 提交 Pull Request 前，请先阅读 **[开发与贡献规范](CONTRIBUTING.zh-CN.md)**（[English](CONTRIBUTING.md)），并对照自审清单完成一次自我评审。

```bash
# 安装代码检查与测试依赖
.venv/bin/python -m pip install ruff pytest

# 后端静态检查与单元测试
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails
.venv/bin/python -m pytest -q

# 前端类型检查、构建与单元测试
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)

# 浏览器测试（首次执行需安装浏览器及系统依赖）
(cd frontend && npx playwright install chromium webkit && npm run test:browser)
```

`test:browser` 会自动构建前端，并使用仓库 `.venv/bin/python` 启动隔离的本机后端验证主题图片上传等浏览器流程。请先安装后端依赖，也可用 `NEKO_TEST_PYTHON` 指定已安装依赖的 Python；仅验证上传流程可运行 `npm run test:theme-uploads`。

---

## 文档、生态与贡献

- **部署与运维**：[部署与运维进阶指南](docs/deployment-and-ops.md)（健康探针、`systemd`/`launchd`/`runit` 托管、更新回滚排障与维护者 [版本发布流程](docs/deployment-and-ops.md#版本发布流程维护者)）
- **插件生态与开发**：[官方插件仓库（Browallia/neko-plugins）](https://github.com/Browallia/neko-plugins)（MIT 协议）、[插件 SDK 文档](docs/plugin-sdk.md)、[运行时模型插件指南](docs/runtime-providers.md)
- **参与贡献**：欢迎提交 Issue 或发起 Pull Request。提交 PR 前请先阅读 **[开发与贡献规范](CONTRIBUTING.zh-CN.md)**（[English](CONTRIBUTING.md)），并对照 [PR 自审模板](.github/PULL_REQUEST_TEMPLATE.md) 完成一次自我评审（确保后端 `ruff check` / `pytest` 与前端 `tsc` / `npm run build` / `npm test` 全部通过，且不引入真实密钥与本机绝对路径）。
- **开源协议**：本项目基于 [Apache-2.0](LICENSE) 协议开源。
