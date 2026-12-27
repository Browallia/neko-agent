import assert from "node:assert/strict";
import { test } from "node:test";
import { checkPluginIds, isSourceFile } from "../scripts/check-plugin-ids.mjs";

test("plugin guard skips test and documentation files", () => {
  assert.ok(isSourceFile("frontend/src/plugin-card.tsx"));
  assert.ok(isSourceFile("frontend/src/plugins.mjs"));
  for (const file of ["tests/example.ts", "example.test.ts", "example.spec.tsx", "docs/example.ts", "README.md"]) {
    assert.equal(isSourceFile(`frontend/src/${file}`), false, file);
  }
});

test("plugin guard permits comments, generic prefixes and host-owned literals", () => {
  assert.deepEqual(checkPluginIds("frontend/src/lib/theme-runtime.ts", [
    '// "neko-plugin-comment"',
    '/** Example: "neko-plugin-documentation" */',
    'const view = <div>{/* "neko-plugin-jsx-comment" */}</div>;',
    'document.getElementById("neko-plugin-theme");',
    'const prefix = "neko-plugin-";',
    'const id = `neko-plugin-${slug}`;',
    'const family = `neko-plugin-family-${slug}`;',
  ].join("\n")), []);
});

test("plugin guard rejects literal IDs in code, routes and JSX attributes", () => {
  const path = "frontend/src/example.tsx";
  assert.deepEqual(checkPluginIds(path, [
    'const legacy = "neko-plugin-theme";',
    'const id = "neko-plugin-\\x61bc";',
    'const route = `/api/plugins/neko-plugin-weather/config`;',
    'const view = <div data-plugin-id="neko-plugin-music" />;',
    'const routeWithParam = `/api/plugins/neko-plugin-calendar/${action}`;',
  ].join("\n")), ["theme", "abc", "weather", "music", "calendar"].map(
    (name, i) => `${path}:${i + 1}: hardcoded external plugin ID "neko-plugin-${name}"`,
  ));
});
