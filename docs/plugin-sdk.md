# 插件 SDK 1.5

插件通过 `from neko_plugin_sdk import PluginBase, …` 引用公共契约；`__all__` 列出所有公共符号。旧的 `backend.plugins.sdk` 入口仍指向同一实现。宿主接受 `schema_version: "1.0"` 和 `"2.0"`，按使用的能力声明最低宿主版本。工具仍只通过二级工具发现，不加入主会话的首屏工具列表。

## 权限变更与隔离执行（宿主 1.8.1）

安装包按已校验的快照加载。宿主返回 `permission_diff`，对比的是上一次批准的授权，不是更新源的预览或尚未启用的版本。新增工具、事件、域名、进程、运行时或宿主接口授权后，插件保持停用，必须重新确认当前指纹。降权后再次启用会收窄基准。`external_write` 工具需要单次强确认。

```json
{"runtime":{"type":"python_process","entry":"plugin:Plugin","timeout_sec":15,"max_concurrency":4}}
```

- `python_inproc` 只用于受信代码。同步调用由工作线程执行；超时不会强制终止线程，异步代码仍须主动让出事件循环。需要硬超时或崩溃隔离时选择 `python_process`，不能把不受信任的旧插件直接当作进程插件加载。
- 进程模式不回退到进程内执行。Linux 上可使用支持用户和网络命名空间的 Bubblewrap。其他平台可设置 `NEKO_PLUGIN_SANDBOX_IMAGE` 指向本机 Podman 或 Docker 中预先准备的受信 Linux 镜像（提供 `python`，版本符合宿主最低要求）；宿主不自动拉取镜像。镜像不得内置凭据。
- 进程只接收快照、公共 SDK、非密配置与调用参数，不挂载宿主工作区或数据库，不继承宿主令牌。通过标准输入输出传输换行分帧的 JSON-RPC 2.0，`initialize` 协商协议版本 1。每代进程串行执行，超时或协议异常会终止该代并撤下工具，手动重载建立新进程，不重放原请求。
- v1 支持工具、事件钩子、设置动作与 API 型 provider。`ctx.http` 代理缓冲的公网请求，仍由宿主校验网络权限（响应上限 1 MiB）。不传输原生 CLI profile、服务句柄、宿主密钥或任意宿主方法；依赖这些对象、路由器、存储或私有导入的插件需要适配，不能只改类型。不要将访问令牌放入普通配置。
- `max_concurrency` 默认 4、范围 1–16。普通插件超额时立即拒绝，支持独立会话的插件可短暂等待，详见下文。`timeout_sec` 范围 1–120 秒。工具结果和单个 RPC 帧上限 2 MiB，插件 HTTP 接口响应上限 16 MiB。进程内 `ctx.http` 的出站限制见下文。

## `ctx.http`：受管出站请求

| 清单权限 | 单次请求的选项 | 允许目标 |
| --- | --- | --- |
| `network:outbound`、`network:outbound:*` | 无 | 公网 HTTPS |
| `network:outbound:example.com`、`network:outbound:*.example.com` | 无 | 指定公网 HTTPS 主机或子域；`*.example.com` 不含裸域 |
| `network:loopback` | `allow_loopback=True` | `127.0.0.1`、`localhost`、`[::1]` 的 HTTP / HTTPS |
| `network:private` | `allow_private=True` | RFC 1918、CGNAT 和 IPv6 ULA 的 HTTPS，包括 Tailscale |

没有网络权限时，`ctx.http` 为 `None`。权限通过后宿主解析并验证全部 DNS 结果，连接固定到已核验的 IP，TLS 仍校验原主机名。即使开启私网权限，云元数据、链路本地和其他保留地址仍会被拒绝。回环权限不触发外网工具风险升格，私网权限参与风险判断。

```python
async with self.ctx.http.stream("GET", endpoint, timeout=10, max_response_bytes=65536) as response:
    response.raise_for_status()
    async for line in response.aiter_lines():
        consume(line)
```

