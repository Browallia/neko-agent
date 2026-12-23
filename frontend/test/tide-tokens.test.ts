import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

function luminance(hex: string) {
  const linear = hex.slice(1).match(/../g)!.map(part => {
    const c = parseInt(part, 16) / 255;
    return c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4;
  });
  return linear[0] * .2126 + linear[1] * .7152 + linear[2] * .0722;
}

const css = readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8");
for (const theme of ["light", "dark"]) {
  test(`${theme}: workbench ink and button labels meet WCAG AA`, t => {
    const palette = css.split(`[data-theme="${theme}"]`)[1].split("}")[0];
    const values = new Map(Array.from(palette.matchAll(/--([\w-]+):\s*(#[0-9a-f]{6}|#[0-9a-f]{3});/gi),
      ([, key, hex]) => [key, luminance(hex.length === 4 ? hex.replace(/[a-f0-9]/gi, "$&$&") : hex)]));
    let min = Infinity;
    let pairs = 0;
    function check(fg: string, bg: string) {
      const a = values.get(fg)! + .05, b = values.get(bg)! + .05;
      const ratio = Math.max(a / b, b / a);
      assert.ok(ratio >= 4.5, `${fg} on ${bg}: ${ratio}`);
      min = Math.min(min, ratio);
      pairs++;
    }
    for (const bg of ["bg-canvas", "bg-surface", "bg-sidebar", "bg-user-bubble", "bg-hover", "bg-active"]) {
      for (const fg of ["text-primary", "text-secondary", "text-tertiary", "text-body", "accent-primary", "status-warn", "status-danger"]) check(fg, bg);
    }
    for (const bg of ["accent-button", "accent-hover"]) check("on-accent", bg);
    check("text-placeholder", "bg-surface");
    t.diagnostic(`${pairs} pairs; min ${min.toFixed(2)}:1`);
  });
}
