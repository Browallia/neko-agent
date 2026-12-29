import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import type { ContextSettings, ContextState } from "../src/components/context-compact.tsx";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
      for (const extension of [".ts", ".tsx"]) {
        if (existsSync(new URL(specifier + extension, context.parentURL))) {
          return nextResolve(specifier + extension, context);
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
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
const { ContextCompactControl, contextSettingsChanged, contextUsagePercent, litContextSegments } =
  await import("../src/components/context-compact.tsx");
loader.deregister();

function state(usage_pct: number): ContextState {
  return {
    usage_pct, context_tokens: 5000, soft_limit_tokens: 7500,
    rotate_limit_tokens: 10000, token_source: "measured", rotation_state: "idle",
    active_turns: 0, keep_recent_turns: 4, compaction: null, needs_compact: false,
  } as ContextState;
}

const initialSettings: ContextSettings = {
  context_rotate_max_tokens: "160000",
  context_idle_rotate_hours: "4",
};

function mount(t: test.TestContext) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return {
    container,
    render(props: Partial<Parameters<typeof ContextCompactControl>[0]> = {}) {
      act(() => root.render(createElement(ContextCompactControl, {
        state: undefined,
        settings: initialSettings,
        open: true,
        onOpenChange: () => {},
        compacting: false,
        onCompact: async () => {},
        onSaveSettings: async () => {},
        onRefresh: async () => {},
        ...props,
      })));
    },
  };
}

function edit(input: HTMLInputElement, value: string) {
  act(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
    input.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
}

test("context segments and expanded meter stay finite and within 0..100", (t) => {
  const { render } = mount(t);
  for (const [raw, expected, segments] of [
    [Number.NaN, 0, 0], [-Infinity, 0, 0], [Infinity, 0, 0],
    [-20, 0, 0], [0, 0, 0], [0.1, 0.1, 1], [50, 50, 3],
    [100, 100, 6], [150, 100, 6],
  ]) {
    assert.equal(contextUsagePercent(state(raw)), expected);
    assert.equal(litContextSegments(state(raw)), segments);
    render({ state: state(raw) });
    const meter = document.querySelector<HTMLElement>(".cc-meter-track")!;
    assert.equal(meter.getAttribute("aria-valuenow"), String(expected));
    assert.equal(meter.querySelector<HTMLElement>(".cc-meter-fill")!.style.transform, `scaleX(${expected / 100})`);
  }
  assert.equal(litContextSegments(), 0);
});

test("settings comparison uses normalized numeric values", () => {
  assert.equal(contextSettingsChanged("0160000", "04", initialSettings), false);
  assert.equal(contextSettingsChanged("160001", "4", initialSettings), true);
  assert.equal(contextSettingsChanged("160000", "0", initialSettings), true);
});

test("external settings refresh preserves edited and saving drafts without another context request", async (t) => {
  const { render } = mount(t);
  let refreshes = 0;
  let finishSave!: () => void;
  const save = new Promise<void>((resolve) => { finishSave = resolve; });
  const onRefresh = async () => { refreshes++; };
  const onSaveSettings = async () => save;
  render({ onRefresh, onSaveSettings });
  const tokenInput = document.querySelector<HTMLInputElement>('.cc-settings input[type="number"]')!;
  assert.equal(refreshes, 1);
  render({ settings: { context_rotate_max_tokens: "170000", context_idle_rotate_hours: "4" }, onRefresh, onSaveSettings });
  assert.equal(tokenInput.value, "170000");
  assert.equal(refreshes, 1);
  edit(tokenInput, "200000");
  render({ settings: { context_rotate_max_tokens: "180000", context_idle_rotate_hours: "8" }, onRefresh, onSaveSettings });
  assert.equal(tokenInput.value, "200000");
  assert.equal(refreshes, 1);

  const saveButton = document.querySelector<HTMLButtonElement>(".cc-save")!;
  assert.equal(saveButton.disabled, false);
  act(() => saveButton.click());
  assert.equal(saveButton.textContent, "保存中…");
  render({ settings: { context_rotate_max_tokens: "190000", context_idle_rotate_hours: "9" }, onRefresh, onSaveSettings });
  assert.equal(tokenInput.value, "200000");
  await act(async () => finishSave());
  render({ settings: { context_rotate_max_tokens: "200000", context_idle_rotate_hours: "4" }, onRefresh, onSaveSettings });
  assert.equal(tokenInput.value, "200000");
  assert.equal(refreshes, 1);
});

test("save error keeps its message and draft across settings refresh", async (t) => {
  const { render } = mount(t);
  const onSaveSettings = async () => { throw new Error("阈值暂不可用"); };
  render({ onSaveSettings });
  const tokenInput = document.querySelector<HTMLInputElement>('.cc-settings input[type="number"]')!;
  edit(tokenInput, "200000");
  await act(async () => document.querySelector<HTMLButtonElement>(".cc-save")!.click());
  assert.equal(document.querySelector(".cc-error")?.textContent, "阈值暂不可用");
  render({ settings: { context_rotate_max_tokens: "180000", context_idle_rotate_hours: "8" }, onSaveSettings });
  assert.equal(tokenInput.value, "200000");
  assert.equal(document.querySelector(".cc-error")?.textContent, "阈值暂不可用");
});

test("sparse context uses placeholders without losing real zeroes or settings", t => {
  const { render } = mount(t);
  render({ state: state(10) });
  assert.equal(document.querySelector(".cc-breakdown dd:last-child")?.textContent, "— 轮 · — 字符");
  render({ state: { ...state(10), uncompacted_turns: 0, uncompacted_chars: 0 } });
  assert.equal(document.querySelector(".cc-breakdown dd:last-child")?.textContent, "0 轮 · 0 字符");
  render({ state: {} as ContextState });
  assert.match(document.querySelector(".cc-meter-hint")!.textContent!, /— \/ — tokens/);
  assert.equal(document.querySelectorAll(".cc-settings input").length, 2);
});

test("clearing the cap restores automatic rotation and permits idle-only changes", async (t) => {
  const { render } = mount(t);
  const writes: unknown[] = [];
  const onSaveSettings = async (patch: unknown) => { writes.push(patch); };
  render({ onSaveSettings });
  const [limit, idle] = document.querySelectorAll<HTMLInputElement>(".cc-settings input");
  const save = document.querySelector<HTMLButtonElement>(".cc-save")!;
  edit(limit, "");
  await act(async () => save.click());
  render({ onSaveSettings, settings: { ...initialSettings, context_rotate_max_tokens: "" } });
  assert.equal(save.disabled, true);
  edit(idle, "6");
  await act(async () => save.click());
  assert.deepEqual(writes, [
    { context_rotate_max_tokens: null, context_idle_rotate_hours: 4 },
    { context_rotate_max_tokens: null, context_idle_rotate_hours: 6 },
  ]);
});

test("saved limits can be reset in one click", async (t) => {
  const { render } = mount(t);
  const writes: unknown[] = [];
  render({ onSaveSettings: async patch => { writes.push(patch); } });
  const reset = document.querySelector<HTMLButtonElement>(".cc-settings button")!;
  assert.match(reset.textContent, /70%/);
  await act(async () => reset.click());
  assert.deepEqual(writes, [{ context_rotate_max_tokens: null, context_idle_rotate_hours: 4 }]);
});
