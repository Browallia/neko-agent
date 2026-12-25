import assert from "node:assert/strict";
import test from "node:test";
import type { StackedBarsData, StackedBarsTone } from "../src/lib/chat-types.ts";
import {
  stackedBarAverage, stackedBarDay, stackedBarPage, stackedBarParts, stackedBarScale, stackedBarTone,
} from "../src/lib/stacked-bars.ts";

const chart: StackedBarsData = {
  series: [{ key: "a", label: "A" }, { key: "b", label: "B", tone_slot: "warm", optional: true }],
  items: Array.from({ length: 7 }, (_, i) => ({
    date: `2026-12-${19 + i}`, total: i + 1, segments: { a: i + 1, b: .5 },
  })),
  show_average: true,
};

test("uses ISO calendar dates, including a leap day, independently of local time", () => {
  assert.deepEqual(stackedBarDay({ date: "2024-02-29", total: 1, segments: {} }), {
    title: "2024-02-29 周四", weekday: "四", monthDay: "02-29", day: "29",
  });
  assert.equal(stackedBarDay({ label: "设计组", total: 1, segments: {} }).title, "设计组");
});

test("fills the latest page and keeps the correct neighboring record across page boundaries", () => {
  assert.deepEqual(stackedBarPage(31, 6, 30), { start: 25, end: 31 });
  assert.deepEqual(stackedBarPage(31, 6, 24), { start: 19, end: 25 });
  assert.deepEqual(stackedBarPage(31, 6, 0), { start: 0, end: 1 });
  assert.deepEqual(stackedBarPage(7, 10, 6), { start: 0, end: 7 });
});

test("computes the average from all published totals, not visible stacks or pages", () => {
  assert.deepEqual(stackedBarAverage(chart), { value: 4, label: "7 日均值" });
  assert.deepEqual(stackedBarAverage({ ...chart, items: [...chart.items.slice(0, 6), { ...chart.items[6], date: "2026-12-28" }] }),
    { value: 4, label: "均值" });
  assert.deepEqual(stackedBarAverage({ ...chart, average: { value: 6 } }), { value: 6 });
  assert.equal(stackedBarAverage({ ...chart, show_average: false }), undefined);
});

test("keeps legend order and tone safety while excluding only the optional series", () => {
  const item = chart.items[0];
  assert.deepEqual(stackedBarParts(chart, item).map(({ key, tone, value }) => [key, tone, value]),
    [["a", "deep", 1], ["b", "warm", .5]]);
  assert.deepEqual(stackedBarParts(chart, item, "b").map(({ value }) => value), [1]);
  assert.equal(stackedBarTone("url(/invalid)" as StackedBarsTone, 2), "accent");
});

test("chart scale leaves headroom for labels and handles zero, small and large values", () => {
  assert.deepEqual(stackedBarScale(8.1).ticks, [0, 2.5, 5, 7.5]);
  for (const value of [0, .01, 8.1, 6e12]) {
    const { max, ticks } = stackedBarScale(value);
    assert.ok(max > value);
    assert.ok(ticks.every(tick => Number.isFinite(tick) && tick <= max));
  }
});