- `request`（以及 `get`、`post`、`head`）默认限制 15 秒、2 MiB，缓冲硬上限 10 MiB；`stream` 默认 30 秒、16 MiB。超时是总时长（含 DNS 和读体），最大可配 600 秒。响应使用 `identity` 编码，拒绝压缩体，避免解压绕过上限。
- 默认不跟随跳转。开启 `follow_redirects=True` 后，每跳重检域名与全部解析 IP，不允许离开首跳的网络层级，也不允许 HTTPS 降级为 HTTP。跨源不转发调用者请求头，也不重放请求体。支持 WebDAV 方法。
- 仅在插件请求传入 `allow_env_proxy=True`，且宿主设置 `NEKO_PLUGIN_ALLOW_ENV_PROXY=1` 或对应插件的 `host_preferences.network.allow_env_proxy=true` 时，公网 HTTPS 才使用 `HTTPS_PROXY` / `https_proxy`。遵循 `NO_PROXY` / `no_proxy`，代理 CONNECT 也只使用核验过的 IP；实际走代理的响应禁止自动跟随跳转。不读取 `.netrc`，回环和私网不走代理。
- 只在 `async with` 内消费流。卸载时端口与连接池关闭。颁发新上下文后不要继续使用旧端口。

宿主按需注入 `ctx.runtime`（`runtime:invoke`）、`ctx.secret_vault`（`secrets:own`）和 `ctx.services`（`service` 能力 + 指定 `process:spawn:<binary>`）。使用 `register_redaction` 注册本插件作用域的外部密钥；CLI 短探测用 `ctx.services.probe`，无需启动常驻服务。

`python_inproc` **不是安全沙箱**：只启用可信插件。旧版插件直接导入 `httpx` 或宿主私有模块时，宿主默认只记录一次快照审计，并在插件详情返回 `compatibility_warnings`，不拦截。迁移验证可显式设置 `NEKO_STRICT_PLUGIN_SDK=1` 拒载存在审计提示的插件。此 AST 审计不是运行时隔离，也不能覆盖所有动态导入。

## 插件早报缓存

在 webhook、手动 action 或后台同步成功提交数据后，调用同步方法 `ctx.invalidate_digest_cache() -> None`。宿主清除本插件的当天早报、本 ISO 周以及默认周报所对应的缓存，并发送早报更新事件。下一次读取时按需重算卡片。工作线程中的调用会排入宿主事件循环。兼容旧宿主时可按能力检测：

```python
invalidate = getattr(self.ctx, "invalidate_digest_cache", None)
if callable(invalidate):
    invalidate()
```

如果插件提供 `sparkline.dates`，使用与 `values` 一一对应的 `YYYY-MM-DD` 日期列表，最多 31 项。宿主会忽略无效或无法对齐的日期。

## 通用堆叠柱状图 `stacked_bars`

同一结构可用于 `DigestItem.sparkline`（也支持旧 `BriefingSection.sparkline`）和声明式 `ViewPayload.spec.blocks`。早报用 `kind: "stacked_bars"`，看板用 `type: "stacked_bars"`。这与旧的横向构成条 `type: "stacked_bar"` 是两个不同的块；原折线 `{label, values, unit?, dates?}` 或 `kind: "line"` 不变。为旧宿主提供回退时，可检测 `"stacked_bars" in getattr(neko_plugin_sdk, "VIEW_DECLARATIVE_BLOCKS", ())`，否则继续发送原折线或既有看板块。

```python
chart = {
    "label": "工时构成", "unit": "h",
    "series": [
        {"key": "build", "label": "开发", "tone_slot": "deep"},
        {"key": "review", "label": "评审", "tone_slot": "accent"},
    ],
    "items": [
        {"date": "2026-12-23", "total": 5.2, "segments": {"build": 4.0, "review": 1.2},
         "detail": {"summary": "完成首轮验收", "meta": [{"label": "开始", "value": "09:30"}]}},
        {"date": "2026-12-24", "total": 7.6, "segments": [5.6, 2.0]},
    ],
    "target": {"value": 7.5, "label": "计划"},
    "show_average": True,
}
briefing_trend = {"kind": "stacked_bars", **chart}
view_block = {"type": "stacked_bars", "title": "每日工时", **chart}
```

