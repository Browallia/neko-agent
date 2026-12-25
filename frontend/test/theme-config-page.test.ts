import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState, type ComponentProps } from "react";
import ts from "typescript";
import type { Api, Plugin } from "../src/components/plugins.tsx";
import type { ThemeOverrides, ThemePalette, ThemeUpload } from "../src/lib/theme-runtime.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window, document: window.document, localStorage: window.localStorage, IS_REACT_ACT_ENVIRONMENT: true,
  requestAnimationFrame: window.requestAnimationFrame.bind(window),
});
const { createRoot } = await import("react-dom/client");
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
    return { format: "module", shortCircuit: true, source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ESNext, jsx: ts.JsxEmit.ReactJSX },
    }).outputText };
  },
});
const { ThemeConfigPage } = await import("../src/components/theme-config-page.tsx");
loader.deregister();

const palette: ThemePalette = {
  id: "tide", name: "潮汐", extends: "tide", tokens: { light: {}, dark: {} },
  swatches: { light: ["#fff", "#fff", "#fff"], dark: ["#000", "#000", "#000"] },
  assets: {}, fonts: [], motion: "default", thinking: { preset: "cat", lines: [] }, contrast_warnings: [],
};
const plugin: Plugin = {
  manifest: { id: "theme-test", name: "测试主题", version: "1.0.0", description: "", permissions: [] },
  config: {}, enabled: true, status: "active", trust_level: "local", requires_trust: false, fingerprint: "sample",
  update_source: null, status_panel: null, actions: {}, actions_without_config: [], missing: [],
};
const hand = "对话气泡 {\n  background-color: #abcdef;\n}";
const compiled = '@layer neko.theme {\n[data-neko-part="bubble-user"] { background-color: #abcdef; }\n}';
const success = (effects = {}) => Response.json({ ok: true, hand_preview: "", package_preview: "", assets: [], ...effects });
const deferred = <T,>() => Promise.withResolvers<T>();

function mount(t: TestContext, { overrides = {}, hasPackage = false, api = async () => success(),
  save = async () => {}, assetApi = api, uploadsApi = api, uploads = [] }: { overrides?: ThemeOverrides; hasPackage?: boolean; api?: Api;
    assetApi?: Api; uploadsApi?: Api; uploads?: ThemeUpload[];
    save?: ComponentProps<typeof ThemeConfigPage>["save"] } = {}) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const palettes = [{ ...palette, has_package_styles: hasPackage }, { ...palette, id: "ink", name: "墨色" }];
  function Harness() {
    const [busy, setBusy] = useState(false);
    const [saved, setSaved] = useState(overrides);
    return createElement(ThemeConfigPage, {
      plugin: { ...plugin, theme: { plugin_id: plugin.manifest.id, fingerprint: plugin.fingerprint,
        palettes, defaults: palettes, images: [], uploads, overrides: saved } },
      api, assetApi, uploadsApi, baseline: false, refresh() {}, busy, save: async (changes, activate) => {
        setBusy(true);
        try { await save(changes, activate); setSaved(changes); }
        finally { setBusy(false); }
      },
      leave() {}, toggle() {}, useTheme() {}, restoreTheme() {}, setDirty() {}, update() {}, uninstall() {}, reload() {},
      feedback: null, source: "本地",
    });
  }
  t.after(() => { act(() => root.unmount()); container.remove(); });
  act(() => root.render(createElement(Harness)));
  function get<T extends HTMLElement>(selector: string) {
    const element = container.querySelector<T>(selector);
    assert.ok(element, selector);
    return element;
  }
  function button(label: string) {
    const element = [...container.querySelectorAll("button")].find(node => node.textContent?.trim() === label);
    assert.ok(element, label);
    return element;
  }
  const click = (element: HTMLElement) => act(() => element.click());
  const openEditor = () => {
    click(get(".texture-toggle"));
    click(get(".texture-drawer-toggle"));
    return get<HTMLTextAreaElement>(".texture-drawer textarea");
  };
  const notice = () => get(".texture-notice").textContent;
  const style = () => get(".theme-preview style").textContent;
  return { container, get, button, click, openEditor, notice, style };
}

function validationClock(t: TestContext) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(window, "setTimeout", (callback: () => void, delay: number) => setTimeout(callback, delay));
  return () => act(async () => { t.mock.timers.tick(400); });
}

