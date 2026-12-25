import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import ts from "typescript";
import type { MorningBriefing } from "../src/lib/chat-types.ts";

const window = new Window({ url: "http://localhost/" });
Object.assign(globalThis, {
  window,
  document: window.document,
  localStorage: window.localStorage,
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

const { SkillsManager } = await import("../src/components/skills.tsx");
const { MorningBriefingCard } = await import("../src/components/morning-briefing-card.tsx");
const { BriefingHistoryPanel, shiftIsoDate, shiftIsoWeek } = await import(
  "../src/components/briefing-history-panel.tsx"
);
const { PluginConfigPage } = await import("../src/components/plugin-config-page.tsx");
const { BriefingPluginSections } = await import(
  "../src/components/briefing-plugin-sections.tsx"
);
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

test("SkillsManager renders plugin badge, read-only preview, toggle and clone button", async (t) => {
  const { container, render } = mount(t);
  const toggled: Array<[string, boolean]> = [];
  const cloned: string[] = [];

  const pluginSkill = {
    slug: "neko-demo:daily-coach",
    local_slug: "daily-coach",
    title: "每日分析助手",
    trigger: "用户询问每日状态总结",
    executor: "main",
    updated_at: "2026-12-20T08:00:00Z",
    source: "plugin" as const,
    read_only: true,
    source_plugin_id: "neko-demo",
    source_plugin_name: "Demo 插件",
    enabled: true,
    overridden_by_user: false,
  };

  render(
    createElement(SkillsManager, {
      skills: [pluginSkill],
      onLoadDetail: async () => ({
        ...pluginSkill,
        content: "1. 检查数据源\n2. 生成洞察",
      }),
      onSave: async () => ({ ...pluginSkill, content: "" }),
      onDelete: async () => {},
      onTogglePluginSkill: async (slug, enabled) => {
        toggled.push([slug, enabled]);
        return { ...pluginSkill, enabled, content: "1. 检查数据源\n2. 生成洞察" };
      },
      onClonePluginSkill: async (slug) => {
        cloned.push(slug);
        return {
          ...pluginSkill,
          slug: "daily-coach",
          source: "user",
          read_only: false,
          content: "1. 检查数据源\n2. 生成洞察",
        };
      },
    }),
  );

  // Plugin badge is shown
  assert.match(container.textContent || "", /Demo 插件/);

  // Toggle switch triggers onTogglePluginSkill
  const checkbox = container.querySelector<HTMLInputElement>(
    'input[type="checkbox"]',
  );
  assert.ok(checkbox);
  await act(async () => {
    checkbox.click();
  });
  assert.deepEqual(toggled, [["neko-demo:daily-coach", false]]);

  // Expand to verify read-only preview and clone button (no save/delete form)
  const headBtn = container.querySelector<HTMLButtonElement>(".skill-item-head");
  assert.ok(headBtn);
  await act(async () => {
    headBtn.click();
  });
  assert.match(container.textContent || "", /插件内置 Skill（只读）/);
  assert.match(container.textContent || "", /检查数据源/);
  assert.equal(container.querySelector("textarea"), null);

  const cloneBtn = container.querySelector<HTMLButtonElement>(".skill-clone-btn");
  assert.ok(cloneBtn);
  await act(async () => {
    cloneBtn.click();
  });
  assert.deepEqual(cloned, ["neko-demo:daily-coach"]);
});

test("skill executor choices show readable labels and save the same executor keys", async (t) => {
  const { container, render } = mount(t);
  const skill = { slug: "local-coach", title: "每日分析助手", trigger: "分析报告",
    executor: "custom-model", content: "检查数据源", updated_at: "2026-12-20T08:00:00Z" };
  const saved: string[] = [];
  render(createElement(SkillsManager, {
    skills: [skill], onLoadDetail: async () => skill, onDelete: async () => {},
    onSave: async (_slug, payload) => { saved.push(payload.executor); return { ...skill, ...payload }; },
  }));
  await act(async () => container.querySelector<HTMLButtonElement>(".skill-item-head")!.click());
  const select = container.querySelector<HTMLSelectElement>(".skill-field select")!;
  assert.equal(select.value, "");
  assert.equal(Array.from(select.options).find(option => option.value === "auto")?.textContent, "智能自动");
  assert.equal(container.querySelector<HTMLInputElement>('input[placeholder="填写你要使用的来源标识"]')?.value, "custom-model");
  act(() => {
    select.value = "auto";
    select.dispatchEvent(new window.Event("change", { bubbles: true }));
  });
  assert.equal(container.querySelector('input[placeholder="填写你要使用的来源标识"]'), null);
  await act(async () => container.querySelector("form")!.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  assert.deepEqual(saved, ["auto"]);
});

test("MorningBriefingCard renders generic plugin_sections with metrics, badge, summary, alerts and weekly header", (t) => {
  const { container, render } = mount(t);
  const prompts: string[] = [];
  const briefing: MorningBriefing = {
    date: "2026-12-20",
    period_type: "weekly",
    period_key: "2026-W51",
    start_date: "2026-12-14",
    end_date: "2026-12-20",
    headline: "12 轮对话 · 完成 5 项待办",
    sections: [
      {
        kind: "plugin_sections",
        items: [
          {
            plugin_id: "neko-demo",
            section_id: "weekly_review",
            title: "每周插件概览",
            subtitle: "2026-12-14 ~ 2026-12-20",
            badge: { label: "状态良好", tone: "ok" },
            summary: "本周核心目标达成率 95%。",
            metrics: [
              { label: "完成率", value: "95%", delta: "+5%", tone: "ok" },
              { label: "波动", value: "低", tone: "neutral" },
            ],
            alerts: [{ tone: "warn", text: "周四有一项延迟同步" }],
            ask_prompt: "帮我解读本周插件汇总",
          },
        ],
      },
    ],
  };

  render(
    createElement(MorningBriefingCard, {
      briefing,
      scheduledAt: "08:30",
      editSchedule: () => {},
      finishTodo: async () => true,
      openSpace: () => {},
      openEcho: () => {},
      openDreaming: () => {},
      openProposals: () => {},
      askPrompt: (p) => prompts.push(p),
    }),
  );

  const text = container.textContent || "";
  assert.match(text, /每周报告 · 2026-W51/);
  assert.match(text, /每周插件概览/);
  assert.match(text, /状态良好/);
  assert.match(text, /95%/);
  assert.match(text, /周四有一项延迟同步/);

  const askBtn = container.querySelector<HTMLButtonElement>(".briefing-plugin-action");
  assert.ok(askBtn);
  act(() => {
    askBtn.click();
  });
  assert.deepEqual(prompts, ["帮我解读本周插件汇总"]);
});

test("BriefingHistoryPanel switches historical dates and daily/weekly tabs", async (t) => {
  assert.equal(shiftIsoDate("2026-12-20", -1), "2026-12-19");
  assert.equal(shiftIsoWeek("2026-W51", -1), "2026-W50");

  const { container, render } = mount(t);
  const fetched: string[] = [];
  const posted: Array<[string, Record<string, unknown>]> = [];

  render(
    createElement(BriefingHistoryPanel, {
      todayIso: "2026-12-20",
      fetchJson: async (path: string) => {
        fetched.push(path);
        if (path.startsWith("briefing/calendar")) {
          return {
            month: "2026-12",
            today: "2026-12-20",
            dates: ["2026-12-20", "2026-12-19"],
            days: [
              { date: "2026-12-20", has_snapshot: true, has_plugin: true, has_dream: false },
              { date: "2026-12-19", has_snapshot: true, has_plugin: true, has_dream: false },
            ],
            weeks: ["2026-W50"],
          };
        }
        if (path.startsWith("briefing/weekly")) {
          return {
            period_key: "2026-W50",
            week: "2026-W50",
            start_date: "2026-12-07",
            end_date: "2026-12-13",
            has_snapshot: true,
            available_weeks: ["2026-W50"],
            briefing: { title: "每周报告 · 2026-W50", headline: "周报摘要测试" },
            plugin_sections: [
              {
                plugin_id: "neko-demo",
                section_id: "w50",
                title: "周度插件卡片",
                summary: "第 50 周表现稳定",
              },
            ],
          };
        }
        return {
          date: path.includes("2026-12-19") ? "2026-12-19" : "2026-12-20",
          morning_briefing: {
            date: path.includes("2026-12-19") ? "2026-12-19" : "2026-12-20",
            title: "每日简报",
            headline: path.includes("2026-12-19") ? "昨日历史快照" : "今日早报",
          },
          plugin_sections: [],
        };
      },
      postJson: async (path, body) => {
        posted.push([path, body]);
        return { ok: true };
      },
    }),
  );

  await act(async () => {
    await new Promise((r) => setTimeout(r, 10));
  });
  assert.ok(fetched.some((p) => p === "briefing?date=2026-12-20"));

  // Navigate to previous day
  const prevBtn = container.querySelector<HTMLButtonElement>('button[aria-label="前一天"]');
  assert.ok(prevBtn);
  await act(async () => {
    prevBtn.click();
    await new Promise((r) => setTimeout(r, 10));
  });
  assert.ok(fetched.some((p) => p === "briefing?date=2026-12-19"));
  assert.match(container.textContent || "", /昨日历史快照/);

  // Switch to weekly tab
  const tabs = Array.from(container.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
  assert.equal(tabs.length, 2);
  await act(async () => {
    tabs[1].click();
    await new Promise((r) => setTimeout(r, 10));
  });
  assert.ok(fetched.some((p) => p.startsWith("briefing/weekly")));
  assert.match(container.textContent || "", /周度插件卡片/);

  // Trigger refresh
  const refreshBtn = container.querySelector<HTMLButtonElement>(".briefing-refresh-btn");
  assert.ok(refreshBtn);
  await act(async () => {
    refreshBtn.click();
    await new Promise((r) => setTimeout(r, 10));
  });
  assert.equal(posted.length, 1);
  assert.equal(posted[0][0], "briefing/refresh");
});

test("PluginConfigPage exposes briefing/skills/views display preferences and compact briefing rendering", async (t) => {
  const { container, render } = mount(t);
  const prefUpdates: unknown[] = [];
  const skillToggles: Array<[string, boolean]> = [];

  const plugin = {
    manifest: {
      id: "neko-demo",
      name: "Demo 插件",
      version: "1.0.0",
      description: "测试插件",
      permissions: [],
      capabilities: ["briefing", "skills"],
      briefing: {
        daily: { enabled_by_default: true, title: "昨日总结" },
        weekly: { enabled_by_default: true, title: "每周总结" },
      },
      bundled_skills: [{ slug: "coach", path: "skills/coach.md", priority: 50 }],
      config_schema: { properties: {}, required: [] },
    },
    config: {},
    host_preferences: {
      briefing: {
        daily_enabled: true,
        weekly_enabled: true,
        density: "detailed" as const,
        show_metrics: true,
        show_highlights: true,
        show_alerts: true,
        show_sparkline: true,
      },
      views: {
        quick_entry_enabled: true,
        default_renderer: "auto" as const,
      },
    },
    bundled_skills: [
      {
        slug: "neko-demo:coach",
        local_slug: "coach",
        title: "插件分析助手",
        trigger: "询问插件数据时",
        executor: "main",
        priority: 50,
        enabled: true,
        active: true,
        overridden_by_user: false,
      },
    ],
    enabled: true,
    status: "active" as const,
    trust_level: "local" as const,
    requires_trust: false,
    fingerprint: "a".repeat(64),
    update_source: null,
    status_panel: null,
    actions: {},
    actions_without_config: [],
    missing: [],
  };

  render(
    createElement(PluginConfigPage, {
      plugin,
      api: async () => new Response("{}"),
      busy: false,
      leave: () => {},
      toggle: () => {},
      initiallyOpenDocs: false,
      patch: { config: {}, clear_secrets: [] },
      setPatch: () => {},
      reset: () => {},
      formVersion: 0,
      save: async () => {},
      savePreferences: async (p) => {
        prefUpdates.push(p);
      },
      toggleBundledSkill: async (slug, enabled) => {
        skillToggles.push([slug, enabled]);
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

  const text = container.textContent || "";
  assert.match(text, /展示与能力偏好/);
  assert.match(text, /参与每日简报（昨日总结）/);
  assert.match(text, /参与每周报告/);
  assert.match(text, /内置 Skill/);
  assert.doesNotMatch(text, /插件看板偏好|未声明看板视图/);

  // Click compact density radio
  const radios = Array.from(container.querySelectorAll<HTMLInputElement>('input[type="radio"]'));
  assert.ok(radios.length >= 2);
  await act(async () => {
    radios[0].click();
  });
  assert.deepEqual(prefUpdates[0], { briefing: { density: "compact" } });

  // Toggle bundled skill checkbox
  const skillCheckbox = container.querySelector<HTMLInputElement>(
    'input[aria-label="启用内置 Skill 插件分析助手"]',
  );
  assert.ok(skillCheckbox);
  await act(async () => {
    skillCheckbox.click();
  });
  assert.deepEqual(skillToggles, [["neko-demo:coach", false]]);

  // Verify BriefingPluginSections hides metrics when density === "compact"
  render(
    createElement(BriefingPluginSections, {
      items: [
        {
          plugin_id: "neko-demo",
          section_id: "s1",
          title: "紧凑卡片",
          summary: "核心摘要保留",
          metrics: [{ label: "隐藏指标", value: "99%" }],
          alerts: [{ tone: "warn", text: "提醒保留" }],
          display: { density: "compact", show_metrics: true, show_alerts: true },
        },
      ],
    }),
  );
  const compactText = container.textContent || "";
  assert.match(compactText, /核心摘要保留/);
  assert.match(compactText, /提醒保留/);
  assert.doesNotMatch(compactText, /隐藏指标/);
});

test("plugin charts respect presentation preferences, reject invalid samples and keep separate gradient ids", t => {
  const { container, render } = mount(t);
  const base = { plugin_id: "health", title: "睡眠", summary: "保留摘要" };
  const trend = { label: "完成率", unit: "%", values: [50, 50, 50] };
  render(createElement(BriefingPluginSections, { endDate: "2026-01-02", items: [
    { ...base, section_id: "compact", display: { density: "compact" }, sparkline: trend },
    { ...base, section_id: "off", display: { show_sparkline: false }, sparkline: trend },
    { ...base, section_id: "short", sparkline: { values: [1] } },
    { ...base, section_id: "invalid", sparkline: { values: [6, NaN, Infinity] } },
    { ...base, section_id: "constant", sparkline: trend },
    { ...base, section_id: "throughput", sparkline: { label: "处理速度", unit: "件/日", values: Array(7).fill(7.9999) } },
  ] }));
  assert.equal(container.querySelectorAll(".briefing-plugin-summary").length, 6);
  const charts = container.querySelectorAll(".briefing-trend");
  assert.equal(charts.length, 2);
  assert.notEqual(charts[0].querySelector("[id]")!.id, charts[1].querySelector("[id]")!.id);
  assert.match(charts[0].textContent!, /平均 50 %/);
  assert.match(charts[1].textContent!, /平均 8 件\/日/);
  assert.match(charts[1].querySelector("svg")!.getAttribute("aria-label")!, /2025-12-27/);
  assert.doesNotMatch(container.innerHTML, /NaN|Infinity/);
});


test("briefing sections use declared icons and render values without inferring a plugin domain", t => {
  const { container, render } = mount(t);
  render(createElement(BriefingPluginSections, { items: [
    { plugin_id: "demo", plugin_name: "项目工作台", section_id: "activity", title: "今日动态", icon: "activity",
      metrics: [{ label: "单位原样显示", value: "7时42分 · 38%" }], sparkline: { values: [1, 2], unit: "项" } },
    { plugin_id: "legacy-health", section_id: "sleep", title: "睡眠", icon: "constructor" },
  ] }));
  const [declared, unknown] = container.querySelectorAll("article");
  assert.ok(declared.querySelector(".lucide-activity"));
  assert.match(declared.textContent!, /项目工作台/);
  assert.match(declared.textContent!, /变化趋势平均 1.5 项/);
  assert.equal(declared.querySelector(".briefing-plugin-metric-value")?.textContent, "7时42分 · 38%");
  assert.equal(declared.querySelector(".briefing-plugin-metric-value small"), null);
  assert.ok(unknown.querySelector(".lucide-puzzle"));
  assert.equal(unknown.querySelector(".briefing-trend"), null);
});