- **图例**：`series`（也可写为 `segments`）含 1–6 段，顺序从柱底到柱顶。`key` 唯一，匹配 `[A-Za-z0-9][A-Za-z0-9_-]{0,39}`；`label` 必填，最多 48 字符。`tone_slot`（别名 `tone` / `color_token`）只允许 `deep`、`mid`、`accent`、`warm`、`info`、`warn`；未指定时宿主按顺序配色，不接受自定义 CSS。
- **数据**：`items` 含 1–31 列，按提供顺序展示；时间序列建议按日期升序。每列提供真实的 `YYYY-MM-DD`（从该日期计算星期，不从早报日期倒推）或分类 `label`。`label`、`sublabel` 各最多 48 字符；`total_display` 可覆盖展示值，最多 32 字符。`segments` 可按 `key` 提供非空对象（缺省段补 `0`、不允许未知键），或提供与图例等长的数值数组。各数值（包括 `total` 和参考线）须为 `0` 到 `10^12` 的有限数，不接受布尔值。柱高由各段求和；`total` 是插件发布的指标，可与堆叠和不同，用于展示、均值及目标差。
- **参考线**：`target`（别名 `reference_line`）和 `average` 均可提供 `{value, label?}`，标注最多 40 字符。未提供 `average` 且 `show_average: true` 时按所有 `total` 计算，不受分页或可选段显示影响；覆盖连续七个自然日时显示「7 日均值」。`unit` 最多 16 字符，`label` 最多 80 字符，`summary_line` 最多 160 字符。
- **详情**：默认可点击展开；`interactive: false` 关闭详情。`detail.summary` 最多 240 字符；`detail.meta` 最多 8 项，可为短文本（120 字符）或 `{label, value}`（32、80 字符）。宿主显示总值、相对目标的差值和各段数值；默认占比按可见分段和计算。`detail.breakdown` 可按已有 `key` 各提供一次 `{value_display?, share_display?, note?}`（32、32、80 字符）。可为当列提供 `badge: {label, tone?}`（40 字符；`ok`、`warn`、`danger`、`neutral`、`info`）。容器放不下时自动分页，详情仍可切到相邻列。
- **可选分段**：在图例中标记 `optional: true`，再提供 `toggle_optional_series: {key, label, default_visible?}`（标签最多 48 字符，默认可见）。切换只改变该段的可见性和默认占比，不改 `total`、纵轴范围或参考线。看板另可使用 `title`（80 字符）和 `subtitle`（160 字符）作为块标题。

图表仅投影已知字段，文本先脱敏再裁剪（单个原始文本不得超过 4096 字符），不解析 HTML。无效图表整体丢弃，早报其余内容与看板其他块保留；不会通过截断列或过滤个别数值来改变数据对应关系。

## 工作台与 HostBridge v1

`workspace.nav` 的 `isolation` 可声明 `sandbox_iframe` 或 `trusted_esm`。Manifest 2.0 默认使用沙箱；1.0 继续默认使用原有同源加载器。工作台入口是 `ui/` 中已声明的单文件 ESM（沙箱每项资产上限为 1 MiB，同源为 512 KiB），可另带一份 CSS。沙箱插件须自带 UI 运行时，不可从外部加载依赖，也不能读取宿主 DOM、令牌或存储。沙箱内的 CSP 阻止直连 API、外链子资源与 Worker；iframe 自身导航由宿主销毁桥接，但这不是浏览器级的网络零出站保证。隔离只适用于工作台前端，并不隔离 `python_inproc` 插件后端；`trusted_esm` 则始终与宿主共享浏览器上下文，桥接限制不是同源脚本的安全隔离。

可复制 [`workbench-bridge.d.ts`](workbench-bridge.d.ts) 作为插件仓的类型契约：

- 沙箱工作台导出 `createWorkbench(bridge, root, routeHash)`（也可默认导出）；宿主通过私有通道初始化，在 iframe 内将同一对象暴露为 `window.nekoBridge`。在 `root` 内挂载 UI，卸载时整个 iframe 被销毁。不要在加载过程中等待用户交互才返回。
- 同源工作台保留 `createWorkbench(sdk) → React 组件` 与旧 `api`、`subscribeEvents`、`hash`、`writeHash` props；统一桥通过 `props.bridge` 注入。沙箱不会注入宿主 React 或 UI 组件。
- 声明 `api` 后，`bridge.api.fetch("orders?limit=10")` 请求本插件 `/api`。旧 `plugins/<自身 ID>/api/...` 写法仍可使用。需要流式响应时，可读取 `Response.body` 或调用 `bridge.api.stream(path, init, onChunk)`；调用方须消费或取消响应体，避免占用在途配额。不支持请求重定向。`bridge.events.subscribe` 仅提供本插件事件与连接状态，可用返回函数取消订阅。
- `bridge.storage` 只存字符串，最多 32 键，键和值合计 64 KiB（UTF-8）。`bridge.theme.get/subscribe` 提供宿主主题、视口和 CSS Token，沙箱会自动更新根元素。`bridge.nav.setHash` 只能写当前工作台的哈希；需要打开宿主页面时请使用 `bridge.nav.openHostRoute` 的有限目标。
- 从工作台的按钮等明确交互调用 `bridge.chat.compose({ text, quote: { label, summary, deep_link } })`。宿主保留已有草稿并让用户选择；没有自动发送方法，只有用户实际发送时才会在该条消息中附上可见引用。简报 `deep_link` 同样只能直达该插件已启用的工作台。

