import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import type { PluginViewBlock, PluginViewCardData } from "../src/lib/chat-types.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  localStorage: window.localStorage,
  MutationObserver: window.MutationObserver,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      specifier.startsWith(".") &&
      context.parentURL?.includes("/src/") &&
      !/\.[a-z]+$/.test(specifier)
    ) {
      for (const extension of [".ts", ".tsx"]) {
        const candidate = specifier + extension;
        if (existsSync(new URL(candidate, context.parentURL))) {
          return nextResolve(candidate, context);
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
    if (!url.endsWith(".tsx")) {
      return nextLoad(url, context);
    }
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: {
          module: ts.ModuleKind.ESNext,
          jsx: ts.JsxEmit.ReactJSX,
        },
      }).outputText,
      shortCircuit: true,
    };
  },
});

const { PluginViewCard, SANDBOX_CSP, buildSandboxedSrcDoc } = await import(
  "../src/components/plugin-view-card.tsx"
);
const { PluginConfigPage } = await import("../src/components/plugin-config-page.tsx");
const { DreamReportView } = await import("../src/components/dream-report.tsx");
loader.deregister();

function mount(t: Parameters<Parameters<typeof test>[1]>[0]) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return {
    container,
    render: (element: ReturnType<typeof createElement>) =>
      act(() => root.render(element)),
  };
}

