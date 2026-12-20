import assert from "node:assert/strict";
import test from "node:test";
import { isCompactBriefingCard } from "../src/lib/briefing-ui.ts";

test("rhythm, echo, and lint use compact briefing cards", () => {
  for (const kind of ["rhythm", "echo", "lint"] as const) {
    assert.equal(isCompactBriefingCard({ kind, text: "" }), true);
  }
  assert.equal(isCompactBriefingCard({ kind: "proposal", text: "" }), false);
});