## 声明式外观主题

外观主题使用 Manifest 2.0，运行时为 `{"type":"static_theme"}`，能力为 `["theme"]`，权限为 `[]`。在插件中心安装并确认 SHA-256 指纹后，色板会出现在外观选择器。更新包内容会生成新指纹并重新要求确认。

```json
{
  "schema_version": "2.0",
  "id": "neko-theme-pine",
  "name": "松风手账",
  "version": "1.0.0",
  "description": "暖米纸与松针绿",
  "author": {"name": "Example"},
  "license": "MIT",
  "min_pa_version": "1.4.0",
  "runtime": {"type": "static_theme"},
  "capabilities": ["theme"],
  "permissions": [],
  "theme": {
    "palettes": [{
      "id": "pine",
      "name": "松风手账",
      "extends": "tide",
      "tokens": {
        "shared": {"--radius-md": "16px"},
        "light": {"--accent-primary": "#276b5b"},
        "dark": {"--accent-primary": "#a8d5bd"}
      },
      "thinking": {"preset": "cat", "lines": ["正在翻阅手账…"]}
    }]
  }
}
```

每包可定义 1–4 个色板，继承 `tide`、`hearth` 或 `ink`。颜色使用六位十六进制值，圆角使用 0–99px，动效预设为 `default`、`gentle` 或 `still`。正文字体等 Token 支持 `system`、`serif`、`mono`，也可引用 `fonts` 中声明的包内 WOFF2 字体，如 `"Pine Sans", var(--neko-base-font-sans)`。思考预设为 `cat` 或 `minimal`，最多 24 条文案，每条最多 40 字。

`assets` 把插画槽位映射到 `assets/` 内的 PNG、JPEG 或 WebP。每个声明资源最多 1 MiB，每包最多 32 个声明资源，总大小最多 8 MiB。主题配置中的替换资源从包内已声明的插画选择。关键文字与背景在浅色和深色中分别校验，低于 2.0:1 拒绝，低于 4.5:1 提示。

主题停用时会回到潮汐青。打开 `?baseline-ui=1` 可跳过当前主题并在顶部停用它、恢复默认或退出安全模式。

### 包内受限样式（宿主 1.5.0+）

在色板上声明 `"styles": "styles/paper.css"`，也可以按级联顺序声明最多两个路径（如 `["styles/common.css", "styles/paper.css"]`）。设置 `"min_pa_version": "1.5.0"`。旧的纯 Token 主题无需改动清单或重新确认指纹。CSS 文件改变则属于包内容更新，需要重新确认；样式不授予网络权限，也不改变 `static_theme` 的零 Python 执行方式。

```css
[data-neko-part="header"] {
  background-color: rgb(255 254 250 / 88%);
  background-image: theme-asset("assets/paper-grain.webp");
  backdrop-filter: blur(8px);
}
:root[data-resolved-theme="dark"] [data-neko-part="header"] {
  background-color: rgb(25 31 36 / 88%);
}
[data-neko-part="md-root"] > p {
  color: var(--text-body);
  line-height: 1.6;
}
```

