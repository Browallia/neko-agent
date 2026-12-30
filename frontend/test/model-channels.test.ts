import assert from "node:assert/strict";
import test, { after } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import { createServer } from "vite";
import { formatModelDisplay } from "../src/lib/model-meta.ts";

const window = new Window();
const document = window.document;
Object.assign(globalThis, {
  window, document, matchMedia: window.matchMedia.bind(window), IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const server = await createServer({
  configFile: false, server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
after(() => server.close());
const { ModelPicker } = await server.ssrLoadModule("/src/components/model-picker.tsx");
const { CustomSelect } = await server.ssrLoadModule("/src/components/ui-select.tsx");
const { Gauges } = await server.ssrLoadModule("/src/components/insights.tsx");
const { Connection } = await server.ssrLoadModule("/src/components/connections.tsx");
const { QuotaRingsWidget } = await server.ssrLoadModule("/src/components/quota-rings.tsx");
const id = "api-abcdef123456--gemini-2.5-flash";
const channel = { kind: "api", channel: "Test API", base_model: "gpt-4.1" } as const;

test("display strips source IDs without changing the routing value", () => {
  const fallback = formatModelDisplay("codex", id);
  assert.equal(fallback.title, "Gemini 2.5 Flash");
  assert.equal(fallback.channel, "外部 API");
  const fmt = formatModelDisplay("codex", id, channel);
  assert.equal(fmt.raw, id);
  assert.equal(fmt.title, "GPT-4.1");
  assert.equal(fmt.tier, undefined);
  assert.equal(formatModelDisplay("codex", "api-abcdef--gpt-4.1-high").tier, "High");
  assert.equal(fmt.channelTone, "api");
  assert.equal(formatModelDisplay("codex", "api-abcdef--gpt-4.1").title, fmt.title);
});

test("both picker layouts and select prefix the title and keep the original ID", () => {
  const root = createRoot(document.body);
  let selected;
  act(() => root.render(createElement(ModelPicker, {
    provider: "codex", currentModel: id, modelsByProvider: { codex: id },
    selectableModels: { codex: ["own", id] }, mainEffort: {},
    codexChannels: { own: { kind: "provider", channel: "Bridge" }, [id]: channel },
    onSelect: (_, value) => { selected = value; },
  })));
  assert.equal(document.querySelector(".mp-trigger-title").textContent, "Test API · GPT-4.1");
  act(() => document.querySelector(".mp-trigger").click());
  for (const layout of [".mp-split", ".mp-accordion"]) {
    const menu = document.querySelector(layout);
    assert.deepEqual([...menu.querySelectorAll(".mp-channel-group-head")].map(e => e.textContent),
      ["Bridge", "Test API"]);
    assert.equal(menu.querySelector(".selected .mp-model-top").firstElementChild.textContent, "Test API");
  }
  act(() => document.querySelector(".mp-accordion .mp-model-item.selected").click());
  assert.equal(selected, id);
  act(() => root.render(createElement(CustomSelect, {
    value: id, options: [{ value: id, label: "GPT", prefixBadge: "Test API", prefixTone: "api" }],
  })));
  act(() => document.querySelector(".ui-select-trigger").click());
  assert.equal(document.querySelector(".ui-select-value").firstElementChild.textContent, "Test API");
  assert.equal(document.querySelector(".ui-select-opt-head").firstElementChild.textContent, "Test API");
  act(() => root.unmount());
});

test("dynamic quotas render in order with safe management links and distinct mini rings", () => {
  const root = createRoot(document.body);
  const extra = { kind: "extra", badge_status: "ready", source: "Test credits" };
  const data = {
    codex: { source: "CLI" }, agy: { source: "CLI" }, deepseek: { source: "Balance" },
    "api_source:a": { ...extra, title: "Test API", rings: [{ label: "USD", amount: "12.50" }],
      manage_url: "http://localhost:9000/sources" },
    codex_provider: { ...extra, title: "Bridge",
      rings: [{ label: "Credits", percent: 19, reset: "2030-01-01T00:00:00Z" }] },
    "api_source:b": { ...extra, title: "Other", badge_status: "unconfigured",
      manage_url: "http://localhost:9000@example.org/" },
  };
  act(() => root.render(createElement(Gauges, { data, usage: {}, accounts: {} })));
  const cards = document.querySelectorAll(".gauges");
  assert.match(cards[2].textContent, /Bridge已就绪.*重置.*19%/);
  assert.match(cards[3].textContent, /Test API.*\$12\.50/);
  assert.match(cards[4].textContent, /待配余额令牌/);
  assert.match(cards[5].textContent, /DeepSeek DSH/);
  assert.equal(document.querySelectorAll(".quota-manage").length, 1);
  assert.equal(document.querySelector(".quota-manage").rel, "noopener noreferrer");
  act(() => root.render(createElement(QuotaRingsWidget, { quotas: data })));
  const radii = [...document.querySelectorAll(".qr-svg g")].map(g => g.firstElementChild.getAttribute("r"));
  assert.deepEqual([...document.querySelectorAll(".qr-svg g")].map(g => g.getAttribute("data-provider")),
    ["agy", "codex", "codex_provider"]);
  assert.equal(new Set(radii).size, 3);
  act(() => document.querySelector(".qr-trigger").focus());
  assert.match(document.querySelector(".qr-hover-list").textContent, /Bridge.*19%.*Test API.*\$12\.50/);
  act(() => root.unmount());
});

test("Copilot background checks and usage totals never look like a login prompt or a balance", () => {
  const root = createRoot(document.body);
  const data = {
    copilot: {
      source: "GitHub Copilot", cumulative: true,
      rings: [{ label: "累计 AI Credits", usage_unit: "AI Credits", amount: "12.5" }],
    },
  };
  const accounts = { auth: { copilot: { status: "unavailable", probing: true } } };
  act(() => root.render(createElement(Gauges, { data, usage: {}, accounts })));
  const card = [...document.querySelectorAll(".gauges")].find(node => node.textContent.includes("GitHub Copilot"));
  assert.match(card.textContent, /检测中.*本地累计用量.*累计 AI Credits12\.5/);
  assert.doesNotMatch(card.textContent, /余额|登录|环境不满足/);
  act(() => root.render(createElement(QuotaRingsWidget, { quotas: data })));
  act(() => document.querySelector(".qr-trigger").focus());
  const hover = document.querySelector(".qr-hover-list").textContent;
  assert.match(hover, /本地累计用量.*累计 AI Credits12\.5/);
  assert.doesNotMatch(hover, /余额/);
  act(() => root.unmount());
});

test("blocked Copilot launchers show localized repair instructions, not a login command", async () => {
  const { setLanguages } = await server.ssrLoadModule("/src/i18n/index.ts");
  const root = createRoot(document.body);
  const state = { status: "unavailable", requires_native_cli: true, notice: "private error", command: "bad.cmd" };
  const accounts = { auth: { copilot: state } };
  for (const locale of ["en", "zh-CN"]) {
    await setLanguages({ ui_locale: locale, reply_language: locale }, false);
    act(() => root.render(createElement(Connection, { service: "copilot", accounts })));
    assert.match(document.body.textContent, locale === "en" ? /Windows launcher/ : /Windows 脚本/);
    assert.match(document.body.textContent, /@github\/copilot.*copilot\.exe/);
    assert.doesNotMatch(document.body.textContent, /private error|bad\.cmd/);
    assert.equal(document.querySelectorAll("button").length, 1);
    assert.ok(document.querySelector(".auth-check"));
  }
  act(() => root.unmount());
});
