import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && context.parentURL?.includes("/src/") && !/\.[a-z]+$/.test(specifier)) {
      for (const extension of [".ts", ".tsx"]) {
        const candidate = specifier + extension;
        if (existsSync(new URL(candidate, context.parentURL))) return nextResolve(candidate, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});

const browser = new Window({ url: "https://example.com/neko/" });
Object.assign(globalThis, {
  window: browser, document: browser.document, localStorage: browser.localStorage,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const { DevicesDialog } = await import("../src/components/devices-dialog.tsx");
loader.deregister();

async function mount(t: Parameters<Parameters<typeof test>[1]>[0], href: string, data: object, saved?: string) {
  browser.happyDOM.setURL(href);
  browser.localStorage.clear();
  if (saved) browser.localStorage.setItem("nekoPairAddress", saved);
  const container = browser.document.createElement("div");
  browser.document.body.append(container);
  const root = createRoot(container);
  let issued = 0;
  const api = async (path: string) => {
    if (path === "devices") return Response.json(data);
    if (path === "devices/pair-code") {
      issued++;
      return Response.json({ code: "ABCD2345", ttl_seconds: 600 });
    }
    return Response.json({ status: "pending" });
  };
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  await act(async () => {
    root.render(createElement(DevicesDialog, { api, subscribe: () => () => {}, onDismiss() {}, openPlugins() {} }));
  });
  return { container, issued: () => issued };
}

const devices = (auth_mode: string, endpoints: object[] = [], extra: object = {}) => ({
  auth_mode, token_source: auth_mode === "token" ? "auto" : auth_mode === "lan" ? "lan_legacy" : "none",
  bind_host: "127.0.0.1", listen_restricted: true, lan_reachable: false, current_key: null,
  endpoints, devices: [], active_clients: [], ...extra,
});

test("default 0.0.0.0 LAN mode issues a one-time code and renders QR immediately", async t => {
  const { container, issued } = await mount(t, "http://127.0.0.1:8000/", devices("token", [
    { url: "http://192.168.1.25:8000/", label: "192.168.1.25:8000", scope: "lan" },
  ], { bind_host: "0.0.0.0", listen_restricted: false, lan_reachable: true }));
  assert.equal(issued(), 1);
  assert.equal(container.querySelector<HTMLInputElement>('input[aria-label="设备连接链接"]')?.value,
    "http://192.168.1.25:8000/?pair=ABCD2345");
  assert.equal(container.textContent?.includes("当前仅允许本机访问"), false);
});

test("proxy access issues a one-time code and displays a QR without the loopback warning", async t => {
  const { container, issued } = await mount(t, "https://example.com/neko/#devices", devices("token"));
  assert.equal(issued(), 1);
  assert.equal(container.querySelector<HTMLInputElement>('input[aria-label="设备连接链接"]')?.value,
    "https://example.com/neko/?pair=ABCD2345");
  assert.equal(container.textContent?.includes("当前仅允许本机访问"), false);
  assert.equal(container.querySelectorAll(".devices-address option").length, 1);
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 30)); });
  assert.ok(container.querySelector('svg[aria-label="设备连接二维码"]'));
});

test("proxy in local-only mode asks for token auth without issuing a code", async t => {
  const { container, issued } = await mount(t, "https://example.com/neko/", devices("local_only"));
  assert.equal(issued(), 0);
  assert.match(container.textContent ?? "", /当前网址暂不能扫码连接.*开启访问口令保护/);
  assert.equal(container.querySelector(".devices-qr"), null);
  assert.equal(container.querySelector('input[aria-label="设备连接链接"]'), null);
});

test("direct loopback access stays blocked when no backend endpoint exists", async t => {
  const { container, issued } = await mount(t, "http://127.0.0.1:8000/", devices("token"));
  assert.equal(issued(), 0);
  assert.match(container.textContent ?? "", /当前仅允许本机访问.*手机还不能扫码连接/);
  assert.equal(container.querySelector("details")?.hasAttribute("open"), false);
  assert.match(container.querySelector("details")?.textContent ?? "", /HOST=0.0.0.0.*NEKO_PUBLIC_URL/);
  assert.equal(container.querySelector('input[aria-label="设备连接链接"]'), null);
});

test("existing tunnel endpoint still pairs from localhost without a misleading warning", async t => {
  const { container, issued } = await mount(t, "http://localhost:8000/", devices("token", [
    { url: "https://tunnel.example.net/", label: "Tunnel", scope: "remote" },
  ]));
  assert.equal(issued(), 1);
  assert.equal(container.querySelector<HTMLInputElement>('input[aria-label="设备连接链接"]')?.value,
    "https://tunnel.example.net/?pair=ABCD2345");
  assert.equal(container.textContent?.includes("当前仅允许本机访问"), false);
});

test("matching backend endpoint appears once and beats a previously saved address", async t => {
  const { container } = await mount(t, "https://example.com/neko/", devices("token", [
    { url: "https://tunnel.example.net/", label: "Tunnel", scope: "remote" },
    { url: "https://example.com/neko/", label: "Configured", scope: "configured" },
  ]), "https://tunnel.example.net/");
  const options = container.querySelectorAll(".devices-address option");
  assert.equal(options.length, 2);
  assert.equal(container.querySelector<HTMLSelectElement>(".devices-address select")?.value,
    "https://example.com/neko/");
  assert.match(options[1].textContent ?? "", /自定义地址 · Configured/);
});

test("LAN legacy mode never offers a proxy address without a token", async t => {
  const { container, issued } = await mount(t, "https://example.com/neko/", devices("lan"));
  assert.equal(issued(), 0);
  assert.match(container.textContent ?? "", /当前网址暂不能扫码连接.*开启访问口令保护/);
  assert.equal(container.querySelector('input[aria-label="设备连接链接"]'), null);
});