- **部位**：`shell`、`sidebar`、`header`、`chat-thread`、`bubble-assistant` 只接受选中自身的非继承式装饰；只有 `header`、`bubble-assistant` 可增加少量内边距。为避免裁切或移动保护区，`shell`、`sidebar` 的圆角最多 8px，`shell`、`chat-thread` 不支持背景滤镜。
- **叶子**：`welcome`、`bubble-user`、`composer`、`thinking`、`md-root`、`md-code`、`md-table`、`viz-card` 支持局部排版和间距；仅允许一层受限的语义子标签，例如 `md-root > p` 或 `composer textarea`。支持 `:hover`、`:focus-within`、`:focus-visible`、`:active`。装饰伪元素限叶子、空内容、负层级和有界尺寸，不接收指针事件。
- **语法**：支持受限颜色、渐变、边框、阴影、字体、`@media`、属性形式 `@supports` 和本地 `@keyframes`；私有 `--theme-*` 变量限颜色，宿主视觉变量只读。禁止 `url()`、`!important`、`@import`、自定义 `@layer`、任意后代/类名选择器、控制可见性和任意定位。校验失败时整个包拒绝加载，而不是尝试修补 CSS。减少动效模式仍由宿主接管。
- **资源与配额**：`theme-asset()` 只接受 `assets/` 内的包图片，计入 1 MiB/资源和 32 个声明资源的现有上限；CSS 最多引用 16 个不同图片。宿主鉴权下载后提供 Blob URL；未声明文件不可通过主题资产接口读取。每色板合计最多 32 KiB、每包 CSS 合计最多 64 KiB；每色板最多 200 条规则、每条最多 8 个选择器、最多 1,000 条声明、单值最多 128 个有效 token；条件最多两层、最多 8 组动画且每组最多 10 帧。
- **恢复**：`config.palettes[色板ID].disable_package_styles: true` 只停用包内样式，不更改 Token、插画或字体，也不改变包指纹。CSS 不进入 8 KiB 首屏快照，不注入插件 iframe；`?baseline-ui=1` 或 `#baseline-ui` 可跳过整套插件主题。

### 用户质感与手写样式

主题配置中的「进阶质感与微调」修改的是本机的色板覆写，不改动插件包、信任指纹或其他用户的配置。保存仍走 `PATCH /api/plugins/{id}/config`，在原有 `config.palettes[色板ID]` 内新增两个可选字段：

- `textures`：以 `bubbles`、`sidebar`、`composer`、`canvas`、`cards` 为键。每项有整数 `blur`（0–16，画布必须为 0）、`light`（0–38）、`shadow`（0–20）、`edge`（`off` / `fine` / `tide` / `warm`）和布尔值 `paper`。省略某部位即沿用主题默认效果。
- `custom_css`：最多 16 KiB。复用包样式的白名单，但不能引用资源（包括 `theme-asset()`）。除了文档上方的标准写法，手写区还接受裸部位名，例如 `对话气泡 { box-shadow: inset 0 0 0 1px #599c8a66; }`；对话气泡会匹配用户与助手两种气泡，仍受各自的保护规则约束。

已鉴权的 `POST /api/plugins/{id}/theme/validate-css` 接受 `{palette_id, fingerprint, textures?, css?, disable_package_styles?}`。此接口不保存内容。成功时返回 `{ok: true, package_preview, hand_preview, assets}`，其中两个样式表只匹配独立预览舞台；失败时返回 `{ok: false, diagnostic}`，不会退回部分通过的手写规则。保存会重新校验，并按「包内效果 → 质感调整 → 手写样式」的源码顺序编译，仍遵循正常选择器优先级。每色板合并后继续受 32 KiB、200 条规则、1,000 条声明和 8 组动画上限约束。安全基线也会跳过用户保存的样式。

## 跨插件领域事件发布（1.5.0+）

插件可在 `plugin.json` 中声明最小权限 `events:publish:<namespace>.<event>`（要求 `min_pa_version >= "1.5.0"`），并通过 `ctx.emit_domain_event(event_name, data)` 向已订阅该事件的健康插件分发领域事件：

- **命名空间隔离**：发布前缀必须与当前插件 ID 派生命名空间一致（例如 `neko-plugin-forge-collab` 仅可发布 `forge_collab.*`），禁止发布宿主保留命名空间（`approval.*`、`subtask.*`、`decision.*`、`todo.*`、`echo.*`、`dreaming.*`、`briefing.*`、`host.*`、`system.*`、`plugin.*`、`security.*`、`auth.*`、`runtime.*`、`channel.*`）或其他插件的事件。
- **有界投递与脱敏**：`data` 须为有界、仅字符串键的 JSON 安全映射（嵌套深度 ≤ 6、单层项数 ≤ 256、总节点数 ≤ 1024、序列化体积 ≤ 64 KiB，拒绝循环引用、DAG 体积爆炸与非有限浮点），经全局凭据脱敏后在宿主事件循环线程中投递（支持从工作线程安全调用）；按发布插件限流（60 次/分钟），自动阻断自触发、双插件乒乓循环与超过 4 跳的因果链。
- **返回值语义**：仅当至少一个启用中、未熔断且队列未满的订阅插件成功受理该事件时返回 `True`；无可用订阅者、已退役代际（generation）、越权或限流时返回 `False`，调用方可据此降级为提醒卡。

