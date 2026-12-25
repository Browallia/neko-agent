import assert from "node:assert/strict";
import test from "node:test";
import { areaKeys, clean, currentPreset, editTexture, fitTexture, presets, texturePreview, type Textures } from "../src/lib/theme-textures.ts";
import { safeCompiledCss } from "../src/lib/theme-runtime.ts";

test("presets fit each area and defaults remove only that area's override", () => {
  const glass = presets[1];
  for (const area of areaKeys) {
    const fit = fitTexture(area, glass.value);
    assert.equal(currentPreset(area, fit), glass);
    assert.equal(fit.blur, area === "canvas" ? 0 : 10);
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
