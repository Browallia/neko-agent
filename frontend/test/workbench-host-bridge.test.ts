import assert from "node:assert/strict";
import test from "node:test";
import {
  createPluginStorage, createScopedPluginApi, createScopedPluginEvents, isWorkbenchHello,
  randomBridgeToken, sandboxWorkbenchDocument, WORKBENCH_SANDBOX,
} from "../src/plugin-views/host-bridge.ts";
import { offerPluginCompose, ownWorkbenchHash, resolvePluginCompose, withPluginQuote } from "../src/plugin-views/workbench-context.ts";
import type { AppEvent } from "../src/hooks/use-events.ts";

const invalidPaths = [
  "..", "x/../messages", "x/a..b", "x/./y", "x%2f..%2Fmessages", "x/%2e%2e/chat",
  "x/%252f", "x\\y", "x/%5c", "x/#evil", "x/%00", "x/%C2%85", "https://elsewhere.test/x",
  "//elsewhere.test/x", "/api/messages", "plugins/other/api/projects", "/api/plugins/other/api/projects",
  "plugins/sample/config", "p%6cugins/other/api/x", "plugins/sample/api/../config", "x;%2f", "x//y", "x/%zz", "\tx",
];

test("scoped API rejects traversal and cross-plugin aliases before authenticated fetch", async () => {
  let calls = 0;
  const fetcher = createScopedPluginApi("sample", async (path, init) => {
    calls++;
    assert.equal(path, "plugins/sample/api/projects/caf%C3%A9?q=a%2Fb");
    assert.deepEqual([...new Headers(init?.headers)], [["accept", "application/json"]]);
    assert.equal(init?.redirect, "error");
    assert.equal(init?.credentials, "omit");
    return new Response("test", { headers: { "Set-Cookie": "private", "X-Neko-Auth": "private", "Content-Type": "text/plain" } });
  });
  for (const path of invalidPaths) await assert.rejects(fetcher(path), undefined, path);
  await assert.rejects(fetcher("projects", { method: "TRACE" }));
  await assert.rejects(fetcher("projects", { method: "POST", body: "x".repeat(4 * 1024 * 1024 + 1) }));
  const valid = "projects/caf%C3%A9?q=a%2Fb";
  for (const path of [valid, "plugins/sample/api/" + valid, "/api/plugins/sample/api/" + valid]) {
    const response = await fetcher(path, { headers: { Accept: "application/json", Authorization: "no", "X-Neko-Client-Id": "no" } });
    assert.equal(response.headers.get("content-type"), "text/plain");
    assert.equal(response.headers.get("X-Neko-Auth"), null);
    assert.equal(response.headers.get("Set-Cookie"), null);
    assert.equal(await response.text(), "test");
  }
  const forbidden = createScopedPluginApi("sample", async () => { throw Error("must not call host"); }, { allowed: false });
  await assert.rejects(forbidden("projects"), /未声明/);
  assert.equal(calls, 3);
});

test("401 stops concurrent requests and active response bodies; later calls are rejected", async () => {
  const auth = new AbortController();
  let calls = 0;
  let bodyCancelled = false;
  const api = createScopedPluginApi("sample", async (path, init) => {
    calls++;
    if (path.endsWith("/401")) return new Response(null, { status: 401 });
    if (path.endsWith("/stream")) return new Response(new ReadableStream({
      start(controller) { controller.enqueue(new Uint8Array([1])); }, cancel() { bodyCancelled = true; },
    }));
    return new Promise((_, reject) => init!.signal!.addEventListener("abort", () => reject(init!.signal!.reason), { once: true }));
  }, { signal: auth.signal, onUnauthorized: () => auth.abort() });
  const response = await api("stream");
  const read = response.body!.getReader();
  assert.deepEqual((await read.read()).value, new Uint8Array([1]));
  const pending = assert.rejects(api("slow"), { name: "AbortError" });
  const reading = assert.rejects(read.read(), { name: "AbortError" });
  await assert.rejects(api("401"), /令牌/);
  await pending;
  await reading;
  assert.equal(bodyCancelled, true);
  await assert.rejects(api("again"), { name: "AbortError" });
  assert.equal(calls, 3);
});

test("plugin event subscriptions project only their own data and bare connection events", () => {
  let sink: ((event: AppEvent) => void) | undefined;
  const received: unknown[] = [];
  const session = new AbortController();
  const scoped = createScopedPluginEvents("sample", listener => { sink = listener; return () => { sink = undefined; }; }, session.signal);
  scoped(event => received.push(event));
  const own = { type: "plugin_event", plugin_id: "sample", event: "updated", payload: { count: 1 }, droppable: true } as const;
  sink?.({ ...own, plugin_id: "other" });
  sink?.({ type: "chat_delta", delta: "private" });
  sink?.({ type: "approval_required" });
  sink?.({ type: "device_revoked" });
  sink?.({ type: "sync", online_count: 3 });
  sink?.({ type: "offline" });
  sink?.({ type: "server_restarting" });
  sink?.({ ...own, delta: "private" });
  assert.deepEqual(received, [{ type: "sync" }, { type: "offline" }, { type: "server_restarting" }, own]);
  session.abort();
  assert.equal(sink, undefined);
});