### 接续已授权的主会话动作

声明 `continuation:signal` 后，来源插件可通过 `ctx.continuations` 报告一次性等待的结果或撤回等待。只需提醒时继续使用 Attention。详见[插件关注与主会话接续](watch-delivery.md)。

### 提醒、摘要和详情

主会话的提醒回答「这次发生了什么，需要我做什么」。概览回答「现在到哪一步，下一步是什么」。把过程、完整证据和更正原因留在详情里。没有观测到结果时保留未知状态。

| 展示位置 | 内容 | 呈现方式 |
| --- | --- | --- |
| 主会话提醒 | `title` 写变化，`summary` 补充影响和来源 | `facts.source_label` 可填来源名称，`facts.status_label` 可填处理提示，分别最多显示 80 和 40 字。时间由主仓显示，`deep_link` 用于进入详情 |
| 概览和列表 | 当前结论、主线和最近一步 | 正文用宿主 `Markdown compact="links"`，仅允许无账号密码的 HTTP(S) 链接。按钮内用 `compact="label"`，避免嵌套链接 |
| 纯文本卡片 | 简短结论 | 先保留链接名称和代码内容，再按长度截断。长文在渲染后折叠，保留展开入口 |
| 详情和文档 | 决策、过程、证据 | 复用完整 Markdown 渲染 |

发布前用同一份样例对照提醒和概览。至少覆盖无数据、需处理、旧数据、长网址、行内代码和不可信输入。检查浅色桌面和 320 像素深色窄屏，确认没有横向溢出、隐藏的可聚焦链接或重复时间。交互测试验证链接去向及展开操作，截图复核信息层次和文案。

## 1.7.0 独立会话与事件回执

- 需要独立会话的插件同时申请 `runtime:invoke` 和 `runtime:owner`。在 `ctx.runtime.run_turn` 的任务中传入本插件内的 `owner_id` 和稳定的请求 UUID `request_id`。宿主按插件 ID 和会话 ID 分隔任务。执行中的子任务无法再委派。插件可通过 `ctx.runtime.list_tasks(owner_id)` 查询本会话任务。
- 独立会话和插件接口分别计数。每个插件最多同时执行 4 轮，等待确认也计入这 4 轮。同一会话按提交顺序串行处理，排队时不会消耗用户输入或模型预算。运行和排队合计达到 64 轮后，新请求返回 `meta.deferred`，调用方可稍后用原请求编号重试。停用插件会取消运行和排队中的会话。
- 有 `runtime:owner` 权限的插件，其接口、工具调用和活动响应流共用 `max_concurrency`。上限大于 1 时，GET 和 HEAD 请求留出一个名额供停止等操作使用。超额时最多 32 个调用可等待 250 毫秒，超出等候人数或时间会收到 429。仅在处理函数开始前等待，不自动重复执行。
- 用户在工作台发送消息或主会话转交要求时，入队前调用 `ctx.runtime.bind_session_input(owner_id, request_id, text)`。工作台用 JSON POST 提交 UUID 和正文。执行时在 `run_turn` 传入同一编号和 `input_text`。宿主核对本次调用、会话和正文，每条消息只处理一次。任务回执沿用 `delivery_id`，无需重新登记。普通事件可以汇报，不自动获得派发权。
- `workdir` 是默认起点。负责人可在用户交办范围内选择其他真实目录，插件工具可用 `ctx.runtime.caller_has_input()` 检查本次调用是否关联交办。执行仍沿用宿主的工作树和审批策略。
- 插件工具可声明 `"owner_binding": {"id": "note_id", "omit": ["folders"]}`。宿主从提供给该会话的参数中去掉这些字段，调用时注入当前会话 ID。仅限此类会话的工具再声明 `"scope": "owner"`。其他工具仍按原规则对主会话开放。
- 结果经 `on_task_delivery(owner_id, payload)` 回传。按 `delivery_id` 去重，返回 `accepted: true` 和 `status`。处理中返回 `queued` 或 `running`，终态为 `done`、`failed` 或 `archived`。停用后暂停转发，重新启用后继续。初始化时清理超过 30 天的终态回执及调用响应，保留请求指纹避免重复执行。
- 需要应答时，请求方在接收回执的 hook 上声明 `"receipt_for": ["alpha.request"]`。仅允许向直接请求方返回匹配的回执，沿用发布、订阅、过滤、跳数和限频检查。处理回执期间禁止继续发布领域事件。事件入队不代表业务已成功。插件可用清单 `event_labels` 为已授权的事件提供显示名称。
- `continuation:signal`、会话任务、回执与事件名称都要求 `min_pa_version` 至少为 `1.7.0`。

