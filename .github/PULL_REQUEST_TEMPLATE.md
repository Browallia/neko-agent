## Summary / 改动说明

- **What changed / 改动内容**:
- **Why / 背景与动机**:
- **Related issue / 关联 Issue**: (optional / 可选)

## Verification / 验证命令与结果

<!-- Paste the exact commands run and their results / 粘贴实际执行的验证命令与结果 -->

- [ ] `.venv/bin/ruff check backend neko_plugin_sdk tests scripts` —
- [ ] `.venv/bin/python -m scripts.check_guardrails` —
- [ ] `.venv/bin/python -m pytest -q` (and targeted tests / 及定向测试) —
- [ ] `(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)` —
- [ ] UI screenshots attached if applicable (Desktop + 390px mobile, light & dark) / 如涉及 UI 改动已附桌面端与 390px 移动端（浅/深色）截图

## Self-Review Checklist / 提 PR 前自我评审清单

> Before submitting, review your diff against [`CONTRIBUTING.md`](../CONTRIBUTING.md) / [`CONTRIBUTING.zh-CN.md`](../CONTRIBUTING.zh-CN.md).
> 提交 PR 前，请先对照开发规范完成一次逐条自我评审。

- [ ] **Architecture boundary / 架构边界**: No hardcoded plugin IDs, plugin tool names, plugin-specific event names, or heavy multi-repo R&D orchestration state machines in the main repo. / 未在主仓硬编码具体插件 ID、插件工具名、插件专属事件名或重型编排状态机。
- [ ] **Main session & security / 主会话与安全**: No unnecessary tool schemas or resident subprocesses added to the main session; no silent degradation of sandbox/approval/auth; no personal paths, proxies, intranet configs, or secrets committed; tool outputs are sanitized before metering/truncation. / 未往主会话首屏塞非必要工具 schema 或常驻子进程；沙箱/审批/鉴权无静默降级；无个人路径、代理、内网配置或密钥；工具输出先脱敏再计量/截断。
- [ ] **Version, schema & i18n / 版本、Schema 与国际化**: `VERSION` bumped if `DB_SCHEMA_VERSION` or incompatible plugin capabilities changed; SQL migrations are idempotent and backward-compatible; backend logic & SQL do not match localized text literals; `zh` & `en` i18n keys updated in sync. / 涉及 `DB_SCHEMA_VERSION` 或不兼容插件能力变更时已同步递增 `VERSION`；SQL 增量加列幂等且兼容老库；后端与 SQL 未匹配中文/文案字面量；`zh`/`en` 双语键已同步补齐。
- [ ] **Frontend & copy / 前端与文案**: Primary UI speaks plain human language without internal engineering fields, raw error codes, or branch hashes; power-user controls folded into secondary drawers; UI changes verified on desktop + 390px mobile (light & dark). / 主界面面向普通人说人话，不暴露内部字段/报错码/分支哈希，极客项折叠进次级抽屉；UI 改动已完成桌面端与 390px 移动端（浅/深色）截图自检。
- [ ] **Compatibility & checks / 兼容性与验证**: Developed on an isolated branch/worktree; existing default behavior preserved; `ruff`, targeted/full `pytest`, `tsc`, and `npm run build` all pass locally. / 独立分支/worktree 开发，未破坏存量默认路径行为；本地 `ruff`、定向/全量 `pytest`、`tsc`、`npm run build` 全部通过。
