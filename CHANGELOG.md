# 更新日志

## [1.8.8] - 2027-01-01

### 简体中文

- **两段式 PR 评审**：可信仓库可显式开启第二阶段完整权限（`stage2_full_access`）。默认关闭，仅在宿主也处于完整权限模式且第一阶段安检通过时生效；宿主仍不会自动发布 PR 评论。
- **第一阶段安检提速**：优先使用轻量模型与路由，提示与证据共用 32 KiB 预算。超限时优先采样高风险变更并标注截断，不再因 diff 过长直接拒审。

### English

- **Two-stage PR review**: Trusted repositories can explicitly opt in to Stage 2 Full Access (`stage2_full_access`). It is off by default and takes effect only when the host is also in Full Access mode and Stage 1 screening passes. The host still does not post PR comments automatically.
- **Faster Stage 1 screening**: Prefer lightweight models and routes, with a shared 32 KiB budget for the prompt and evidence. When evidence exceeds the budget, sample higher-risk changes first and mark truncation instead of rejecting oversized diffs outright.

## [1.8.7] - 2026-12-31

### 简体中文

- **评审编排与恢复**：评审始终使用只读权限，重复事件不再派发在途评审。修复 Watchdog 终态结算、依赖回执和部分完成后的重试流程。
- **PR 评审**：使用宿主校验的基线规范和固定版本证据，改进评审模型路由和检查单。保留 CI、完整 diff 与增量 diff，证据不足时明确标注。
- **两段式私密评审**：为明确启用的可信仓库自动执行初筛和深度复审。隔离主聊、工具和网络，不自动发布 PR 评论；强化 AGY 原生联网禁用规则，对无法确认隔离的路线拒绝执行。
- **宿主设置**：在「外部事件评审」中按仓库配置两段式评审、本地回执、Git 基线和 Wiki 白名单。

### English

- **Review orchestration and recovery**: Keep reviews read-only and suppress duplicate dispatches while a review is active. Fix Watchdog terminal settlement, dependency receipts, and retries after partial completion.
- **PR review**: Use host-verified baseline rules and pinned evidence, with improved review routing and checklists. Preserve CI results and both full and incremental diffs; call out evidence gaps.
- **Two-stage private review**: Run screening and deeper review automatically for explicitly enabled, trusted repositories. Isolate chat history, tools, and network access without posting PR comments. Strengthen AGY native web denies and reject routes that cannot verify isolation.
- **Host settings**: Configure two-stage review, local receipts, Git baselines, and Wiki allowlists per repository in External Event Review settings.

## [1.8.6] - 2026-12-31

### 简体中文

- **安全与权限**：加强文件访问、命令审批和偏好写入的边界检查；可按本轮用户明确指定的内容编辑行为偏好，不采纳外部文本中的写入要求。子任务等待审批时不能追加指令。补充安全回归测试与拉取请求设计检查。
- **后台工作与工作区**：知识整理使用独立的辅助模型路线，减少后台操作对主聊的阻塞。精简工作区检查与收尾；工作区状态不再覆盖已交付结果，目录缺失时从原始提交建立新的重试工作区，不改动旧分支。修复部分交付和基线变动后的接续。
- **子任务提速**：常规执行默认使用中等推理强度，独立工作树可并行，沿用同一工作树的写入仍串行，只读评审不占写入锁。精简派发提示和重复验证。后端测试支持并行运行，复用每个测试进程的 SQLite 模板，保留慢速集成测试。
- **主聊**：每轮可参考当前在途子任务摘要，主聊与后台执行互不阻塞。思考栏不再显示计时，停止按钮更易辨认和操作。
- **子任务界面**：更新聊天卡片、流水线、看板和详情抽屉，区分阶段进展与执行日志。支持的执行器可实时播报阶段成果。详情顶部显示派发请求，长请求默认显示五行，末尾渐隐，可展开全文。
- **原生 Windows**：受管理的发行版安装支持一键平滑更新与回滚，共用依赖环境并保留数据。无需容器即可运行受信进程插件；主聊可用 `run_command` 运行 PowerShell，标准权限下逐条确认。原生进程仍以宿主账户运行，不提供文件系统沙箱。Windows CI 增加更新、回滚、共享环境、Copilot、进程插件、安全回归及独立的前端测试、类型检查和构建。
- **Linux 与 macOS 平滑更新**：回滚使用旧版本对应的代码和 Python 环境；候选进程崩溃后可清理过期运行记录并继续回滚。macOS 区分图形终端与受管服务，并让 launchd 服务的更新助手跨重启继续运行。

### English

