import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { parse } from "postcss";
import { act, createElement, useState, type ComponentProps } from "react";
import ts from "typescript";
import type { Api, Plugin } from "../src/components/plugins.tsx";
import type { ThemeOverrides, ThemePalette, ThemeUpload } from "../src/lib/theme-runtime.ts";
import { presets } from "../src/lib/theme-textures.ts";
import { defaultWallpaper } from "../src/lib/theme-wallpaper.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(window, { confirm: () => false });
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
  save = async () => {}, assetApi = api, uploadsApi = api, uploads = [], setDirty = () => {} }: { overrides?: ThemeOverrides; hasPackage?: boolean; api?: Api;
    assetApi?: Api; uploadsApi?: Api; uploads?: ThemeUpload[]; setDirty?: (dirty: boolean) => void;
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
      leave() {}, toggle() {}, useTheme() {}, restoreTheme() {}, setDirty, update() {}, uninstall() {}, reload() {},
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
    const preset = "对话气泡 {\n  border: 1px solid #599c8a33;\n}";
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

const item = { ref: "user/usr_12345678901234567890abcd.png", id: "usr_12345678901234567890abcd.png", name: "猫咪.png", size_bytes: 6 };

for (const compare of [false, true]) {
  test(`mini preview injects package → texture → handwritten CSS ${compare ? "with" : "without"} wallpaper comparison`, async t => {
    const validate = validationClock(t);
    const part = '[data-neko-part="bubble-assistant"]';
    const selector = `[data-neko-theme-preview] ${part}:not([data-neko-protected], [data-neko-protected] *)`;
    const style = (radius: number) => `@layer neko.theme {\n${selector} { border-radius: ${radius}px; }\n}`;
    const wallpaper = defaultWallpaper();
    if (compare) wallpaper.light.image = item.ref;
    const page = mount(t, {
      hasPackage: true, uploads: compare ? [item] : [],
      overrides: { tide: { wallpaper, textures: { bubbles: presets[1].value },
        custom_css: `${part} { border-radius: 20px; }` } },
      api: async () => success({ package_preview: style(8), hand_preview: style(20) }),
      assetApi: async () => new Response(new Blob(["bitmap"], { type: "image/png" })),
    });
    await validate();
    const stages = [...page.container.querySelectorAll(".theme-preview-stage")];
    assert.equal(stages.length, compare ? 2 : 1);
    const css = parse(page.style()!);
    for (const stage of stages) {
      const scope = `[data-theme-preview="${stage.getAttribute("data-theme-preview")}"][data-resolved-theme="${stage.getAttribute("data-resolved-theme")}"]`;
      const radii: string[] = [];
      css.walkRules(rule => {
        if (rule.selector !== selector && !(rule.selector.includes(scope) && rule.selector.includes(part))) return;
        rule.walkDecls("border-radius", declaration => {
          assert.ok(rule.parent?.type === "atrule" && rule.parent.name === "layer" && rule.parent.params === "neko.theme");
          radii.push(declaration.value);
        });
      });
      // Same layered order as saved CSS in test_personal_styles_preview_save_reload_and_reset.
      assert.deepEqual(radii, ["8px", "16px", "20px"]);
    }
  });
}

function chooseImage(page: ReturnType<typeof mount>, label: string) {
  act(() => {
    const select = page.get<HTMLSelectElement>(`select[aria-label="${label}"]`);
    select.value = item.ref;
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
}

test("image references are saved as config deltas and the shared preview blob is released on removal", async t => {
  t.mock.method(window, "confirm", () => true);
  const saved: ThemeOverrides[] = [];
  const make = t.mock.method(URL, "createObjectURL", () => "blob:theme/owned");
  const revoke = t.mock.method(URL, "revokeObjectURL", (_url: string) => {});
  const api = t.mock.fn(async () => new Response(new Blob(["bitmap"], { type: "image/png" })));
  const page = mount(t, { uploads: [item], overrides: { tide: { assets: { avatar: item.ref } } }, assetApi: api, save: async value => { saved.push(value); },
    uploadsApi: async () => Response.json({ items: [], overrides: {} }) });
  await act(async () => {});
  chooseImage(page, "助手头像");
  chooseImage(page, "从已有图片选壁纸");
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

test("a transient thumbnail failure retries on library reopen, including an already selected image", async t => {
  let attempts = 0;
  const api = t.mock.fn(async () => ++attempts <= 2 ? new Response(null, { status: 503 }) :
    new Response(new Blob(["bitmap"], { type: "image/png" })));
  const page = mount(t, { uploads: [item], overrides: { tide: { assets: { avatar: item.ref } } }, assetApi: api });
  await act(async () => {});
  assert.equal(api.mock.callCount(), 1);
  assert.equal(page.container.querySelector(".theme-library-thumb img"), null);
  const library = page.get<HTMLDetailsElement>(".theme-upload-library");
  async function toggle(open: boolean) {
    await act(async () => {
      library.open = open;
      library.dispatchEvent(new window.Event("toggle"));
    });
  }
  await toggle(false);
  assert.equal(api.mock.callCount(), 2);
  await toggle(true);
  assert.equal(api.mock.callCount(), 3);
  assert.match(page.get<HTMLImageElement>(".theme-library-thumb img").src, /^blob:/);
});

for (const label of ["助手头像", "从已有图片选壁纸"]) {
  test(`deleting a draft-only ${label} restores a clean draft`, async t => {
    const confirm = t.mock.method(window, "confirm", () => true);
    let dirty = false;
    const page = mount(t, { uploads: [item], setDirty: value => { dirty = value; },
      assetApi: async () => new Response(null, { status: 503 }), uploadsApi: async () => Response.json({ items: [], overrides: {} }) });
    chooseImage(page, label);
    assert.equal(dirty, true);
    await act(async () => page.get('button[aria-label="删除 猫咪.png"]').click());
    assert.match(String(confirm.mock.calls[0].arguments[0]), /恢复默认/);
    assert.equal(dirty, false);
    assert.ok(page.button("使用主题"));
  });
}

test("unused image deletion can be cancelled before making a request", async t => {
  const confirm = t.mock.method(window, "confirm", () => false);
  const uploadsApi = t.mock.fn(async () => Response.json({}));
  const page = mount(t, { uploads: [item], uploadsApi, assetApi: async () => new Response(null, { status: 503 }) });
  await act(async () => page.get('button[aria-label="删除 猫咪.png"]').click());
  assert.deepEqual(confirm.mock.calls.map(call => call.arguments), [["删除「猫咪.png」？"]]);
  assert.equal(uploadsApi.mock.callCount(), 0);
  assert.ok(page.get('button[aria-label="删除 猫咪.png"]'));
});

test("removing a draft image preserves an existing illustration choice and other wallpaper edits", async t => {
  t.mock.method(window, "confirm", () => true);
  const saved: ThemeOverrides[] = [];
  let dirty = false;
  const page = mount(t, { overrides: { tide: { assets: { avatar: null } } }, uploads: [item],
    setDirty: value => { dirty = value; }, save: async overrides => { saved.push(overrides); },
    assetApi: async () => new Response(null, { status: 503 }), uploadsApi: async () => Response.json({ items: [], overrides: {} }) });
  chooseImage(page, "助手头像");
  chooseImage(page, "从已有图片选壁纸");
  page.click(page.button("完整居中"));
  await act(async () => page.get('button[aria-label="删除 猫咪.png"]').click());
  assert.equal(dirty, true);
  await act(async () => page.button("保存并应用主题").click());
  assert.deepEqual(saved[0].tide.assets, { avatar: null });
  assert.equal(saved[0].tide.wallpaper?.light.fit, "contain");
  assert.equal(saved[0].tide.wallpaper?.light.image, null);
});

test("selecting a failed image also retries while the library remains open", async t => {
  let attempts = 0;
  const api = t.mock.fn(async () => ++attempts === 1 ? new Response(null, { status: 503 }) :
    new Response(new Blob(["bitmap"], { type: "image/png" })));
  const page = mount(t, { uploads: [item], assetApi: api });
  await act(async () => {});
  assert.equal(api.mock.callCount(), 1);
  await act(async () => chooseImage(page, "助手头像"));
  assert.equal(api.mock.callCount(), 2);
  assert.match(page.get<HTMLImageElement>(".theme-slot-thumb[data-avatar] img").src, /^blob:/);
});

test("deleting a saved shared wallpaper confirms once before removing both references", async t => {
  const confirm = t.mock.method(window, "confirm", () => true);
  const defaults = defaultWallpaper();
  const wallpaper = { ...defaults, light: { ...defaults.light, image: item.ref }, dark: { ...defaults.dark, image: item.ref } };
  const uploadsApi = t.mock.fn(async (path: string) => path.endsWith("?force=1") ? Response.json({ items: [] }) :
    Response.json({ references: [{ places: ["wallpaper_light", "wallpaper_dark"] }] }, { status: 409 }));
  const page = mount(t, { overrides: { tide: { wallpaper } }, uploads: [item], uploadsApi,
    assetApi: async () => new Response(null, { status: 503 }) });
  await act(async () => page.get('button[aria-label="删除 猫咪.png"]').click());
  assert.equal(confirm.mock.callCount(), 1);
  assert.match(String(confirm.mock.calls[0].arguments[0]), /浅色壁纸、深色壁纸/);
  assert.equal(uploadsApi.mock.callCount(), 2);
  assert.match(uploadsApi.mock.calls[1].arguments[0], /\?force=1$/);
});

test("switching the four bubble finishes preserves both wallpaper previews and the saved image", async t => {
  const wallpaper = defaultWallpaper();
  wallpaper.light.image = item.ref;
  wallpaper.dark.image = item.ref;
  wallpaper.dark.veil = 35;
  wallpaper.surface_opacity = 98;
  const saved: ThemeOverrides[] = [];
  t.mock.method(URL, "createObjectURL", () => "blob:theme/combined");
  t.mock.method(URL, "revokeObjectURL", () => {});
  const page = mount(t, { uploads: [item], overrides: { tide: { wallpaper, tokens: { dark: { "--text-body": "#a0a0a0" } } } },
    assetApi: async () => new Response(new Blob(["bitmap"], { type: "image/png" })), save: async value => { saved.push(value); } });
  await act(async () => {});
  page.click(page.get(".texture-toggle"));
  for (const [label, expected] of [["毛玻璃磨砂", /blur\(14px\)/], ["柔和纸感", /linear-gradient/],
    ["轻盈浮雕", /0 8px 22px -5px/], ["清爽默认", null]] as const) {
    const button = [...page.container.querySelectorAll<HTMLButtonElement>(".texture-presets button")]
      .find(button => button.textContent?.startsWith(label));
    assert.ok(button);
    page.click(button);
    assert.equal(button.getAttribute("aria-pressed"), "true");
    const contrast = page.get(".theme-preview-contrast");
    if (label === "毛玻璃磨砂") assert.match(contrast.textContent!, /降低气泡透亮度/);
    else assert.equal(contrast.hasAttribute("data-warning"), false);
    const css = page.style()!;
    assert.equal((css.match(/--neko-wp-image: url\("blob:theme\/combined"\)/g) ?? []).length, 2);
    const bubbleRules = css.split("\n").filter(line => line.includes('[data-neko-part="bubble-assistant"]'));
    if (expected) assert.match(bubbleRules.join("\n"), expected);
    else assert.deepEqual(bubbleRules, []);
    await act(async () => page.button("保存并应用主题").click());
    assert.deepEqual(saved.at(-1)?.tide.wallpaper, wallpaper);
    assert.equal(!!saved.at(-1)?.tide.textures?.bubbles, !!expected);
  }
});