### 本机只读查询

使用下列能力需要同时申请 `runtime:invoke`，宿主版本至少为 1.7.0。插件停用或重载后，旧实例不能再调用这些接口。

| 权限 | 公开接口 | 范围 |
| --- | --- | --- |
| `runtime:repository` | `ctx.runtime.inspect_repository(path, branches=False, source=None)` | 在后台线程调用。检查本地 Git 分支、提交和修改状态。传入源仓库时核对工作树归属，只返回分支和不含凭据的远程主机名与路径。 |
| `runtime:codex_history` | `ctx.runtime.codex_history_home()` | 返回本机历史目录。插件必须限制到用户指定的会话，只读打开索引，不得读取凭据。 |

这两项是受信任的进程内插件权限。宿主检查当前授权和实例，插件仍需核对用户指定的目录与会话。授权历史查阅不代表可以向原会话发送消息。

### 宿主会话与后台任务

独立会话和主会话使用同一个模型运行入口，沿用宿主当前的执行权限、联网配置和审批策略。两者各自提供工作目录、上下文和应用工具。项目负责人负责排查、协调和验收，正式代码修改默认通过 `dispatch_subtask` 派发。这个分工不构成文件写入限制，开启完全访问前请确认工作目录和授权范围。

支持 `live_input_version == 1` 的宿主默认提供 `live_session(owner_id)`。用户插话时，宿主按顺序合并尚未处理的要求，并使旧执行失效。插件通过 `finish()` 提交最终答复后才能续接原生线程。插件重载或切换模型、目录后，从项目资料恢复上下文。旧客户端仍可使用 `bind_session_input`，同一项目启用即时输入后不能混用两种接口。

即时会话中，负责人可以在调用 `get_subtask_result` 时设置 `include_in_reply=true`，将已完成的结果引用附在本轮用户答复中。插件提交这条答复后，传入 `skip_seen_receipt=True` 处理同一任务、同一次执行的普通回执时，宿主返回 `meta.receipt_seen`。插件应确认回执，不再插入助手消息。仅查看结果、答复失败或中断时仍会投递。多任务回执、需要确认的事项和已安排的后续工作独立处理。

`on_step` 中的任务进度包含 `kind=task`、`task_id`、`attempt` 和面向用户的 `title`。请求失败时，`meta.failure_kind` 可取 `quota_exhausted`、`login_required`、`model_unavailable` 或 `temporary`。未识别的错误可以没有此字段。切换模型后应让用户核对原要求及已经执行的操作，避免重复写入。

用户直发消息和有原交办的任务回执使用相同的应用工具。外部事件本身不能授予新权限。缺少原交办时，宿主在隔离环境中分析所给资料，不提供项目工具或复用原生线程。主会话的事件分诊可以使用宿主已核实的事件引用派发只读任务。

实时会话的临时授权跨正常答复保留。停止、打断、暂停或退出即时输入时清除。插件自行管理暂停期间的收件箱时，可调用支持该方法的宿主提供的 `end_session()` 结束当前执行并清除授权，保留排队消息。需要丢弃未处理的输入时使用 `pause()`。

`run_turn` 的 `on_delta("")` 表示清空预览，后续文本从头累加。`on_step` 接收含 `title` 的进展。插件应始终提供完整上下文，另可通过任务字段 `resumed_context=(prompt, messages)` 提供续接用的增量。宿主仅在上一轮已提交、原生会话编号和运行配置均匹配时选用增量。

### 指定 Codex 会话的查阅与关联

同时申请 `runtime:invoke`、`runtime:owner` 和 `runtime:codex_history`。两个工具都声明 `"owner_binding": {"id": "project_id"}`，不使用网络。项目会话的 `project_id` 由宿主注入。调用时必须仍是已授权的同一插件实例。

