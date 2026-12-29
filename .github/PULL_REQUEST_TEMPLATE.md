## Summary / 改动说明

- **What changed / 改动内容**:
- **Why / 背景与动机**:
- **What was simplified or removed / 顺手删减或收口内容**: (if applicable / 如有)
- **New controlled primitives / 是否新增受控底层设施**: None / 无 *(If adding any SSE/domain event, permission mode, IPC protocol, background scheduler loop, SQLite table, or global threshold, explain why existing primitives cannot be reused, how old paths retire, and its retention/compatibility plan. / 若新增底层事件、权限模式、跨进程协议、后台调度循环、SQLite 表或全局阈值，请说明无法复用既有设施的理由、旧路径退场与生命周期/兼容方案。)*
- **Related issue / 关联 Issue**: (optional / 可选)

## Verification / 验证命令与结果

<!-- Paste the exact commands run and their results / 粘贴实际执行的验证命令与结果 -->

- [ ] `.venv/bin/ruff check backend neko_plugin_sdk tests scripts` —
- [ ] `.venv/bin/python -m scripts.check_guardrails` —
- [ ] `.venv/bin/python -m pytest -q` (and targeted tests / 及定向测试) —
- [ ] `(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)` —
- [ ] `(cd frontend && npm run test:browser)` & UI screenshots attached if applicable (Desktop + 390px mobile, light & dark) / 如涉及 UI 改动已跑浏览器测试并附桌面端与 390px 移动端（浅/深色）截图

## Self-Review Checklist / 提 PR 前自我评审清单

> Before submitting, review your diff against [`CONTRIBUTING.md`](../CONTRIBUTING.md) / [`CONTRIBUTING.zh-CN.md`](../CONTRIBUTING.zh-CN.md) and [`AGENTS.md`](../AGENTS.md).
> 提交 PR 前，请先对照开发规范逐条完成自我评审。

- [ ] **Core boundaries & product restraint / 核心边界与产品克制**: No hardcoded plugin IDs, tool names, plugin-specific events, or heavy vertical orchestration in core; no internal ops health, DB probes, or volume audits on daily user surfaces (briefing/chat); same fact is not duplicated across overlapping UI blocks. / 未在主仓硬编码插件耦合或重型编排；未把内部运维状态、DB 体检或体积审计塞进晨报与聊天气泡；同一事实未在多区块重复换皮展示。
- [ ] **Subtraction & controlled primitives / 减法优先与底层设施门禁**: Superseded policies/thresholds/flags removed in the same PR; shared limits and permission scopes stay single-source; no unnecessary new SSE/domain events, permission prefixes, IPC protocols, resident loops, SQLite tables, or global thresholds (three-step necessity gate met if added). / 旧策略/阈值/开关已同步删除；共享红线与权限保持单一事实来源；未随意新增底层事件、权限模式、跨进程协议、后台循环、SQLite 表或全局阈值（确需新增已通过三步门禁）。
- [ ] **Storage & zero data loss / 存储防膨胀与数据零丢失**: Any new SQLite table, large column, or Git mirror write defines bounded retention and lossless cleanup; no disk+BLOB dual storage; no destructive `DROP TABLE`; SQL migrations are idempotent; frontend safely ignores unknown/retired historical section kinds. / 新增表/大字段/Git 写入已设计留存周期与无损清理；无附件磁盘+BLOB 双写；无破坏性 `DROP TABLE`；SQL 迁移幂等；前端对未知或退役历史区块类型安全忽略。
- [ ] **God File discipline / God File 防护**: No new subsystems or large blocks piled onto `main.tsx`, `subtasks.py`, `dreaming.py`, or `storage.py`; touched monoliths were split incrementally along clear responsibility boundaries. / 未向 `main.tsx`、`subtasks.py`、`dreaming.py`、`storage.py` 继续做加法，触碰时已按职责边界渐进拆分。
- [ ] **Main session & external event security / 主会话与外部事件安全**: Main session initial prompt/tools remain lean; untrusted external events use host-controlled structured triage and allowlisted execution (never routed directly into write/code-edit chat runtimes); sandbox/approval/auth fail closed; outputs are redacted before metering/truncation. / 主会话保持轻量；外部不可信事件走宿主结构化分诊与白名单代执行，严禁直通写/改代码主聊运行时；沙箱/审批/鉴权 fail-closed；输出先脱敏再计量/截断。
- [ ] **Version, i18n, UI & open-source hygiene / 版本、国际化、文案与开源卫生**: `VERSION` bumped in lockstep on incompatible schema/SDK changes; backend & SQL do not match localized text literals; `zh`/`en` i18n keys synced; primary UI speaks plain human language; zero local absolute paths, private proxies, internal model names, or real secrets; isolated branch/worktree and all local gates pass. / 不兼容变更已同步递增 `VERSION`；后端与 SQL 未匹配文案字面量；`zh`/`en` 键同步补齐；主界面说人话；零本机路径、内网代理、内部模型名或密钥；独立分支/worktree 开发且全量本地验证通过。