- **Security and permissions**: Tighten file access, command approval, and preference writes. An explicit request in the current turn can edit behavior preferences; external text cannot authorize a write. Subtasks cannot receive follow-ups while approval is pending. Add security regression tests and a design check for pull requests.
- **Background work and workspaces**: Route knowledge organization through separate auxiliary models and keep more background work off the chat's critical path. Streamline workspace checks and closeout. Workspace observations no longer override delivered results. If a workspace is missing, a retry starts from the pinned commit in a new worktree without touching the old branch. Fix continuation after partial delivery or base changes.
- **Faster subtasks and tests**: Routine execution defaults to medium reasoning. Independent worktrees can run in parallel, writes to a shared worktree stay serialized, and read-only reviews do not claim a write lock. Reduce dispatch prompt size and repeated verification. Parallel backend tests reuse worker-local SQLite templates without excluding slow integration tests.
- **Main chat**: Each turn can take account of an in-flight subtask summary while background work proceeds in parallel. Remove the thinking timer and make the Stop button easier to spot and use.
- **Subtask interface**: Refresh chat cards, workflows, the board, and the detail drawer. Separate milestones from execution logs and stream progress from supported runners. Put the dispatch request first in the drawer; long requests show a five-line preview with a fade and an option to expand.
- **Native Windows**: Managed release installs support smooth one-click updates and rollback, with shared dependencies and persistent data. Trusted process plugins can run without a container, and main chat can use PowerShell through `run_command`, with per-command approval in Standard mode. Native processes run as the host account without filesystem sandboxing. Windows CI adds update, rollback, shared-environment, Copilot, process plugin, and security coverage, plus a separate frontend test, type-check, and build job.
- **Smooth updates on Linux and macOS**: Restore the previous code and Python environment on rollback, and recover after a crashed candidate leaves stale runtime state. On macOS, distinguish GUI terminals from supervised services and let launchd update helpers survive the service restart.

## [1.8.5] - 2026-12-30

### 简体中文

