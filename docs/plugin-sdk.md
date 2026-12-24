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