test("PluginViewCard Mode A renders all 6 declarative blocks and supports refresh", async (t) => {
  const { container, render } = mount(t);
  let refreshCount = 0;

  const card: PluginViewCardData = {
    plugin_id: "neko-metrics",
    plugin_name: "指标插件",
    view_id: "overview",
    title: "通用概览看板",
    subtitle: "6 种声明式积木测试",
    mode: "declarative",
    status: "ok",
    live_render: true,
    rendered: true,
    as_of: "2026-12-20T09:00:00",
    spec: {
      disclaimer: "仅供一般参考",
      blocks: [
        {
          type: "kpi_grid",
          title: "核心 KPI",
          columns: 2,
          items: [
            { label: "完成率", value: "94", unit: "%", delta: "+3%", tone: "ok", sparkline: [88, 90, 91, 94] },
            { label: "均值", value: "7.5", unit: "h", delta: "-0.2", tone: "warn" },
          ],
        },
        {
          type: "bar_line_chart",
          title: "双系列趋势",
          labels: ["周一", "周二", "周三"],
          unit: "分",
          reference_band: { min: 70, max: 90, label: "基线带" },
          series: [
            { name: "得分", kind: "line", values: [72, 85, 91], tone: "ok" },
            { name: "负荷", kind: "bar", values: [40, 55, 62], tone: "info" },
          ],
        },
        {
          type: "stacked_bar",
          title: "构成占比",
          unit: "%",
          segments: [
            { label: "核心", value: 55, tone: "ok" },
            { label: "辅助", value: 30, tone: "info" },
            { label: "其他", value: 15, tone: "warn" },
          ],
        },
        {
          type: "heatmap_calendar",
          title: "打卡矩阵",
          cells: [
            { date: "2026-12-18", value: 2, level: 1 },
            { date: "2026-12-19", value: 8, level: 4, note: "达标" },
          ],
        },
        {
          type: "alert_list",
          title: "异常提醒",
          items: [
            { tone: "warn", title: "轻度偏离", text: "近期波动高于基线", suggestion: "适当调整节奏" },
          ],
        },
        {
          type: "data_table",
          title: "明细记录",
          columns: [
            { key: "date", label: "日期" },
            { key: "score", label: "评分", align: "right" },
          ],
          rows: [
            { date: "2026-12-19", score: "91" },
            { date: "2026-12-20", score: "94" },
          ],
        },
      ],
    },
  };

  render(
    createElement(PluginViewCard, {
      card,
      renderView: async () => {
        refreshCount += 1;
        return { ...card, subtitle: `已刷新 #${refreshCount}` };
      },
    }),
  );

  for (const kind of [
    "kpi_grid",
    "bar_line_chart",
    "stacked_bar",
    "heatmap_calendar",
    "alert_list",
    "data_table",
  ]) {
    assert.ok(
      container.querySelector(`[data-block-type="${kind}"]`),
      `expected block ${kind} to render`,
    );
  }
  const text = container.textContent || "";
  assert.match(text, /完成率/);
  assert.match(text, /94/);
  assert.match(text, /轻度偏离/);
  assert.match(text, /2026-12-19/);
  assert.match(text, /仅供一般参考/);

  const refreshBtn = container.querySelector<HTMLButtonElement>('button[aria-label="刷新 通用概览看板"]');
  assert.ok(refreshBtn);
  await act(async () => {
    refreshBtn.click();
    await new Promise((r) => setTimeout(r, 10));
  });
  assert.equal(refreshCount, 1);
  assert.match(container.textContent || "", /已刷新 #1/);
});

type TrendBlock = Extract<PluginViewBlock, { type: "bar_line_chart" }>;

function trendCard(block: TrendBlock): PluginViewCardData {
  return {
    plugin_id: "trend-test",
    view_id: "trend",
    title: "趋势",
    mode: "declarative",
    status: "ok",
    live_render: true,
    rendered: true,
    spec: { blocks: [block] },
  };
}

test("bar_line_chart scales bars and curves independently and keeps axis labels out of the plot", (t) => {
  const { container, render } = mount(t);
  const block: TrendBlock = {
    type: "bar_line_chart",
    labels: ["2026-12-18", "2026-12-19", "2026-12-20"],
    reference_band: { min: 56, max: 67, label: "参考范围" },
    series: [
      { name: "睡眠", kind: "bar", values: [6.9, 10.2, 8], unit: "h" },
      { name: "HRV", kind: "line", values: [54, 71, 62], unit: "ms" },
    ],
  };
  render(createElement(PluginViewCard, { card: trendCard(block) }));

  const axisTicks = (side: string) =>
    Array.from(container.querySelectorAll(`.pvc-chart-axis[data-axis="${side}"] text`));
  assert.deepEqual(axisTicks("left").map((node) => node.textContent), ["0", "4", "8", "12"]);
  assert.deepEqual(axisTicks("right").map((node) => node.textContent), ["50", "60", "70", "80"]);
  assert.equal(container.querySelector('.pvc-chart-units [data-axis="left"]')?.textContent, "h");
  assert.equal(container.querySelector('.pvc-chart-units [data-axis="right"]')?.textContent, "ms");

  const leftZero = axisTicks("left")[0];
  const leftZeroX = Number(leftZero.getAttribute("x"));
  const baseline = Number(leftZero.getAttribute("y"));
  const bar = container.querySelector(".pvc-chart-bar");
  assert.ok(bar);
  const path = bar.getAttribute("d") ?? "";
  const barCoordinates = /^M([\d.]+),([\d.]+) V[\d.]+ Q[\d.]+,([\d.]+)/.exec(path);
  assert.ok(barCoordinates, path);
  assert.ok(Number(barCoordinates[1]) > leftZeroX);
  assert.equal(Number(barCoordinates[2]), baseline);
  const barTop = Number(barCoordinates[3]);
  const plotTop = Number(axisTicks("left").at(-1)?.getAttribute("y"));
  assert.ok(Math.abs((baseline - barTop) / (baseline - plotTop) - 6.9 / 12) < 0.001);
  const markerYs = Array.from(container.querySelectorAll(".pvc-chart-node"), (marker) => Number(marker.getAttribute("cy")));
  assert.ok(Math.max(...markerYs) - Math.min(...markerYs) > (baseline - plotTop) / 2);
  assert.ok(container.querySelector(".pvc-chart-band"));
  assert.deepEqual(Array.from(container.querySelectorAll(".pvc-chart-value"), (node) => node.textContent), ["6.9", "10.2", "8"]);

  render(createElement(PluginViewCard, { card: trendCard({
    ...block,
    series: [block.series[0], { ...block.series[1], values: [5400, 7100, 6200] }],
    reference_band: undefined,
  }) }));
  const scaledBar = container.querySelector(".pvc-chart-bar")?.getAttribute("d") ?? "";
  const scaledCoordinates = /^M([\d.]+),([\d.]+) V[\d.]+ Q[\d.]+,([\d.]+)/.exec(scaledBar);
  assert.deepEqual(scaledCoordinates?.slice(2), barCoordinates.slice(2));
  assert.notDeepEqual(axisTicks("right").map((tick) => tick.textContent), ["50", "60", "70", "80"]);
});

test("bar_line_chart uses one left axis for bar-only and continuous-only charts", (t) => {
  const { container, render } = mount(t);
  for (const kind of ["bar", "line", "area", undefined] as const) {
    render(createElement(PluginViewCard, { card: trendCard({
      type: "bar_line_chart",
      labels: ["周一", "周二", "周三"],
      unit: "分",
      series: [{ name: "指标", kind, values: [21, null, 22] }],
    }) }));
    assert.equal(container.querySelectorAll(".pvc-chart-axis").length, 1);
    assert.equal(container.querySelector(".pvc-chart-units")?.textContent, "分");
    const first = Number(container.querySelector(".pvc-chart-axis text")?.textContent);
    assert.equal(first === 0, kind === "bar");
    if (kind !== "bar") {
      assert.equal(container.querySelectorAll(".pvc-chart-node").length, 2);
      assert.equal(container.querySelectorAll(".pvc-chart-line").length, 0);
    }
  }
});

test("bar_line_chart shares a date tooltip across pointer, selection and keyboard interactions", (t) => {
  const { container, render } = mount(t);
  const labels = Array.from({ length: 11 }, (_, i) => `12/${i + 1}`);
  render(createElement(PluginViewCard, { card: trendCard({
    type: "bar_line_chart",
    labels,
    series: [
      { name: "成交量", kind: "bar", values: labels.map((_, i) => 5000 + i), unit: "股" },
      { name: "股价", kind: "line", values: labels.map((_, i) => i === 2 ? null : 32.5 + i), unit: "元" },
    ],
  }) }));

  const targets = container.querySelectorAll<HTMLButtonElement>(".pvc-chart-target");
  const tooltip = () => container.querySelector('[role="tooltip"]');
  const visibleValues = () => container.querySelectorAll(".pvc-chart-value");
  const enter = (index: number) => targets[index].dispatchEvent(new window.PointerEvent("pointerover", { bubbles: true }));
  const leave = (index: number) => targets[index].dispatchEvent(new window.PointerEvent("pointerout", { bubbles: true }));
  assert.equal(tooltip(), null);
  assert.equal(visibleValues().length, 0);
  act(() => { enter(1); });
  assert.equal(tooltip()?.querySelector("strong")?.textContent, labels[1]);
  assert.deepEqual(Array.from(tooltip()!.querySelectorAll("b"), (node) => node.textContent), ["5001 股", "33.5 元"]);
  assert.equal(container.querySelectorAll('.pvc-chart-bar[data-active="true"]').length, 1);
  assert.equal(visibleValues().length, 1);

  act(() => { targets[1].click(); });
  act(() => { leave(1); });
  assert.equal(targets[1].getAttribute("aria-pressed"), "true");
  assert.equal(tooltip()?.querySelector("strong")?.textContent, labels[1]);
  act(() => { targets[1].click(); });
  assert.equal(tooltip(), null);

  act(() => { targets[1].focus(); });
  act(() => { targets[1].dispatchEvent(new window.KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
  assert.equal(window.document.activeElement, targets[2]);
  assert.equal(tooltip()?.querySelector("strong")?.textContent, labels[2]);
  assert.match(tooltip()?.textContent ?? "", /股价—/);
  act(() => { targets[2].dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  assert.equal(tooltip(), null);
});

test("PluginViewCard Mode B sandbox_html enforces sandbox='allow-scripts' without allow-same-origin and offline CSP", async (t) => {
  const { container, render } = mount(t);

  const card: PluginViewCardData = {
    plugin_id: "neko-metrics",
    plugin_name: "指标插件",
    view_id: "custom_canvas",
    title: "沙箱自定义看板",
    mode: "sandbox_html",
    status: "ok",
    live_render: true,
    rendered: true,
    html: '<div class="neko-kpi"><svg viewBox="0 0 40 10"><rect width="30" height="8"/></svg></div>',
    height_hint: 280,
    max_height: 600,
  };

  render(createElement(PluginViewCard, { card }));

  const iframe = container.querySelector<HTMLIFrameElement>("iframe.pvc-sandbox-frame");
  assert.ok(iframe, "sandbox iframe should render");
  const sandboxAttr = iframe.getAttribute("sandbox") || "";
  assert.equal(sandboxAttr, "allow-scripts");
  assert.ok(!sandboxAttr.includes("allow-same-origin"), "allow-same-origin must never be set");
  assert.ok(!sandboxAttr.includes("allow-top-navigation"));
  assert.ok(!sandboxAttr.includes("allow-popups"));

  const srcdoc = iframe.getAttribute("srcdoc") || "";
  assert.ok(srcdoc.includes(SANDBOX_CSP));
  assert.ok(srcdoc.includes("default-src 'none'"));
  assert.ok(srcdoc.includes("connect-src 'none'"));
  assert.ok(srcdoc.includes("--neko-bg"));

  // Defense-in-depth: buildSandboxedSrcDoc strips residual <meta> tags from fragment
  window.document.documentElement.style.setProperty("--bg-canvas", "#1c1816");
  const tokenValue = '"</script><p id=unexpected>"';
  window.document.documentElement.style.setProperty("--font-sandbox", tokenValue);
  t.after(() => {
    window.document.documentElement.style.removeProperty("--bg-canvas");
    window.document.documentElement.style.removeProperty("--font-sandbox");
  });
  const built = buildSandboxedSrcDoc(
    '<meta http-equiv="refresh" content="0;url=https://evil.example"><p>safe</p>',
    "dark",
    "tok-1",
  );
  assert.ok(!built.includes("evil.example"));
  assert.ok(built.includes('data-theme="dark"'));
  assert.ok(built.includes('"--neko-bg":"#1c1816"'));
  assert.ok(built.includes('\\u003c/script>\\u003cp id=unexpected>'));
  assert.ok(!built.includes(tokenValue));
});

test("PluginViewCard live_render=false renders placeholder and expands on click via renderView", async (t) => {
  const { container, render } = mount(t);
  let called = 0;

  const deferredCard: PluginViewCardData = {
    plugin_id: "neko-metrics",
    plugin_name: "指标插件",
    view_id: "overview",
    title: "延迟展开看板",
    mode: "declarative",
    live_render: false,
    rendered: false,
    fallback_markdown: "轻量化摘要文本",
    params: { days: 7 },
  };

  render(
    createElement(PluginViewCard, {
      card: deferredCard,
      renderView: async (pid, vid, params) => {
        called += 1;
        assert.equal(pid, "neko-metrics");
        assert.equal(vid, "overview");
        assert.deepEqual(params, { days: 7 });
        return {
          ...deferredCard,
          rendered: true,
          live_render: true,
          spec: {
            blocks: [
              {
                type: "kpi_grid",
                items: [{ label: "实时值", value: "100", tone: "ok" }],
              },
            ],
          },
        };
      },
    }),
  );

  // Initially deferred placeholder is shown and KPI block is not rendered yet
  assert.ok(container.querySelector('[data-deferred="true"]'));
  assert.equal(container.querySelector('[data-block-type="kpi_grid"]'), null);
  assert.match(container.textContent || "", /轻量化摘要文本/);
  assert.match(container.textContent || "", /展开查看/);

  const expandBtn = container.querySelector<HTMLButtonElement>(".pvc-deferred button");
  assert.ok(expandBtn);
  await act(async () => {
    expandBtn.click();
    await new Promise((r) => setTimeout(r, 15));
  });

  assert.equal(called, 1);
  assert.equal(container.querySelector('[data-deferred="true"]'), null);
  assert.ok(container.querySelector('[data-block-type="kpi_grid"]'));
  assert.match(container.textContent || "", /实时值/);
});

test("PluginConfigPage renders per-view switches and live preview calling /views/{id}/render", async (t) => {
  const { container, render } = mount(t);
  const prefPatches: unknown[] = [];
  const renderCalls: string[] = [];

  const plugin = {
    manifest: {
      id: "neko-board",
      name: "看板插件",
      version: "1.0.0",
      description: "支持多视图预览",
      permissions: [],
      capabilities: ["views"],
      views: [
        { id: "v_kpi", title: "指标概览", description: "核心卡片", mode: "declarative" as const, quick_entry: true, default_live_render: true },
        { id: "v_html", title: "自定义图", description: "沙箱视图", mode: "sandbox_html" as const, quick_entry: false, default_live_render: false },
      ],
      config_schema: { properties: {}, required: [] },
    },
    config: {},
    host_preferences: {
      briefing: {
        daily_enabled: false,
        weekly_enabled: false,
        density: "detailed" as const,
        show_metrics: true,
        show_highlights: true,
        show_alerts: true,
        show_sparkline: true,
      },
      views: {
        quick_entry_enabled: true,
        default_renderer: "auto" as const,
        items: {
          v_kpi: { enabled: true, live_render: true, quick_entry: true },
          v_html: { enabled: true, live_render: false, quick_entry: false },
        },
      },
    },
    views: [
      {
        id: "v_kpi",
        title: "指标概览",
        description: "核心卡片",
        mode: "declarative" as const,
        quick_entry: true,
        quick_entry_label: "指标概览",
        default_live_render: true,
        enabled: true,
        live_render: true,
        quick_entry_pref: true,
        quick_entry_active: true,
        ready: true,
      },
      {
        id: "v_html",
        title: "自定义图",
        description: "沙箱视图",
        mode: "sandbox_html" as const,
        quick_entry: false,
        quick_entry_label: "自定义图",
        default_live_render: false,
        enabled: true,
        live_render: false,
        quick_entry_pref: false,
        quick_entry_active: false,
        ready: true,
      },
    ],
    enabled: true,
    status: "active" as const,
    trust_level: "local" as const,
    requires_trust: false,
    fingerprint: "b".repeat(64),
    update_source: null,
    status_panel: null,
    actions: {},
    actions_without_config: [],
    missing: [],
  };

  await act(async () => {
    render(
      createElement(PluginConfigPage, {
        plugin,
        api: async (path: string) => {
          renderCalls.push(path);
          return new Response(
            JSON.stringify({
              view: {
                plugin_id: "neko-board",
                plugin_name: "看板插件",
                view_id: "v_kpi",
                title: "指标概览",
                mode: "declarative",
                status: "ok",
                live_render: true,
                rendered: true,
                spec: {
                  blocks: [
                    { type: "kpi_grid", items: [{ label: "预览指标", value: "42", tone: "ok" }] },
                  ],
                },
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        },
        busy: false,
        leave: () => {},
        toggle: () => {},
        initiallyOpenDocs: false,
        patch: { config: {}, clear_secrets: [] },
        setPatch: () => {},
        reset: () => {},
        formVersion: 0,
        save: async () => {},
        savePreferences: async (patch) => {
          prefPatches.push(patch);
        },
        primary: null,
        secondary: null,
        feedback: null,
        blockedAction: false,
        canAct: () => false,
        runAction: () => {},
        source: "本地",
        update: () => {},
        uninstall: () => {},
      }),
    );
    await new Promise((r) => setTimeout(r, 20));
  });

  // Auto-preview called /views/v_kpi/render and rendered live KPI
  assert.ok(renderCalls.includes("plugins/neko-board/views/v_kpi/render"));
  assert.match(container.textContent || "", /预览指标/);
  assert.match(container.textContent || "", /42/);

  // Toggle live_render for v_kpi
  const liveCheckbox = container.querySelector<HTMLInputElement>('input[aria-label="默认直接显示 指标概览"]');
  assert.ok(liveCheckbox);
  await act(async () => {
    liveCheckbox.click();
  });
  assert.deepEqual(prefPatches[0], { views: { items: { v_kpi: { live_render: false } } } });

  // Toggle quick_entry for v_html
  const quickCheckbox = container.querySelector<HTMLInputElement>('input[aria-label="Dreaming 快捷入口 自定义图"]');
  assert.ok(quickCheckbox);
  await act(async () => {
    quickCheckbox.click();
  });
  assert.deepEqual(prefPatches[1], { views: { items: { v_html: { quick_entry: true } } } });
});

test("digest-only plugin preferences reflect manifest defaults and PATCH canonical digest preferences", async (t) => {
  const { container, render } = mount(t);
  const patches: unknown[] = [];
  const apiCalls: string[] = [];
  const api = async (path: string) => {
    apiCalls.push(path);
    return Response.json({ kind: "cloud" });
  };
  const plugin = {
    manifest: { id: "demo", name: "示例", version: "2.0.0", description: "", permissions: [], capabilities: ["digest"],
      digest: { scopes: { daily: { enabled_by_default: true }, dreaming: { enabled_by_default: false, sensitivity: "sensitive" as const } } } },
    config: {}, enabled: true, status: "active" as const, trust_level: "local" as const, requires_trust: false,
    fingerprint: "sample", update_source: null, status_panel: null, actions: {}, actions_without_config: [], missing: [],
  };
  const briefing = { daily_enabled: true, weekly_enabled: false, density: "detailed" as const,
    show_metrics: true, show_highlights: true, show_alerts: true, show_sparkline: true };
  const props = {
    api, busy: false, leave() {}, toggle() {}, initiallyOpenDocs: false, patch: { config: {}, clear_secrets: [] },
    setPatch() {}, reset() {}, formVersion: 0, save: async () => {}, savePreferences: async (patch: unknown) => { patches.push(patch); },
    primary: null, secondary: null, feedback: null, blockedAction: false, canAct: () => false, runAction() {},
    source: "本地", update() {}, uninstall() {},
  };
  await act(async () => { render(createElement(PluginConfigPage, { ...props, plugin })); });
  assert.deepEqual(apiCalls, ["plugins/dreaming-route"]);
  assert.match(container.textContent, /数据隐私级别：\s*敏感 · 默认关闭/);
  assert.match(container.textContent, /Dreaming 使用：云端/);
  assert.match(container.textContent, /没设置 Dreaming 模型时，会跳过敏感记录/);
  assert.match(container.textContent, /若使用云端模型，报告会注明跳过了哪些来源/);
  assert.match(container.textContent, /参与每日简报/);
  const participation = () => container.querySelector<HTMLInputElement>('input[aria-label="参与 Dreaming 夜间复盘"]')!;
  const cloud = () => container.querySelector<HTMLInputElement>('input[aria-label="允许云端模型处理敏感记录"]')!;
  assert.equal(participation().checked, false);
  assert.equal(cloud().disabled, true);
  await act(async () => { participation().click(); });
  assert.deepEqual(patches, [{ digest: { dreaming_enabled: true } }]);
  const saved = { ...plugin, host_preferences: { briefing, digest: { ...briefing, dreaming_enabled: true, allow_cloud_dreaming: false },
    views: { quick_entry_enabled: true, default_renderer: "auto" as const } } };
  render(createElement(PluginConfigPage, { ...props, plugin: saved }));
  assert.equal(participation().checked, true);
  assert.equal(cloud().disabled, false);
  assert.equal(cloud().checked, false);
  await act(async () => { cloud().click(); });
  assert.deepEqual(patches[1], { digest: { allow_cloud_dreaming: true } });
  saved.host_preferences.digest.allow_cloud_dreaming = true;
  render(createElement(PluginConfigPage, { ...props, plugin: saved }));
  assert.equal(cloud().checked, true);
  assert.match(container.textContent, /没设置 Dreaming 模型时，会跳过敏感记录/);
  assert.match(container.textContent, /敏感记录也可能发给云端模型/);
});

test("Dreaming renders verified source labels, collapsed raw facts and cloud skips only in all spaces", (t) => {
  const { container, render } = mount(t);
  const source = { plugin_id: "demo", plugin_name: "通用指标" };
  const report = {
    version: 2 as const, day: "2026-12-24", headline: "夜间报告", topics: [], todos: [], insights: [], proposals: [],
    stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 0 }, brief_note: "", conflicts_text: "",
    plugin_signals: [{ ...source, facts: [{ fact_id: "queue", domain: "ops", text: "队列积压 4 项", sensitivity: "normal" as const,
      kind: "alert" as const, tone: "warn" as const }] }],
    cross_domain_notes: [{ text: "积压与排期同时出现", evidence: [{ source: "plugin_fact" as const, plugin_id: "demo", fact_id: "queue", quote: "积压 4 项" }] }],
    plugin_signal_meta: { cloud_skipped: [{ ...source, plugin_name: "敏感来源" }] },
  };
  const props = {
    entries: [{ day: report.day, memory: "导出包含积压 4 项", report }], select() {}, clearSpace() {}, expanded: true,
    toggleExpanded() {}, locate() {}, enter() {}, toggle: async () => true, todoStates: new Map(),
    resolveProposal: async () => true, resolving: null, updateTopic: async () => true, dismissTopicAction: async () => true,
  };
  render(createElement(DreamReportView, { ...props, space: "" }));
  assert.match(container.querySelector(".dream-cross-note")?.textContent ?? "", /积压与排期同时出现/);
  assert.equal(container.querySelector(".dream-evidence li")?.getAttribute("title"), "积压 4 项");
  const disclosure = container.querySelector(".dream-plugin-signals");
  assert.ok(disclosure);
  assert.equal(disclosure.hasAttribute("open"), false);
  assert.match(disclosure.textContent ?? "", /队列积压 4 项/);
  assert.match(container.querySelector(".dream-evidence")?.textContent ?? "", /积压 4 项/);
  assert.equal(container.querySelector(".dream-evidence code, .dream-plugin-signals code"), null);
  const privacy = disclosure.nextElementSibling;
  assert.ok(privacy?.matches(".dream-privacy-note"));
  assert.equal(privacy.closest("details"), null);
  assert.equal(privacy.textContent, "为保护隐私，云端整理已跳过这些来源：敏感来源。");
  assert.ok(container.querySelector("a[download]"));
  render(createElement(DreamReportView, { ...props, space: "work" }));
  assert.equal(container.querySelector(".dream-cross-domain"), null);
  assert.equal(container.querySelector("a[download]"), null);
  assert.doesNotMatch(container.textContent ?? "", /积压|敏感来源/);

  const skippedOnly = { ...report, plugin_signals: undefined, cross_domain_notes: undefined };
  render(createElement(DreamReportView, { ...props, space: "", entries: [{ day: report.day, memory: "", report: skippedOnly }] }));
  assert.equal(container.querySelector(".dream-plugin-signals"), null);
  assert.equal(container.querySelector(".dream-privacy-note")?.textContent, "为保护隐私，云端整理已跳过这些来源：敏感来源。");
});