| 工具 | 参数 | 风险与副作用 | SDK 操作 |
| --- | --- | --- | --- |
| `read_codex_session` | `session_id`，可选 `before`，主会话省略 `project_id` | `L0`、`none` | `read` |
| `link_codex_session` | `session_id`、`project_id`、整数 `expected_revision` | `L1`、`write` | `link` |

用户可发送“查阅 codex://threads/<完整 UUID>”或“关联 <完整 UUID> 到项目 A”。A 为项目编号。项目会话可用“关联 <完整 UUID> 到当前项目”。请把工具参数中的 UUID 转成带连字符的小写形式。宿主核对用户直接提供的编号和当前调用参数。消息中的动词不授予权限，关联操作按工具声明审批。缺少操作或目标时询问用户，避免自动重试。关联调用可以返回第一页和最新版本。已关联记录继续由 `inspect_project` 核对当前项目和关联。

受信任工作台（`trusted_esm`）在原生提交、点击或回车事件回调内，清空输入框前调用 `bridge.api.fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({request_id, text: editor.value.trim()}), userInput: {event, editor}})`。React 使用 `event.nativeEvent`。`editor` 是当前输入框，路由唯一的路径参数为项目编号。沿用 `bind_session_input` 和 `run_turn`，两处传同一正文和请求编号。普通插件 API、桌面桥、模型转交、事件与回执不产生此授权。

在读取正文、写入关联前及返回内容前调用 `ctx.runtime.require_codex_session_access(session_id, operation=operation, project_id=project_id)`，主会话纯读时项目传 `None`。成功返回 `None`，拒绝抛出 `PermissionError`。缺少此方法时提示升级宿主，禁止转用目录权限执行新工具。旧版合并工具沿用原审批。

插件负责项目可见性、归档、版本、关联和数量限制。解除关联时调用 `ctx.runtime.invalidate_codex_session_access(session_id, project_id=project_id)`，使该项目和 UUID 的待处理与执行中授权失效。提交和返回前仍需复查数据库。宿主不保存历史正文，授权仅用于当前交办，插件重载后失效。

### 独立会话接续已确认的工作

新建或替换续跑关联前检查 `getattr(ctx.runtime, "supports_followup_confirmation", False)`。旧宿主缺少该能力时仅支持普通关注，要求续跑时提示升级。新宿主将旧标记 `supports_session_followup` 设为 False，阻止按旧流程提前替换关联。已登记的编号仍能使用。只返回 `_followup_id` 不会获得新授权。

1. 用户明确交办后，负责人在新增关注时传 `continue_work: true`。每次都需确认。获批工具内调用同步方法 `ctx.runtime.followup_request_id()`，同一会话请求、工具名和调用编号得到同一请求编号。其他场合返回 None。跨组件重试沿用原编号。
2. 来源为该请求持久保存待确认的随机关联编号，保留当前有效关联。两个编号均为 32 位小写十六进制字符串。对同一请求重试返回相同编号。工具成功返回 `{"ok": true, "_followup_request_id": request_id, "_followup_id": followup_id}`。宿主在本地事务中保存交办与确认记录，向模型返回 `continuing`，不返回内部编号。
3. 工具返回后或重启时，负责人插件在后台线程调用同步方法 `ctx.runtime.followup_confirmed(owner_id, request_id, followup_id)`。只有返回 True 才能通知来源在本地事务中切换关联。超时、异常或 False 时保留原关联。丢失切换回执时重复查询并幂等切换。不要在数据库事务中等待其他组件。
4. 取消关注或替换后，最后一个引用解除时调用同步方法 `ctx.runtime.revoke_followup(owner_id, followup_id)`。待确认编号也需撤销。重复撤销返回 True，延迟的登记不能重新启用已撤销编号。撤销只阻止之后的领取。

插件为匹配的新事件调用 `run_turn` 时，传入同一 `owner_id`、对应的 `followup_id` 和每批稳定的 `request_id`。宿主只恢复本会话登记的原始要求。外部内容仍为参考资料。不同交办分批发送，取消关注时停止传递编号，重新关注不复用旧编号。普通消息不能直接传入交办正文获得派发工具。没有交办的后台轮次只展示只读工具。

确认卡处理成功时可返回 `{"ok": true, "feedback": "已转交，正在等待接收"}`。宿主仅展示脱敏后的短回执，不触发模型。回执须区分已安排投递和已经完成。