for (const hasPackage of [false, true]) {
  test(`revalidates identical input after ${hasPackage ? "disabling package effects" : "clearing handwritten effects"}`, async (t) => {
    const validate = validationClock(t);
    const second = deferred<Response>();
    const inputs: string[] = [];
    const approved = () => success(hasPackage ? { package_preview: compiled } : { hand_preview: compiled });
    const preset = "对话气泡 {\n  box-shadow: inset 0 0 0 1px #599c8a66;\n}";
    const page = mount(t, { hasPackage, overrides: hasPackage ? {} : { tide: { custom_css: preset } },
      api: async (_path, options) => {
        inputs.push(String(options?.body));
        return inputs.length === 1 ? approved() : second.promise;
      } });
    page.openEditor();
    const save = page.button("保存并应用主题");
    await validate();
    assert.equal(save.disabled, false);
    assert.ok(page.style()?.includes(compiled));

    const checkbox = hasPackage ? page.get<HTMLInputElement>(".texture-package input") : undefined;
    page.click(checkbox ?? page.button("清空手写"));
    assert.ok(!page.style()?.includes(compiled));
    assert.equal(save.disabled, false);
    if (checkbox) page.click(checkbox);
    else page.click(page.button("＋ 细细描边"));
    assert.equal(page.notice(), "正在检查效果…");
    assert.equal(save.disabled, true);
    assert.ok(!page.style()?.includes(compiled));
    await validate();
    assert.deepEqual(inputs, [inputs[0], inputs[0]]);
    assert.equal(save.disabled, true);
    await act(async () => { second.resolve(approved()); });
    assert.ok(page.style()?.includes(compiled));
    assert.equal(save.disabled, false);
  });
}

for (const [status, message] of [[409, "主题已更新，请重新打开设置。"], [404, "找不到这套主题配色，请重新打开设置。"]] as const) {
  test(`validation ${status} shows only a friendly reopen-settings message`, async (t) => {
    const validate = validationClock(t);
    const page = mount(t, { hasPackage: true, api: async () => {
      if (status === 409) throw Object.assign(new Error("fingerprint mismatch"), { status });
      return Response.json({ detail: "package not found" }, { status });
    } });
    page.openEditor();
    await validate();
    assert.equal(page.notice(), message);
    assert.equal(page.get(".texture-notice").querySelector("button"), null);
    assert.equal(page.button("保存并应用主题").disabled, true);
  });
}

test("transient preview failure can be retried without editing", async (t) => {
  const validate = validationClock(t);
  let attempts = 0;
  const page = mount(t, { overrides: { tide: { custom_css: hand } }, api: async () => {
    if (++attempts === 1) throw new TypeError("Failed to fetch");
    return success({ hand_preview: compiled });
  } });
  page.openEditor();
  await validate();
  assert.match(page.notice() ?? "", /^暂时无法检查，请重试。/);
  assert.equal(page.button("保存并应用主题").disabled, true);
  page.click(page.button("重试"));
  assert.equal(page.notice(), "正在检查效果…");
  await validate();
  assert.equal(attempts, 2);
  assert.equal(page.notice(), "检查通过，已同步到预览。");
  assert.ok(page.style()?.includes(compiled));
  assert.equal(page.button("保存并应用主题").disabled, false);
});

test("saving locks the basic form and palette selector until the request settles", async (t) => {
  const pending = deferred<void>();
  const requests: ThemeOverrides[] = [];
  const page = mount(t, { save: (overrides) => { requests.push(overrides); return pending.promise; } });
  const fieldset = page.get<HTMLFieldSetElement>("fieldset.theme-form-column");
  const paletteSelector = page.get<HTMLSelectElement>(".theme-palette-select select");
  const save = page.button("保存并应用主题");
  const rounded = page.button("柔和");
  for (const control of [rounded, page.get('[aria-label="主强调色"]'), page.get('.theme-upload-slot .theme-upload-button'),
    page.get('[aria-label="思考时的提示语"]'), page.get(".theme-two-columns select")]) {
    assert.equal(control.closest("fieldset"), fieldset);
  }
  assert.equal(fieldset.disabled, false);
  page.click(rounded);
  page.click(save);
  assert.deepEqual(requests, [{ tide: { tokens: { shared: { "--radius-md": "16px" } } } }]);
  assert.equal(fieldset.disabled, true);
  assert.equal(paletteSelector.disabled, true);
  assert.equal(save.disabled, true);
  await act(async () => { pending.resolve(); });
  assert.equal(fieldset.disabled, false);
  assert.equal(paletteSelector.disabled, false);
  assert.equal(save.disabled, false);
  assert.equal(rounded.getAttribute("aria-pressed"), "true");
});

