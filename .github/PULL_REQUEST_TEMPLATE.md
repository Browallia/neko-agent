## Summary / 改动说明

- **What changed / 改动内容**:
- **Why / 背景与动机**:
- **Removed or simplified code / 顺手清理或简化的内容**: (if applicable / 如有)
- **New core mechanisms / 是否新增底层事件、协议、表或全局阈值**: None / 无 *(If adding an SSE/domain event, permission mode, IPC protocol, background loop, SQLite table, or global threshold, explain why existing mechanisms cannot be reused, how old paths are retired, and the retention/compatibility plan. / 若新增底层事件、权限模式、跨进程协议、后台定时循环、SQLite 表或全局阈值，请说明无法复用既有机制的原因、旧路径清理方式及数据留存与兼容方案。)*
- **Related issue / 关联 Issue**: (optional / 可选)

## Verification / 本地验证结果

<!-- Paste the exact commands run and their results / 粘贴实际执行的验证命令与结果 -->

- [ ] `.venv/bin/ruff check backend neko_plugin_sdk tests scripts` —
- [ ] `.venv/bin/python -m scripts.check_guardrails` —
- [ ] `.venv/bin/python -m pytest -q` (and targeted tests / 及定向测试) —
- [ ] `(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)` —
- [ ] `(cd frontend && npm run test:browser)` & UI screenshots attached if applicable (Desktop + 390px mobile, light & dark) / 如涉及 UI 改动已运行浏览器测试并附桌面端与 390px 移动端（浅/深色）截图

## Self-Review Checklist / 提 PR 前自查清单

> Before submitting, review your diff against [`CONTRIBUTING.md`](../CONTRIBUTING.md) / [`CONTRIBUTING.zh-CN.md`](../CONTRIBUTING.zh-CN.md) and [`AGENTS.md`](../AGENTS.md).
> 提交 PR 前，请先对照开发指南逐项核对自己的 diff。

- [ ] **Scope & UI clarity / 产品边界与界面克制**: No hardcoded plugin IDs, tool names, plugin-specific events, or heavy domain workflows in core; no internal diagnostics, DB checks, or storage audits on daily user views (briefing/chat); the same item is not repeated across overlapping UI blocks. / 未在主仓写死插件依赖或引入特定领域的重型编排；未把内部诊断、数据库检查或存储审计放进晨报与聊天气泡；同一信息未在多区块重复展示。
- [ ] **Simplicity & new core mechanisms / 精简代码与谨慎新增底层机制**: Superseded policies/thresholds/flags removed in the same PR; shared limits and permission scopes remain unified; no unnecessary new SSE/domain events, permission prefixes, IPC protocols, background loops, SQLite tables, or global thresholds (all three requirements met if added). / 被替代的旧策略、阈值与开关已同步删除；共享常量与权限模型保持统一；未随意新增底层事件、权限模式、跨进程协议、后台循环、SQLite 表或全局阈值（确需新增已满足三项前置说明）。
- [ ] **Storage & data safety / 存储控制与数据安全**: Any new SQLite table, large column, or Git mirror write defines retention limits and safe cleanup; no disk + BLOB dual storage; no destructive `DROP TABLE`; SQL migrations are idempotent; frontend safely ignores unknown or retired historical section kinds. / 新增表、大字段或 Git 写入已设计保留期与安全清理；无附件磁盘与 BLOB 双存；无破坏性 `DROP TABLE`；SQL 迁移幂等；前端遇到未知或已下线的历史区块类型能安全忽略。
- [ ] **Large core files / 超大核心文件拆分**: No new subsystems or large blocks added to `main.tsx`, `subtasks.py`, `dreaming.py`, or `storage.py`; touched files were split incrementally along clear responsibility boundaries. / 未继续向 `main.tsx`、`subtasks.py`、`dreaming.py`、`storage.py` 堆积大段新逻辑，改动到时已按职责边界渐进拆分。
- [ ] **Main session isolation / 主会话隔离**: Main chat stays lightweight; independent plugin sessions neither occupy nor evict `main_slot` slots and are never marked `main_session=True`. / 主聊保持轻量；插件独立会话不占用也不驱逐 `main_slot` 槽位，不标记为 `main_session=True`。
- [ ] **External event isolation / 外部事件隔离**: Untrusted events use host-controlled structured triage and allowlisted execution, never direct routing to runtimes with file writes, local shell, unrestricted MCP or native tools, or `danger-full-access`. Sandbox, approval and auth fail closed; redact outputs before metering or truncating. / 不可信外部事件经宿主受控分诊与白名单执行，不直接进入可写文件、使用本地 Shell、调用不受限 MCP 或原生工具、或以 `danger-full-access` 运行的执行器。沙箱、审批与鉴权默认拒绝；输出先脱敏再计量或截断。
- [ ] **Versioning, i18n, UI & public repo standards / 版本、多语言、UI 与公开仓库规范**: `VERSION` bumped in lockstep on incompatible changes; backend and SQL do not match localized text literals; `zh`/`en` i18n keys synced; primary UI uses clear, everyday language; no local absolute paths, private proxies, private model names, or real secrets; developed in an isolated branch/worktree and all local checks pass. / 不兼容变更已同步递增 `VERSION`；后端与 SQL 未匹配界面文案；`zh`/`en` 词典同步更新；主界面文案清晰易懂；无本机绝对路径、内网代理、私有模型名或真实密钥；在独立分支/worktree 开发且本地验证全部通过。
