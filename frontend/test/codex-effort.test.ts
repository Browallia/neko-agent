import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";

const window = new Window({ url: "http://localhost/", width: 800 });
const { document } = window;
Object.assign(globalThis, {
  window,
  document,
  Node: window.Node,
  localStorage: window.localStorage,
  sessionStorage: window.sessionStorage,
  matchMedia: window.matchMedia.bind(window),
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".")) {
      const url = new URL(specifier, context.parentURL);
      if (/\.(css|svg)$/.test(specifier)) return { url: url.href, shortCircuit: true };
      for (const extension of [".tsx", ".ts"]) {
        const candidate = new URL(specifier + extension, context.parentURL);
        if (existsSync(candidate)) return { url: candidate.href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (url.endsWith(".svg")) {
      return { format: "module", source: `export default ${JSON.stringify(url)};`, shortCircuit: true };
    }
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    const source = ts.transpileModule(readFileSync(new URL(url), "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ESNext },
      fileName: url,
    }).outputText;
    return { format: "module", source: "import.meta.env = {};\n" + source, shortCircuit: true };
  },
});

const { EffortQuickTrigger, MainEffortControl, effortLabel } = await import("../src/components/codex-effort.tsx");
const { BrandImage, modelLogo } = await import("../src/components/model-brand.tsx");
const { ModelPicker } = await import("../src/components/model-picker.tsx");
const { DshConnection, Badge } = await import("../src/components/connections.tsx");

test.after(async () => {
  loader.deregister();
  await act(async () => window.happyDOM.close());
});

test("effort labels keep the standard tier names", () => {
  assert.deepEqual(
    ["", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"].map(effortLabel),
    ["默认", "None", "Minimal", "Low", "Medium", "High", "XHigh", "Max", "Ultra"],
  );
});

function mount(t: TestContext) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return {
    container,
    render(element: ReturnType<typeof createElement>) {
      act(() => root.render(element));
    },
  };
}

const autoEffort = {
  automatic: true,
  provider: "claude",
  model: "claude-sonnet-4-6",
  options: ["low", "high"],
  value: "high",
};

function button(parent: ParentNode, label: string) {
  const match = Array.from(parent.querySelectorAll("button")).find((el) => el.textContent?.trim() === label);
  assert.ok(match, `Missing button: ${label}`);
  return match;
}