test("color controls keep friendly labels without internal name attributes", (t) => {
  const { container } = mount(t);
  const colors = [...container.querySelectorAll(".theme-color-input input")];
  assert.equal(colors.length, 16);
  for (const input of colors) {
    assert.match(input.getAttribute("aria-label") ?? "", /\p{Script=Han}/u);
    assert.equal(input.hasAttribute("name"), false);
  }
});

test("part chips focus the editor at the indented line, both for new and existing blocks", async (t) => {
  validationClock(t);
  const inline = "对话气泡 { background-color: #abcdef; }";
  const page = mount(t, { overrides: { tide: { custom_css: inline } } });
  const editor = page.openEditor();
  const chip = (label: string) => {
    const element = [...page.get('[aria-label="填入部位开头"]').querySelectorAll("button")]
      .find(node => node.textContent === label);
    assert.ok(element);
    return element;
  };
  const expected = `${inline}\n\n输入框 {\n  \n}`;
  for (const [label, prefix] of [["输入框", `${inline}\n\n输入框 {\n  `], ["对话气泡", "对话气泡 { "]]) {
    const part = chip(label);
    part.focus();
    page.click(part);
    assert.equal(document.activeElement, editor);
    await new Promise<void>(resolve => window.requestAnimationFrame(() => resolve()));
    assert.equal(editor.value, expected);
    assert.equal(editor.selectionStart, prefix.length);
    assert.equal(editor.selectionEnd, prefix.length);
  }
});

test("empty package exposes all illustration slots without placeholder selects", t => {
  const page = mount(t);
  assert.equal(page.container.querySelectorAll(".theme-upload-slot").length, 18);
  assert.equal(page.container.querySelectorAll(".theme-upload-slot select").length, 0);
  assert.match(page.get(".theme-upload-details summary").textContent!, /15 项/);
});

test("image references are saved as config deltas and the shared preview blob is released on removal", async t => {
  const item = { ref: "user/usr_12345678901234567890abcd.png", id: "usr_12345678901234567890abcd.png", name: "猫咪.png", size_bytes: 6 };
  const saved: ThemeOverrides[] = [];
  const make = t.mock.method(URL, "createObjectURL", () => "blob:theme/owned");
  const revoke = t.mock.method(URL, "revokeObjectURL", (_url: string) => {});
  const api = t.mock.fn(async () => new Response(new Blob(["bitmap"], { type: "image/png" })));
  const page = mount(t, { uploads: [item], overrides: { tide: { assets: { avatar: item.ref } } }, assetApi: api, save: async value => { saved.push(value); },
    uploadsApi: async () => Response.json({ items: [], overrides: {} }) });
  await act(async () => {});
  const choose = (selector: string) => act(() => {
    const select = page.get<HTMLSelectElement>(selector);
    select.value = item.ref;
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  choose('select[aria-label="助手头像"]');
  choose('select[aria-label="从已有图片选壁纸"]');
  assert.equal(api.mock.callCount(), 1);
  assert.equal(make.mock.callCount(), 1);
  assert.match(page.style()!, /--neko-wp-image: url\("blob:theme\/owned"\)/);
  await act(async () => page.button("保存并应用主题").click());
  assert.equal(saved[0].tide.assets?.avatar, item.ref);
  assert.equal(saved[0].tide.wallpaper?.light.image, item.ref);
  assert.equal(saved[0].tide.wallpaper?.dark.image, item.ref);
  assert.doesNotMatch(JSON.stringify(saved), /blob:/);
  await act(async () => page.get('button[aria-label="删除 猫咪.png"]').click());
  assert.deepEqual(revoke.mock.calls.map(call => call.arguments), [["blob:theme/owned"]]);
  assert.doesNotMatch(page.style()!, /--neko-wp-image/);
});
