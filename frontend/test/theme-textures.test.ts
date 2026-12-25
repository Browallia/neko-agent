import assert from "node:assert/strict";
import test from "node:test";
import { areaKeys, clean, currentPreset, editTexture, fitTexture, presets, texturePreview, type Textures } from "../src/lib/theme-textures.ts";
import { safeCompiledCss } from "../src/lib/theme-runtime.ts";

test("presets fit each area and defaults remove only that area's override", () => {
  const glass = presets[1];
  for (const area of areaKeys) {
    const fit = fitTexture(area, glass.value);
    assert.equal(currentPreset(area, fit), glass);
    assert.equal(fit.blur, area === "canvas" ? 0 : 14);
  }
  const original = { bubbles: glass.value, sidebar: presets[2].value };
  assert.deepEqual(editTexture(original, "bubbles", clean), { sidebar: presets[2].value });
  assert.ok(original.bubbles);
});

test("instant preview clamps tuning and never interprets free-form input", () => {
  const values = { bubbles: { ...clean, blur: 99, light: 25, shadow: 10, edge: '"} .unsafe { color:red' } } as Textures;
  const css = texturePreview(values, "R12");
  assert.ok(safeCompiledCss(css));
  assert.match(css, /data-neko-theme-preview.*data-theme-preview="R12"/);
  assert.match(css, /bubble-assistant/);
  assert.match(css, /bubble-user/);
  assert.match(css, /blur\(16px\)/);
  assert.match(css, /75%/);
  assert.doesNotMatch(css, /unsafe/);
  assert.equal(texturePreview(values, 'x"]{}'), "");
  assert.match(texturePreview({ canvas: presets[1].value }, "R12"), /shell/);
  assert.doesNotMatch(texturePreview({ canvas: presets[1].value }, "R12"), /backdrop-filter/);
});

test("the four shared finishes keep canvas and sidebar flat and separate shadow from text", () => {
  assert.deepEqual(presets.map(({ id, value }) => [id, value.blur, value.light, value.shadow, value.edge, value.paper]), [
    ["clean", 0, 0, 0, "off", false], ["glass", 14, 26, 6, "tide", false],
    ["paper", 0, 0, 2, "warm", true], ["relief", 0, 0, 12, "fine", false],
  ]);
  for (const preset of presets) {
    const all = Object.fromEntries(areaKeys.map(area => [area, fitTexture(area, preset.value)]));
    const css = texturePreview(all, "R12");
    if (preset.id === "clean") { assert.equal(css, ""); continue; }
    assert.ok(safeCompiledCss(css));
    assert.doesNotMatch(css, /--text-primary/);
    for (const mode of ["light", "dark"]) {
      for (const part of ["shell", "sidebar", "bubble-user", "bubble-assistant", "composer", "viz-card"]) {
        const rule = css.split("\n").find(line => line.startsWith("[data-neko-theme-preview]") &&
          line.includes(`data-resolved-theme="${mode}"]) [data-neko-part="${part}"`));
        assert.ok(rule, `${preset.id} ${mode} ${part}`);
        if (part === "shell" || part === "sidebar") {
          assert.doesNotMatch(rule, /box-shadow:|border:/);
          if (part === "sidebar") assert.match(rule, /border-right: 1px solid/);
          else assert.doesNotMatch(rule, /border-|backdrop-filter/);
        } else {
          const shadow = /box-shadow: (.*), inset 0 1px 0 [^;]+;/.exec(rule)?.[1];
          assert.ok(shadow);
          assert.equal(shadow.split(", ").every(layer => layer.includes("rgb(0 0 0 /")), mode === "dark");
          if (part === "composer" || part === "viz-card") {
            assert.match(rule, /border-color:/);
            assert.doesNotMatch(rule, /border:/);
          }
          if (part === "bubble-assistant") assert.match(rule, /padding: 14px 18px 13px; border-radius: 16px;/);
        }
      }
    }
    assert.match(css, /@media \(max-width: 767px\).*padding: 14px 12px 12px;/);
  }
});

test("old deltas remain editable without rounding to a new preset or altering other areas", () => {
  const old = { ...clean, blur: 10, light: 28, shadow: 7, edge: "tide" } as const;
  const saved = { bubbles: old, sidebar: old };
  assert.equal(currentPreset("bubbles", old), undefined);
  assert.deepEqual(fitTexture("bubbles", old), old);
  assert.match(texturePreview(saved, "R12"), /blur\(10px\)/);
  assert.deepEqual(editTexture(saved, "sidebar", presets[3].value), { ...saved, sidebar: presets[3].value });
});