test("EffortQuickTrigger opens the auto route menu and restores focus on Escape or selection", (t) => {
  const { container, render } = mount(t);
  const changes: string[] = [];
  render(createElement(EffortQuickTrigger, { ...autoEffort, onChange: (effort) => changes.push(effort) }));
  const trigger = container.querySelector("button")!;
  assert.match(trigger.getAttribute("aria-label")!, /自动选用 Claude \/ .*Sonnet/);
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  act(() => trigger.click());
  const menu = document.getElementById(trigger.getAttribute("aria-controls")!)!;
  assert.equal(menu.getAttribute("role"), "dialog");
  assert.equal(document.activeElement, menu.querySelector('[aria-pressed="true"]'));

  act(() => window.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape" })));
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(document.activeElement, trigger);

  act(() => trigger.click());
  act(() => document.querySelector<HTMLButtonElement>(".effort-menu button")!.click());
  assert.deepEqual(changes, [""]);
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(document.activeElement, trigger);
});

test("EffortQuickTrigger clamps both edges, keeps internal scrolling, and dismisses on outside events", (t) => {
  const { container, render } = mount(t);
  render(createElement(EffortQuickTrigger, { options: ["minimal"], value: "minimal", onChange() {} }));
  const trigger = container.querySelector("button")!;
  assert.ok(trigger.classList.contains("tone-low"));
  t.mock.method(trigger, "getBoundingClientRect", () => ({ left: -20, bottom: 38 }));
  act(() => trigger.click());
  const popover = () => document.querySelector<HTMLElement>(".effort-quick-popover");
  assert.equal(popover()?.style.left, "8px");
  assert.equal(popover()?.style.top, "46px");
  act(() => popover()!.dispatchEvent(new window.Event("scroll")));
  assert.ok(popover());

  act(() => container.dispatchEvent(new window.Event("scroll")));
  assert.equal(popover(), null);
  assert.equal(document.activeElement, trigger);

  trigger.getBoundingClientRect = () => ({ left: window.innerWidth, bottom: 38 }) as DOMRect;
  act(() => trigger.click());
  assert.equal(popover()?.style.left, `${window.innerWidth - 226 - 8}px`);
  act(() => window.dispatchEvent(new window.Event("resize")));
  assert.equal(popover(), null);

  container.addEventListener("pointerdown", (event) => event.stopPropagation());
  act(() => trigger.click());
  act(() => container.dispatchEvent(new window.PointerEvent("pointerdown", { bubbles: true })));
  assert.equal(popover(), null);
  render(createElement(EffortQuickTrigger, { provider: "agy", model: "gemini-2.5-pro-high", onChange() {} }));
  assert.equal(container.querySelector("button"), null);
});

test("MainEffortControl shows the active route, model-bound effort and unsupported state", (t) => {
  const { container, render } = mount(t);
  const changes: string[] = [];
  const onChange = (effort: string) => changes.push(effort);
  render(createElement(MainEffortControl, { ...autoEffort, onChange }));
  assert.match(container.textContent!, /自动选用 · Claude \/ .*Sonnet/);
  assert.equal(button(container, "High").getAttribute("aria-pressed"), "true");
  act(() => button(container, "Low").click());
  assert.deepEqual(changes, ["low"]);

  for (const [provider, model] of [["agy", "gemini-2.5-pro-high"], ["claude", "claude-opus-4-6:high"]]) {
    render(createElement(MainEffortControl, { provider, model, onChange }));
    assert.equal(container.textContent, "推理强度由模型档位决定（High）");
    assert.equal(container.querySelector("button"), null);
  }
  render(createElement(MainEffortControl, { provider: "local", onChange }));
  assert.equal(container.textContent, "当前模型不支持自定义推理强度");
});

test("ModelPicker exposes main effort above desktop and mobile model options", (t) => {
  const { container, render } = mount(t);
  const changes: string[] = [];
  const props = {
    provider: "auto",
    autoProvider: "claude",
    autoModel: autoEffort.model,
    modelsByProvider: { claude: autoEffort.model, agy: "gemini-2.5-pro-high" },
    selectableModels: { claude: [autoEffort.model], agy: ["gemini-2.5-pro-high"] },
    mainEffort: { ...autoEffort, onChange: (effort: string) => changes.push(effort) },
    onSelect: () => assert.fail("changing effort should not select a model"),
  };
  render(createElement(ModelPicker, props));
  act(() => container.querySelector<HTMLButtonElement>(".mp-trigger")!.click());
  assert.equal(container.querySelector(".mp-mobile-effort")?.textContent, "High");
  const desktop = document.querySelector(".mp-detail")!;
  const mobile = document.querySelector(".mp-accordion")!;
  assert.equal(desktop.firstElementChild?.className, "mp-effort-bar");
  assert.equal(mobile.querySelector(".mp-current")?.nextElementSibling?.className, "mp-effort-bar");
  for (const layout of [desktop, mobile]) {
    const effort = layout.querySelector(".mp-effort-bar")!;
    assert.match(effort.textContent!, /自动选用 · Claude/);
    act(() => button(effort, "Low").click());
  }
  assert.deepEqual(changes, ["low", "low"]);

  render(createElement(ModelPicker, {
    ...props,
    provider: "agy",
    mainEffort: { provider: "agy", model: "gemini-2.5-pro-high", onChange: props.mainEffort.onChange },
  }));
  for (const layout of [desktop, mobile]) {
    assert.equal(layout.querySelector(".mp-effort-bar")?.textContent, "推理强度由模型档位决定（High）");
  }
});

test("DSH shows a health reason and only becomes selectable when ready", (t) => {
  const { container, render } = mount(t);
  let checks = 0;
  render(createElement("div", null,
    createElement(Badge, { state: { status: "unavailable", notice: "需要 Node.js 24.22.3" } }),
    createElement(DshConnection, { accounts: {
      auth: { agy: { status: "ready" }, codex: { status: "ready" }, deepseek: { status: "ready" }, dsh: { status: "unavailable", notice: "需要 Node.js 24.22.3" } },
      checking: false, error: "", check: async () => { checks++; }, send: async () => ({ status: "ready" }),
    } }),
  ));
  assert.match(container.textContent!, /环境不满足.*需要 Node.js 24\.22\.3/);
  act(() => button(container, "重新检测").click());
  assert.equal(checks, 1);

  const picks: string[] = [];
  const props = {
    provider: "auto", autoModel: "claude-sonnet-4-6", modelsByProvider: {},
    providerNotices: { dsh: "需要 Node.js 24.22.3" },
    selectableModels: { dsh: ["deepseek-chat"] },
    mainEffort: { provider: "dsh", model: "deepseek-chat", onChange() {} },
    onSelect: (provider: string) => picks.push(provider),
  };
  render(createElement(ModelPicker, props));
  act(() => container.querySelector<HTMLButtonElement>(".mp-trigger")!.click());
  assert.equal(container.querySelector(".mp-mobile-effort"), null);
  const dsh = button(document.querySelector(".mp-rail")!, "DeepSeek DSH在模型与额度中检测环境");
  assert.equal(dsh.disabled, true);
  render(createElement(ModelPicker, { ...props, providerNotices: {} }));
  const ready = button(document.querySelector(".mp-rail")!, "DeepSeek DSH1 个模型");
  assert.equal(ready.disabled, false);
  act(() => ready.click());
  assert.deepEqual(picks, []);
  assert.match(document.querySelector(".mp-detail")?.textContent || "", /DeepSeek Chat/);
  assert.equal(document.querySelector(".mp-detail [title=deepseek-chat]")?.getAttribute("title"), "deepseek-chat");
});

test("subtask drawer posts the chosen effort for Claude and AGY and omits it for a model-bound effort", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const routes = { claude: ["default"], agy: ["default", "gemini-2.5-pro-high"] };
  const providerEfforts = { claude: { default: ["high"] }, agy: { default: ["high"], "gemini-2.5-pro-high": [] } };
  const posts: object[] = [];
  t.mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
    const path = url.split("?")[0];
    if (path === "./api/messages") {
      return Response.json({ messages: [], models: {}, subtask_routes: routes, provider_efforts: providerEfforts });
    }
    if (path === "./api/subtasks") {
      if (init.method === "POST") {
        posts.push(JSON.parse(String(init.body)));
        return Response.json({ ...posts.at(-1), id: posts.length, status: "queued", attempt: 1, title: "测试任务" });
      }
      return Response.json({ items: [], cursor: 0, routes, provider_efforts: providerEfforts });
    }
    if (path === "./api/events") return new Response(new ReadableStream());
    if (path === "./api/briefing") return Response.json({ cards: [] });
    if (path === "./api/approvals") return Response.json({ items: [] });
    if (path === "./api/plugins") return Response.json({ items: [] });
    return Response.json([]);
  });
  localStorage.setItem("agentToken", "test-token");
  const root = document.createElement("div");
  root.id = "root";
  document.body.append(root);
  t.after(() => root.remove());
  await act(async () => { await import("../src/main.tsx"); });

  await act(async () => root.querySelector<HTMLButtonElement>('aside button[aria-label="子任务"]')!.click());
  const drawer = root.querySelector('dialog[aria-label="子任务"]')!;
  const form = drawer.querySelector("form")!;

  function choose(label: string, text: RegExp) {
    act(() => form.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!.click());
    const option = Array.from(form.querySelectorAll<HTMLButtonElement>('[role="option"]'))
      .find((el) => text.test(el.textContent!));
    assert.ok(option);
    act(() => option.click());
  }

  async function submit(prompt: string) {
    const input = form.querySelector("textarea")!;
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!.call(input, prompt);
    act(() => input.dispatchEvent(new window.Event("input", { bubbles: true })));
    const submit = form.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    assert.equal(submit.disabled, false);
    await act(async () => submit.click());
  }

  choose("执行器", /^Claude/);
  act(() => button(form, "High").click());
  await submit("Claude");
  choose("执行器", /^AGY/);
  act(() => button(form, "High").click());
  await submit("AGY");
  choose("子任务模型", /Gemini 2\.5 Pro.*High/);
  assert.equal(form.querySelector(".effort-pills"), null);
  await submit("模型档位");
  assert.deepEqual(posts, [
    { prompt: "Claude", target_provider: "claude", target_effort: "high" },
    { prompt: "AGY", target_provider: "agy", target_effort: "high" },
    { prompt: "模型档位", target_provider: "agy", target_model: "gemini-2.5-pro-high" },
  ]);
});