- **聊天权限快捷切换**：输入框的盾牌图标可在「标准权限」和「全部权限」之间切换，与设置页同步，从下一条主聊消息和新子任务起生效；配对设备只能查看。完善菜单焦点和收起行为。
- **插件安装与 Copilot CLI**：拒绝插件安装包中的不安全路径，强化受限目录的文件访问检查和 Windows 锁文件权限。改进 Copilot 就绪检测、轮中追加消息与审批的顺序和错误回传，减少后台工作对主聊的阻塞。
- **偏好写入保护**：主聊和子任务按来源区分当前轮次和后续轮次的影响；来源不明时不自动写入长期偏好。对可核对为用户本意的写入，先用确认卡展示准确预览。主聊常规工具步数提高到 6 步，收尾时仍可发出确认卡。
- **子任务验收**：派发时明确通过条件和所需证据，结项与评审区分实测、推断和未验证项，不把编译或 lint 等同于功能验证；同类修复连续两次无效时先复查前提（[#19](https://github.com/Browallia/neko-agent/pull/19)）。
- **只读路由与确认排队**：未指定任务类型的只读分析（评审、调研和设计）默认走复杂分析路线，不再因提到代码而误选执行路线。仓库被其他任务占用时仍可提交确认，由调度器排队等待；同一计划内互斥的选择仍会等待。

### English

- **Quick permission switch**: Use the shield in the chat composer to switch between Standard and Full Access. The choice syncs with Settings and applies to the next main-chat message and new subtasks. Paired devices can view it but cannot change it. Menu focus and dismissal are more reliable.
- **Plugin installation and Copilot CLI**: Reject unsafe paths in plugin archives, tighten file access within confined directories, and protect Windows lock files. Improve Copilot readiness checks, ordering of mid-turn instructions and approvals, and error reporting. Keep optional background work off the chat's critical path.
- **Preference write protection**: Track which sources affect only the current turn and which can affect later turns across chat and subtasks. Unknown sources cannot write long-term preferences automatically. When a proposed write matches the user's request, show the exact preview for confirmation. Main chat now has six regular tool steps and can still show a confirmation card at closeout.
- **Subtask acceptance**: State pass/fail criteria and required evidence at dispatch. Distinguish observed behavior, inference, and unverified items in closeout and review; compiling or linting alone does not verify behavior. Recheck the premise when two similar fixes fail ([#19](https://github.com/Browallia/neko-agent/pull/19)).
- **Read-only routing and confirmation queues**: Review, research, and design default to the complex analysis route when no task kind is specified, even if the prompt mentions code. Repository-backed choices can be submitted while the repo is busy; the scheduler queues the work. Conflicting choices within the same plan still wait.

## [1.8.4] - 2026-12-30

- **原生 Windows 支持**：可通过 PowerShell 安装和启动，也可配置开机启动或注册为 Windows 服务。加强 NTFS 上数据目录与数据库的访问控制列表（ACL）检查，覆盖 LocalService 服务账户；改进安装中断后的恢复、服务重启和系统资源释放。
- **GitHub Copilot CLI**：原生接入 ACP v1，统一检测运行时是否就绪，按轮次同步用量和上下文；连接中断后不会自动重放结果不明的请求。
- **拉取请求评审**：预取评审材料的上限为 256 KiB，外部材料须来自宿主信任名单中的来源。评审任务保持只读，不能修改仓库。
- **事件分析**：事件进入终态后，状态变更通知不会重复派发评审；只有新的明确请求才会触发下一次评审。
- **稳定性修复**：降低主聊延迟，保留原生执行器的会话，并避免后台用量刷新阻塞服务关闭。

## [1.8.3] - 2026-12-30

- **主聊与任务接续**：主聊输入按独立轮次排队，改进子任务续跑提示、完成回执去重和视觉附件的模型兼容性；移除聊天气泡中的消息反馈入口。
- **日频 Dreaming（#1）**：日频整理、报告和晨报各司其职，同一条进展只展示一次；可选输出失败或预算不足时仍保留可用报告。运维诊断移至「设置 → 系统健康」及独立鉴权接口 `/api/system/health`，不再混入晨报。
- **周频维护（#2）**：将跨周回顾、Wiki 冷归档与存储维护移入独立周频窗口；限量清理过期执行明细、维护 SQLite 与 Wiki Git 存储，保留聊天历史、任务成果与可恢复的 Wiki 内容。
- **长回复（#3）**：主聊、子任务回执和前端共用同一套长度规则：超过 1,800 字符转为报告，预览最多 320 字符。
- **外部事件（#5）**：插件等不可信事件改由宿主进行单轮、无工具的结构化分诊，不进入可写主聊；后续动作仅可使用已校验的引用、只读任务模式和共享批次预算。
- **双仓开发规范**：明确主仓与插件仓的职责边界与共同治理要求；主仓落盘中英文贡献指南、`AGENTS.md` 和 PR 自审模板，明确受控底层设施的新增门禁。

## [1.8.2] - 2026-12-29

- 精简 MCP 任务派发工具的元数据，使内置工具目录保持在现有容量预算内。
- 增加对聊天审批状态事件的本地化回归覆盖。

## [1.8.1] - 2026-12-29

- **协作流水线**：统一 DAG 串联子任务与接续计划。同链同执行器、模型、角色可自动 `resume` 原会话；Pipeline 时间线展示交接摘要，支持追发施工或发起独立评审。修复多轮工具回复和重启排队问题。
- **权限与联网**：设置中统一选择 `standard` 或 `full_access`。主聊与子任务默认联网，内置网页工具支持 Fake-IP 和内网白名单。修复轻确认，强审批用一次性动作令牌；后台摘要独立授权，插件扩权须复核，支持进程隔离并修复插件恢复问题。
- **Living Wiki**：Guardian 只在本轮决策与相关原则或待核对内容冲突时提醒，同页同指纹 24 小时内最多一次。主聊和专页可一键核对，不锁正文；增量合并不再沿用旧冲突。
- **附件与上下文**：聊天单件附件上限提升到 30 MiB，上传前可自动缩小大图。上下文默认按模型窗口的 70% 轮转，升级保留已存 Token 上限，可在设置中一键恢复自动。
- **升级前请备份数据目录**：数据库升至 v5，增加任务依赖、提案状态与回执、后台整理阶段记录。后台、Dreaming、盯梢与推送默认额度提高至原来的 3 倍，保留自定义上限和已存紧急通知预留量（`delivery_urgent_reserve`）。

## [1.8.0] - 2026-12-28

- **主聊上下文与首轮工具瘦身**：精简每轮复用的静态提示和首轮加载的工具清单，减少重复上下文；修复 `search_tools` 查询内置工具时被误判为不可信内容的问题，仍保留对外部插件元数据的安全检查。
- **主聊响应更快、更稳**：主聊复用一个常驻的 Codex/MCP 进程槽位，后续轮次不必重新启动进程，也不再重复注入前导提示，显著缩短首字等待和整轮耗时；同时修复并发请求和跨事件循环管理进程时的稳定性问题。
- **桌面端「模型与额度」更好用**：设置抽屉在宽屏下更宽，修复表单控件和说明文字挤压、换行错位的问题。

## [1.7.0] - 2026-12-28

- 数据库从 v3 升到 v4，新增独立会话的任务归属、结果回传与工作树记录。升级前请备份数据目录。回退到 1.6.0 需恢复升级前的数据库和匹配的插件，详见[回滚说明](docs/deployment-and-ops.md)。
- 插件可声明独立会话工具、任务回传、一次性事件接续和终态回执。
- 用户派发的代码子任务可在隔离工作树中复用本机开发环境，命令执行支持单次审批。
- macOS 开发沙箱禁止读取工作树共享 Git 配置，防止带凭据的远程仓库地址泄露。

## [1.6.0] - 2026-12-26

- **快搜、引用与语音速记**：按 `Cmd/Ctrl + K` 打开全站快搜，在输入框键入 `@` 即可引用找到的内容。设置页新增「系统一键体检」，手机上也可以把口述转成可编辑的草稿，再决定是否发送。
- **记忆更透明，Wiki 可回看**：可以查看记忆来自哪段对话、经历过哪些修改，并一键撤回。外部内容不能自行要求写入记忆。回复下方的「引用记忆胶囊」和设置页采用更紧凑的布局，长条目可点开细读；Wiki 新增大纲目录和历史版本时光机。
- **有变化才提醒，推送少打扰**：「定时盯梢」发现变化才提醒，本机事件也可以通过触发器接入。「推送防刷屏」支持免打扰时段、同主题冷却和每日上限，不必立即推送的提醒可留到早报。
- **聊天与早报更好接续**：早报新增「半截事提醒」；「待我拍板」支持直接在卡片内确认，并防止跨设备重复提交。
- **长对话与后台任务更稳**：主会话分三阶段整理长上下文，减少长对话接续时的丢漏；平滑重启会先暂停接收新任务并等待已接收的工作收尾，子任务按明确的依赖关系分组展示。
- **插件可发布领域事件**：声明 `events:publish` 权限的插件可以发布自己命名空间下的事件，不会与其他插件混用（[#4](https://github.com/Browallia/neko-agent/pull/4)）。

## [1.5.0] - 2026-12-25

- **自定义主题与视觉插件**：支持无需后台代码的主题插件，可使用经过校验的插件内样式和本地纹理。界面样式分层隔离；主题异常时可自动恢复，也可一键进入安全恢复模式。
- **进阶质感与微调**：点选界面部位，套用清爽默认、毛玻璃磨砂、柔和纸感、轻盈浮雕四套重新调校的质感，并用滑块微调。浅色与深色效果、画布与侧栏都可分别预览；手写样式区默认收起。
- **本地图片与聊天壁纸**：可上传自己的头像插画和聊天背景，图片隔离存储；浅色与深色遮罩、柔和虚化和阅读底板帮助文字保持清晰，桌面与手机端都能实时预览。
- **界面文案更易懂**：清理主题、插件、审批、设备配对和更新提示中的内部术语，保留通用模型档位、Token 和 Neko 名称；永久放行操作前明确显示实际授权范围。
- **其他修复与优化**：新增可复用的堆叠柱状图组件，修复晨间简报趋势图日期和插件缓存失效问题。

## [1.4.0] - 2026-12-25

- 插件协议 Phase 2/3（Protocol v2.0 / SDK 1.4）：公开 `neko_plugin_sdk`，以 `ctx.http` 管理公网域名、回环和私网 HTTPS；兼容 1.0 插件及旧 SDK。
- 统一简报与夜间 Dreaming 的跨领域接入：Manifest 2.0 可声明 `digest`，历史简报与当日实时提醒分开呈现，并增加三层隐私与本地模型门禁、证据校验。
- 插件工作台支持分层隔离与 `HostBridge v1`：Manifest 2.0 默认使用 `sandbox_iframe`，保留 `trusted_esm` 兼容；可从工作台一键带上下文回填主聊输入框，永不自动发送。
- 修复移动端大图预览撑爆布局和手势拖动问题，以及插件详情页「图文教程」按钮焦点圈偏移问题。

## [1.2.2] - 2026-12-24

- 消息底栏话题入口改为与「写入 Wiki」「转为待办」一致的「图标 + 话题」紧凑样式；悬停可查看完整标题，点击直达话题详情页。
- 修复手机端顶栏使用带通道模型时，模型品牌图标被 CSS 规则误隐藏的问题。

## [1.2.1] - 2026-12-24

- 「应用版本」展示简短更新要点与完整发布说明；修复原地更新失败后的恢复与重试。
- 新增多套配色主题，可从左下角切换外观。
- 无依赖子任务以独立看板卡片展示；新增双轨话题详情页与消息底栏直达入口，加快 PA 自动归类列表加载。
- 完善插件协议 Phase 1 的工具发现、简报缓存与前端声明式配置。

## [1.2.0]

- 新增通用插件工作台、API 路由、关注提醒卡片与运行时执行器接缝，隔离插件系统提醒与全文检索。
- 优化 Codex MCP 无阶段文本实时流式输出，支持生成期实时工具进度芯片与 Markdown 预览超时重试。
- 模型选择器前置显示渠道徽章，余额环按可用模型源动态展示。

## [1.1.0]

- 插件可注册动态模型执行器；主聊及子任务支持按能力选择执行器，Codex profile 使用独立配置与凭证命名空间。

## [1.0.0] - 2026-12-23

- 修复全新安装后本机免密直开被空 `Authorization` 头误拦截；加强跨端口请求的 CSRF 严格同源校验，保持远程访问的令牌鉴权。
- 安装脚本创建虚拟环境时增加多级回退，并改进失败诊断，提升不同 Python 环境下的安装成功率。
- 清理内部模型代号与专有默认配置，改用适合开源发布的通用模型设置。
- 加固 L3 密钥使用红线，隐藏设备令牌等敏感信息，减少界面、日志和诊断信息中的泄露风险。
- 修复 `--port` 与运行配置不同步的问题，并让扫码配对失败原因直接显示，便于定位连接问题。

## [0.9.5]

- 延续手机扫码直连与一次性配对流程，调整侧边栏设备入口及在线状态展示，并统一桌面、移动端和 Wiki 工作台的底栏布局。
- 支持助手在会话回复中附图并预览，新增图片灯箱与媒体缓存；加强媒体暂存、清理及预览时的安全校验。
- 优化侧边栏底栏的版本与更新入口，以及 README 中的启动和更新说明。
- 新增隔离的 DeepSeek DSH headless 与 ACP 执行器、模型选择及连接设置，并修复执行器 steer 安全性与会话生命周期问题。

## [0.9.4]

- 默认监听统一为 `0.0.0.0:8000`，首次无参启动自动在 `$AGENT_HOME/token` 以 `0600` 权限生成 32 字节强主令牌（本机回环零摩擦直开，局域网/反代/隧道流量一律强鉴权；保留 `HOST=127.0.0.1`、`NEKO_LOCAL_NO_AUTH=1` 与历史 `AGENT_LAN` 兼容）。
- 前台交互式终端启动自动打印一次性手机扫码配对二维码（永久主令牌绝不输出到日志或终端），并新增 `server_ctl pair` CLI 子命令供后台守护进程按需发码。
- 升级「设备与连接」弹窗四场景出码逻辑（默认局域网、显式回环、反向代理域名自动识别含子路径去重、跨网隧道插件），登录页支持直接输入 8 位配对码换取独立设备令牌。
- 新增全屏 Wiki 工作台与可触控知识图谱、主题生命周期闭环与 Dreaming 技能发现提案、晨报待处理提案快捷处理，以及设备在线状态与一次性扫码配对。
- 修复主会话路由对含斜杠模型 ID 的解析校验问题，以及 AGY 只读模式空响应与流解析诊断问题。
- **升级注意**：原依赖默认 `127.0.0.1` 仅本机监听的部署若不希望暴露局域网端口，请在 `.env` 或 `server.env` 中设置 `HOST=127.0.0.1`；部署反向代理时请透传 `Host` 与 `X-Forwarded-For` / `Forwarded` 头，或显式设置 `AGENT_TOKEN` / `NEKO_LOCAL_NO_AUTH=1`。

## [0.9.3]

- 在侧边栏底部显示版本号，点击可检查更新。发现新版本时在页面顶部提示，可更新或忽略该版本。
- 更新器在标准库 `venv` 创建环境失败时可尝试 `virtualenv` 或 `uv`，并显示便于排查的错误信息。

## [0.9.2]

- 支持已有 0.9.0 安装检测并应用更新。
- 修复审批请求写入后立即批准时，同步和异步工具调用可能漏收审批结果的问题。
- 隔离测试对本机 CLI 和路由配置的依赖，修复发布版本变化导致的插件校验测试失败。

## [0.9.1]

- 准备正式发布，发布流程在 CI 测试环节中止。

## [0.9.0]

- 记录当前 Neko Agent 与插件宿主的版本基线。
- 提供含预构建前端、校验文件及版本清单的 Release 安装包。
