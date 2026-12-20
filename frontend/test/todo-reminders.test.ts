import test from "node:test";
import assert from "node:assert/strict";
import { todoReminderLabel } from "../src/lib/todo-reminders.ts";

test("todo reminder badge displays the stored local date and minute", () => {
  assert.equal(todoReminderLabel("2026-12-19T14:00:00"), "提醒 12-19 14:00");
});
