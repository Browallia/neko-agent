[English](./CONTRIBUTING.md) | **简体中文**

# Neko（`neko-agent`）开发与贡献规范

感谢你为 Neko 贡献代码。本文档沉淀主仓在架构边界、安全与性能基线、版本与国际化纪律以及提 PR 前自审闭环上的真实约束，帮助项目持续保持轻量、可靠与易维护。

**在发起 Pull Request 之前，请先对照本文档逐条自查改动，并完整勾选 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) 中的自我评审清单。**

---

## 1. 架构边界红线

主仓坚持**轻量单栈、通用个人助理**定位，重业务一律不侵入核心：

- **严禁硬编码插件耦合**：禁止在 `backend/` 或 `frontend/` 中硬编码具体插件 ID、插件工具名、插件专属事件名或面向单一插件的业务分支。
- **严禁在主仓堆积重型编排状态机**：禁止把重型多仓研发编排状态机或强垂直业务流程写进主仓。重业务一律通过通用插件协议下沉到插件仓（参考 [`docs/plugin-sdk.md`](docs/plugin-sdk.md)、[`docs/runtime-providers.md`](docs/runtime-providers.md) 与 [Browallia/neko-plugins](https://github.com/Browallia/neko-plugins)）。
- **宿主扩展保持通用与可演进**：为主仓补充插件宿主能力时，只抽象通用、能力驱动且向后兼容的协议原语，不为某个特定插件开专属后门。

---

## 2. 主会话轻量与安全基线

- **保持主会话首屏轻量**：严禁往主会话首屏上下文或初始轮次塞入非必要工具 schema、冗长提示词或常驻后台子进程。低频或重型能力应通过按需发现、后台子任务或插件承载。
- **安全机制绝不静默降级**：沙箱隔离、操作风险审批（`backend/safety/`）与鉴权/权限校验必须遵循 fail-closed；配置缺失、依赖异常或运行时检查失败时，严禁静默降级或绕过。
- **严禁泄露个人本机与内网环境**：禁止在代码、测试、样例数据或文档中提交个人本机绝对路径（如 `/home/<user>/...`、`/Users/...`）、个人代理、内网地址/主机名、真实 API Key、Token 或隐私数据。
- **工具输出先脱敏再计量/截断**：所有工具输出与外部载荷必须**先完成敏感信息脱敏**，再进行长度/Token 计量、截断、写日志或持久化，防止截断把密钥切半导致脱敏失效或泄漏残片。

---

## 3. 版本、Schema 与国际化纪律

- **不兼容变更必须同步递增 `VERSION`**：凡升级 `DB_SCHEMA_VERSION`（`backend/version.py`）或新增不兼容的插件宿主能力（`backend/plugins/sdk.py` 中的 `SDK_API_VERSION`），必须同步递增 `VERSION`（发版时保持 `pyproject.toml`、`frontend/package.json` 和 `frontend/package-lock.json` 一致）。**绝对不允许同一个 `VERSION` 下并存两套不兼容的数据库结构。**
- **SQL 增量迁移必须幂等且兼容老库**：`backend/core/storage.py` 中的增量加列、建索引或表结构演进必须可重复执行（幂等），且能直接兼容老版本数据库平滑启动，不要求用户清库。
- **后端逻辑与 SQL 严禁匹配文案字面量**：后端分支判断、状态机流转、过滤条件与 SQL 查询必须基于稳定枚举值、ID 或结构化错误码，严禁匹配中文（或英文）界面文案字面量。
- **双语 i18n 键同步补齐**：任何面向用户的文案新增或修改，都必须同步更新 `zh` 与 `en` 双语词典（`frontend/src/i18n/zh/`、`frontend/src/i18n/en/` 及必要的 `backend/core/i18n.py`），避免漏键或中英混杂回退。

---

## 4. 前端与文案纪律

- **面向普通人说人话**：按钮、提示、空状态、通知和报错信息应使用清晰自然的人话，让非工程背景用户也能直接理解。
- **主界面不暴露内部工程细节**：不要在主流程界面展示内部工程字段名、原始报错码、堆栈信息、内部事件名或 Git 分支/提交哈希；极客选项与诊断详情应折叠进次级抽屉、可展开面板或设置页次级区域。
- **UI 改动必须完成双端双主题截图自检**：凡涉及前端布局、样式或组件交互的 PR，必须在**桌面端**与 **390px 移动端**的**浅色 / 深色**主题下完成视觉自检，并在 PR 说明中附截图。

---

## 5. 开发流程与提 PR 前自审闭环

- **独立分支或 `git worktree` 开发**：每次功能或修复在独立分支 / worktree 中推进，聚焦单一目标，避免夹带无关格式化改动。
- **不破坏存量默认路径**：改动不得破坏现有用户的默认启动流程、默认配置、既有 API 或主聊天路径行为。
- **提 PR 前在本地跑通以下验证命令**：

```bash
# 后端静态检查
.venv/bin/ruff check backend neko_plugin_sdk tests scripts
.venv/bin/python -m scripts.check_guardrails

# 后端定向测试（迭代期）与全量测试（提 PR 前）
.venv/bin/python -m pytest -q tests/<target_test>.py
.venv/bin/python -m pytest -q

# 前端类型检查、生产构建与单元测试
(cd frontend && npm ci && node scripts/check-plugin-ids.mjs && npx tsc --noEmit && npm test && npx vitest run && npm run build)
```

如涉及浏览器交互、上传或主题流程，请补充运行 `(cd frontend && npm run test:browser)`。

### 提 PR 前自我评审清单

点击 **Create Pull Request** 前，请逐条核对自己的 diff：

- [ ] **架构边界**：未在主仓硬编码具体插件 ID、插件工具名、插件专属事件名或重型领域编排状态机。
- [ ] **主会话与安全**：未往主会话塞入非必要工具 schema 或常驻子进程；沙箱/审批/鉴权无静默降级；未提交个人路径、代理、内网配置或密钥；工具输出先脱敏再计量/截断。
- [ ] **版本、Schema 与 i18n**：升级 `DB_SCHEMA_VERSION` 或新增不兼容插件能力时已同步递增 `VERSION`；SQL 增量迁移幂等且兼容老库；后端逻辑与 SQL 未匹配中文/文案字面量；`zh` / `en` 双语键同步补齐。
- [ ] **前端与文案**：主界面说人话且不暴露内部字段/报错码/分支哈希，极客项折叠进次级抽屉；涉及 UI 改动已附桌面端与 390px 移动端（浅/深色）截图自检。
- [ ] **质量与兼容**：独立分支/worktree 开发，未破坏存量默认路径；本地 `ruff`、定向/全量 `pytest`、`tsc` 与 `npm run build` 均已通过。
