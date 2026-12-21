import assert from "node:assert/strict";
import { test } from "node:test";
import { buildDrift, refreshProtected, requestBuildRefresh } from "../src/lib/update-client.ts";

test("build changes across API or SSE and clears when the browser build is served again", () => {
  assert.equal(buildDrift("0.9.0+old", undefined), "");
  assert.equal(buildDrift("0.9.0+old", "0.9.0+old"), "");
  assert.equal(buildDrift("0.9.0+old", "0.9.0+new"), "0.9.0+new");
});

test("text, attachments, quotes and open dialogs each protect the current page", () => {
  assert.equal(refreshProtected("", 0, false, false), false);
  assert.equal(refreshProtected("draft", 0, false, false), true);
  assert.equal(refreshProtected("", 1, false, false), true);
  assert.equal(refreshProtected("", 0, true, false), true);
  assert.equal(refreshProtected("", 0, false, true), true);
});

test("a protected page refreshes only after the user explicitly confirms", () => {
  let reloads = 0;
  const reload = () => { reloads += 1; };
  requestBuildRefresh(true, () => false, reload);
  assert.equal(reloads, 0);
  requestBuildRefresh(true, () => true, reload);
  assert.equal(reloads, 1);
  requestBuildRefresh(false, () => { throw Error("unexpected confirmation"); }, reload);
  assert.equal(reloads, 2);
});