test("model branding follows the model before its namespace and executor", () => {
  for (const [model, asset] of Object.entries({
    "route/prefix-GeMiNi-2.5": "gemini-color", "prefix-ANTHROPIC": "claude-color", "r/claude-opus": "claude-color",
    "ollama/DeepSeek-r1": "deepseek-color", "OpenAI/Qwen3": "qwen-color", "group-ollama": "ollama",
    "route-gpt5": "openai", "prefix-o1": "openai", "r/o3-mini": "openai", "route_o4": "openai",
    "codex-mini": "openai", "default": "openai", "unknown": "openai",
  })) assert.ok(modelLogo("codex", model)?.endsWith(`/${asset}.svg`), model);
  assert.equal(modelLogo("codex"), modelLogo("openai"));
  assert.ok(modelLogo("agy", "default")?.endsWith("/antigravity-color.svg"));
  assert.equal(modelLogo("agy", "video134"), modelLogo("agy"));
  assert.equal(modelLogo("local", "unknown"), undefined);
});

test("theme inversion follows the SVG, not the executor hosting the model", (t) => {
  const { render, container } = mount(t);
  for (const [provider, model, mono] of [
    ["codex", "default", true], ["codex", "gemini-pro", false],
    ["agy", "default", false], ["agy", "gpt-5", true],
    ["copilot", "default", false], ["copilot", "gpt-5", true],
  ] as const) {
    render(createElement(BrandImage, { provider, model }));
    assert.equal(container.querySelector("img")?.hasAttribute("data-mono-brand"), mono);
  }
  const svg = readFileSync(new URL(modelLogo("agy")!), "utf8");
  assert.match(svg, /<path\b/);
  assert.doesNotMatch(svg, /<(?:filter|image|mask)\b|data:image/i);
});