test("storage limits UTF-8 keys plus values to 64 KiB and 32 scoped keys", async () => {
  const store = new Map<string, string>();
  const raw = { getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => { store.set(key, value); } };
  const own = createPluginStorage("sample", raw);
  const other = createPluginStorage("other", raw);
  const capacity = "界".repeat(21845);
  await own.set("a", capacity);
  await assert.rejects(own.set("b", ""), /64 KiB/);
  assert.equal(await own.get("a"), capacity);
  assert.equal(await other.get("a"), null);
  await own.remove("a");
  for (let i = 0; i < 32; i++) await own.set(String(i), "");
  await assert.rejects(own.set("x", ""), /32/);
  await own.set("0", "updated");
  assert.equal(await own.get("0"), "updated");
  await assert.rejects(own.set("../other", "x"));
});

test("one-time channel handshake requires opaque origin, exact window and 128-bit random token", () => {
  const token = randomBridgeToken();
  const nonce = randomBridgeToken();
  assert.match(token, /^[0-9a-f]{32}$/);
  assert.notEqual(token, nonce);
  assert.equal(new Set(Array.from({ length: 32 }, randomBridgeToken)).size, 32);
  const source = {} as Window;
  const hello = { origin: "null", source, data: { type: "neko:ready", token } };
  assert.equal(isWorkbenchHello(hello, source, token), true);
  assert.equal(isWorkbenchHello({ ...hello, origin: "http://localhost" }, source, token), false);
  assert.equal(isWorkbenchHello({ ...hello, source: null }, source, token), false);
  assert.equal(isWorkbenchHello(hello, source, nonce), false);
  assert.ok(!WORKBENCH_SANDBOX.includes("allow-same-origin"));
  const srcdoc = sandboxWorkbenchDocument(token, nonce, "http://localhost");
  assert.match(srcdoc, /connect-src 'none'; worker-src 'none'/);
  assert.ok(srcdoc.includes(`script-src 'nonce-${nonce}' blob:`));
  assert.throws(() => sandboxWorkbenchDocument("bad", nonce, "http://localhost"));
});

test("compose only stages context, preserves drafts, and makes the outgoing prefix visible and bounded", () => {
  const item = { pluginId: "sample", pluginName: "项目插件", text: "新的问题", returnHash: "#board/room", quote: { label: "门禁", summary: "长".repeat(400) } };
  const existing = offerPluginCompose("未发送草稿", {}, item);
  assert.equal(existing.draft, "未发送草稿");
  assert.equal(existing.state.pending, item);
  assert.equal(existing.state.reference, undefined);
  assert.deepEqual(resolvePluginCompose(existing.draft, existing.state, "ignore"), { draft: existing.draft, state: { reference: undefined } });
  assert.deepEqual(resolvePluginCompose(existing.draft, existing.state, "attach"), { draft: existing.draft, state: { reference: item } });
  assert.deepEqual(resolvePluginCompose(existing.draft, existing.state, "replace"), { draft: item.text, state: { reference: item } });
  assert.equal(offerPluginCompose("", {}, item, true).state.pending, item);
  assert.deepEqual(offerPluginCompose("", {}, item), { draft: item.text, state: { reference: item } });
  assert.equal(withPluginQuote(existing.draft, existing.state.reference), existing.draft);
  const [prefix, draft] = withPluginQuote(existing.draft, item).split("\n\n");
  assert.equal(Array.from(prefix).length, 300);
  assert.match(prefix, /^［项目插件 · 门禁］/);
  assert.equal(draft, existing.draft);
  assert.match(withPluginQuote("/dispatch codex 问题", item, /^\/dispatch codex +/), /^\/dispatch codex ［项目插件/);
  assert.equal(ownWorkbenchHash("#board", "#board/room?q=test"), true);
  for (const hash of ["#board2/room", "#plugins/sample", "https://outside.test", "#board%2Froom"]) {
    assert.equal(ownWorkbenchHash("#board", hash), false);
  }
});

test("only a live trusted editor event can select the session input route", async () => {
  const post = { method: "POST", body: JSON.stringify({ text: "read", request_id: "request" }),
    userInput: { event: new Event("click"), editor: {} as HTMLTextAreaElement } };
  const api = async (path: string, init?: RequestInit) => {
    assert.equal(path, "plugins/sample/api/projects/A/messages");
    assert.equal(init?.credentials, "omit");
    return new Response("ok");
  };
  await createScopedPluginApi("sample", api)("projects/A/messages", post);
  await assert.rejects(createScopedPluginApi("sample", api, { trustedInput: true })("projects/A/messages", post));
});
