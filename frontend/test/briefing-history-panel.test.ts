import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "./briefing-plugin-sections" || specifier === "./briefing-loose-ends") {
      return nextResolve(specifier + ".tsx", context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { BriefingHistoryPanel } = await import("../src/components/briefing-history-panel.tsx");
loader.deregister();

const today = "2026-12-21";
const calendarPath = "briefing/calendar?month=2026-12";
const dailyPath = (date = today) => "briefing?date=" + date;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function health(title: string) {
  return [{ plugin_id: "health", section_id: "recovery", title }];
}

function daily(date = today, title = "每日健康与恢复总结") {
  return { date, plugin_sections: health(title) };
}

function weekly(period_key: string) {
  return {
    period_key,
    start_date: "2026-12-14",
    end_date: "2026-12-20",
    plugin_sections: health(period_key + " 健康报告"),
  };
}

function calendar(month = "2026-12", dates = [today]) {
  return { month, dates, days: [] };
}

function mount(t: Parameters<Parameters<typeof test>[1]>[0], postJson = async (_path: string, _body: Record<string, unknown>) => {}) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const requests: (ReturnType<typeof deferred<unknown>> & { path: string; signal?: AbortSignal })[] = [];
  function render(initial?: { date: string; week?: string }) {
    act(() => root.render(createElement(BriefingHistoryPanel, {
      todayIso: today, initial,
      postJson,
      fetchJson: (path, signal) => {
        const request = { path, signal, ...deferred<unknown>() };
        requests.push(request);
        return request.promise;
      },
    })));
  }
  const click = (label: string) => act(() => {
    const button = [...container.querySelectorAll("button")].find((item) =>
      item.getAttribute("aria-label") === label || item.textContent === label,
    );
    assert.ok(button, label);
    button.click();
  });
  return { container, requests, render, click };
}

test("changing the parent's fetchJson reference leaves in-flight and loaded briefing data alone", async (t) => {
  const { container, requests, render, click } = mount(t);
  render();
  for (let i = 0; i < 5; i++) render();
  assert.deepEqual(requests.map(({ path }) => path), [dailyPath(), calendarPath]);
  await act(async () => {
    requests[0].resolve(daily());
    requests[1].resolve(calendar());
  });
  const card = container.querySelector(".briefing-plugin-card");
  assert.ok(card);
  for (let i = 0; i < 5; i++) render();
  assert.equal(requests.length, 2);
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  click("前一天");
  assert.deepEqual(requests.slice(2).map(({ path }) => path), [dailyPath("2026-12-20")]);
});

test("manual refresh preserves the health card through POST and subsequent GETs", async (t) => {
  const post = deferred<void>();
  const refreshCalls: unknown[] = [];
  const { container, requests, render, click } = mount(t, (path, body) => {
    refreshCalls.push({ path, body });
    return post.promise;
  });
  render();
  await act(async () => {
    requests[0].resolve(daily());
    requests[1].resolve(calendar());
  });
  const card = container.querySelector(".briefing-plugin-card");
  assert.ok(card);
  click("补刷新");
  assert.deepEqual(refreshCalls, [{ path: "briefing/refresh", body: { period_type: "daily", period_key: today } }]);
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  await act(async () => post.resolve());
  assert.deepEqual(requests.slice(2).map(({ path }) => path), [dailyPath(), calendarPath]);
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  assert.equal(container.querySelector(".briefing-history-body")?.getAttribute("aria-busy"), "true");
  await act(async () => {
    requests[2].resolve(daily(today, "已更新健康报告"));
    requests[3].resolve(calendar());
  });
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  assert.match(card.textContent, /已更新健康报告/);
  assert.equal(container.querySelector(".briefing-history-body")?.getAttribute("aria-busy"), "false");
});

test("out-of-order daily responses cannot replace the latest selected date or end its loading state", async (t) => {
  const { container, requests, render, click } = mount(t);
  render();
  await act(async () => requests[0].resolve(daily()));
  const card = container.querySelector(".briefing-plugin-card");
  assert.ok(card);
  click("前一天");
  click("前一天");
  click("前一天");
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  assert.match(container.querySelector(".briefing-history-headline")!.textContent, /2026-12-21/);
  assert.deepEqual(requests.slice(2).map(({ path }) => path), [
    dailyPath("2026-12-20"), dailyPath("2026-12-19"), dailyPath("2026-12-18"),
  ]);
  assert.equal(requests[2].signal?.aborted, true);
  assert.equal(requests[3].signal?.aborted, true);
  await act(async () => requests[3].reject(new Error("过期请求失败")));
  assert.equal(container.querySelector("[role=alert]"), null);
  assert.equal(container.querySelector(".briefing-history-body")?.getAttribute("aria-busy"), "true");
  await act(async () => requests[4].resolve(daily("2026-12-18", "最新健康报告")));
  await act(async () => requests[2].resolve(daily("2026-12-20", "过期健康报告")));
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  assert.match(container.querySelector(".briefing-history-headline")!.textContent, /2026-12-18/);
  assert.match(card.textContent, /最新健康报告/);
});

test("an older month's calendar cannot overwrite the current calendar", async (t) => {
  const { container, requests, render, click } = mount(t);
  render();
  await act(async () => requests[1].resolve(calendar("2026-12", ["2026-12-01"])));
  click("12-01");
  click("前一天");
  click("后一天");
  assert.deepEqual(requests.slice(2).map(({ path }) => path), [
    dailyPath("2026-12-01"),
    dailyPath("2026-11-30"), "briefing/calendar?month=2026-11",
    dailyPath("2026-12-01"), calendarPath,
  ]);
  await act(async () => requests[6].resolve(calendar("2026-12", ["2026-12-02"])));
  await act(async () => requests[4].resolve(calendar("2026-11", ["2026-11-30"])));
  assert.equal(requests[4].signal?.aborted, true);
  assert.equal(container.querySelector(".briefing-calendar-strip")?.textContent, "12-02");
});

test("a stale weekly response cannot replace a newer report or reload when the default week resolves", async (t) => {
  const { container, requests, render, click } = mount(t);
  render();
  click("每周报告");
  assert.equal(requests[0].signal?.aborted, true);
  assert.equal(requests[2].path, "briefing/weekly");
  await act(async () => requests[2].resolve(weekly("2026-W51")));
  assert.equal(requests.length, 3);
  const card = container.querySelector(".briefing-plugin-card");
  assert.ok(card);
  click("上一周");
  click("上一周");
  assert.deepEqual(requests.slice(3).map(({ path }) => path), [
    "briefing/weekly?week=2026-W50", "briefing/weekly?week=2026-W49",
  ]);
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
  await act(async () => requests[4].resolve(weekly("2026-W49")));
  await act(async () => requests[3].resolve(weekly("2026-W50")));
  assert.equal(requests[3].signal?.aborted, true);
  assert.match(card.textContent, /2026-W49/);
});

test("refreshing the default weekly report reloads the same week", async (t) => {
  const { container, requests, render, click } = mount(t, async (_path, body) => {
    assert.deepEqual(body, { period_type: "weekly", period_key: "2026-W51" });
  });
  render();
  click("每周报告");
  await act(async () => requests[2].resolve(weekly("2026-W51")));
  const card = container.querySelector(".briefing-plugin-card");
  assert.ok(card);
  await act(async () => click("补刷新"));
  assert.deepEqual(requests.slice(3).map(({ path }) => path), ["briefing/weekly?week=2026-W51"]);
  assert.equal(container.querySelector(".briefing-plugin-card"), card);
});

test("a manual refresh that finishes after navigation cannot fetch or overwrite the old date", async (t) => {
  const post = deferred<void>();
  const { container, requests, render, click } = mount(t, () => post.promise);
  render();
  await act(async () => requests[0].resolve(daily()));
  click("补刷新");
  click("前一天");
  await act(async () => requests[2].resolve(daily("2026-12-20")));
  await act(async () => post.resolve());
  assert.deepEqual(requests.map(({ path }) => path), [dailyPath(), calendarPath, dailyPath("2026-12-20")]);
  assert.match(container.querySelector(".briefing-history-headline")!.textContent, /2026-12-20/);
});

test("host header and footer styles match only dialog titles and the workspace composer", () => {
  const styles = readFileSync(new URL("../src/styles/style.css", import.meta.url), "utf8");
  assert.doesNotMatch(styles, /\bdialog\s+header\b|(?:^|[,{}])\s*footer\s*(?=[,{])/m);
  assert.match(styles, /dialog\s*>\s*header\s*\{[^}]*position:\s*sticky/);
  assert.match(styles, /main\s*>\s*section,\s*\.workspace\s*>\s*footer\s*\{/);
  assert.match(styles, /\.workspace\s*>\s*footer\s*\{[^}]*padding:\s*8px 0 var\(--bottom\)/);
});

test("external history links switch periods without resetting local navigation on rerender", (t) => {
  const { render, requests, click } = mount(t);
  render();
  render({ date: today, week: "2026-W49" });
  assert.equal(requests[0].signal?.aborted, true);
  assert.equal(requests.at(-1)?.path, "briefing/weekly?week=2026-W49");
  click("上一周");
  render({ date: today, week: "2026-W49" });
  assert.equal(requests.at(-1)?.path, "briefing/weekly?week=2026-W48");
  render({ date: "2026-12-10" });
  assert.equal(requests.at(-2)?.path, dailyPath("2026-12-10"));
});
