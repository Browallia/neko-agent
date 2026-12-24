# 插件 SDK 1.3

插件通过 `from neko_plugin_sdk import PluginBase, …` 引用公共契约；`__all__` 列出所有公共符号。旧的 `backend.plugins.sdk` 入口仍指向同一实现。清单继续用 `schema_version: "1.0"`；使用新 SDK 接口时，将 `min_pa_version` 设为 `"1.3.0"`。工具仍只通过二级工具发现，不加入主会话的首屏工具列表。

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
