import { act, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { AttentionCards } from "../src/components/attention-cards";
import { BriefingLooseEnds } from "../src/components/briefing-loose-ends";
import { DoctorPanel } from "../src/components/doctor-panel";
import { MemorySetting } from "../src/components/memory-setting";
import { StackedBarsChart } from "../src/components/stacked-bars-chart";
import { SubtaskBoard } from "../src/components/subtask-board";
import type { Subtask } from "../src/components/subtasks";
import { WikiInspector } from "../src/components/wiki/wiki-inspector";
import type { WikiPage } from "../src/lib/wiki/wiki-types";
import { connectWorkbenchPort, createHostBridge, sandboxWorkbenchDocument } from "../src/plugin-views/host-bridge";
import { LanguagePicker } from "../src/components/language-picker";
import { BudgetSettings } from "../src/components/budget-settings";
import { WatchSchedulePanel } from "../src/components/watch-schedule-panel";
import { ApprovalCard } from "../src/components/approval-card";
import type { ApprovalItem } from "../src/lib/approval-types";
import { getLanguages, getLocale, languageKey, listenLanguages, resolveLocale, setLanguages, subscribeLanguage, tr } from "../src/i18n";
import { metric, readingSize } from "../src/i18n/format";
import { watchInstruction } from "../src/i18n/presets";

const zh = { ui_locale: "zh-CN", reply_language: "zh-CN" } as const;
const en = { ...zh, ui_locale: "en" } as const;
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
afterEach(async () => {
  await setLanguages(zh);
  localStorage.clear();
  vi.restoreAllMocks();
});

it("does not commit an outdated language import", async () => {
  await Promise.all([setLanguages(en), setLanguages(zh)]);
  expect(getLocale()).toBe("zh-CN");
  expect(document.documentElement.lang).toBe("zh-CN");
  expect(localStorage.getItem(languageKey)).toBe("zh-CN");
});

it("has unique, complete domains and matching placeholders, without translating interpolated content", async () => {
  const { default: english } = await import("../src/i18n/en");
  const chineseDomains = import.meta.glob<string[]>("../src/i18n/zh/**/*.ts", { eager: true, import: "default" });
  const englishDomains = import.meta.glob<Record<string, string>>("../src/i18n/en/**/*.ts", { eager: true, import: "default" });
  const counterpart = (path: string) => path.replace("/zh/", "/en/");
  expect(Object.keys(englishDomains).sort()).toEqual(Object.keys(chineseDomains).map(counterpart).sort());
  for (const [path, keys] of Object.entries(chineseDomains)) {
    expect(Object.keys(englishDomains[counterpart(path)]).sort(), path).toEqual([...keys].sort());
  }
  const keys = Object.values(chineseDomains).flat();
  expect(Object.keys(english).sort()).toEqual(keys.sort());
  const slots = (text: string) => text.match(/\{\d+\}/g)?.sort() ?? [];
  for (const [key, text] of Object.entries(english)) {
    expect(text.trim(), key).not.toBe("");
    expect(text, key).not.toMatch(/[（），。；：、]/);
    if (key.startsWith("{0}")) expect(text, key).toBe(text.trim());
    expect(slots(text), key).toEqual(slots(key));
  }
  await setLanguages(en);
  expect(tr("删除 {0}", "保存 {0} $&")).toBe("Delete 保存 {0} $&");
});

it("tracks browser and other tabs only as requested, and cleans up listeners", async () => {
  expect(resolveLocale("auto", ["fr", "zh-TW", "en"])).toBe("zh-CN");
  expect(resolveLocale("auto", ["es"])).toBe("zh-CN");
  const languages = vi.spyOn(navigator, "languages", "get").mockReturnValue(["fr", "en-GB"]);
  localStorage.setItem(languageKey, "auto");
  const sync = listenLanguages();
  try {
    await sync.ready;
    expect(getLocale()).toBe("en");
    languages.mockReturnValue(["zh-Hans"]);
    window.dispatchEvent(new Event("languagechange"));
    expect(getLocale()).toBe("zh-CN");
    localStorage.setItem(languageKey, "en");
    window.dispatchEvent(new StorageEvent("storage", { key: languageKey, newValue: "en" }));
    await vi.waitFor(() => expect(getLocale()).toBe("en"));
    window.dispatchEvent(new Event("languagechange"));
    expect(document.documentElement.lang).toBe("en");
  } finally { sync.dispose(); }
  localStorage.clear();
  window.dispatchEvent(new StorageEvent("storage"));
  expect(getLocale()).toBe("en");
});

it("uses compact technical units, full character counts and exact editable defaults", async () => {
  const original = watchInstruction();
  expect(metric(12400)).toBe("12.4K");
  expect(readingSize(12400, true)).toBe("约 1.2 万字");
  await setLanguages(en);
  const preset = watchInstruction(original);
  expect(preset).toMatch(/^Only alert/);
  expect(metric(1500000)).toBe("1.5M");
  expect(readingSize(12400, true)).toBe("12,400 characters");
  expect(readingSize(1)).toBe("1 character");
  await setLanguages(zh);
  expect(watchInstruction(preset)).toBe(original);
  expect(watchInstruction(preset + " ")).toBe(preset + " ");
  expect(watchInstruction("")).toBe("");
});

it("switches open settings, approvals and watches without replacing a draft or changing the reply preference", async () => {
  const save = vi.fn(async patch => setLanguages({ ...getLanguages(), ...patch }));
  const host = document.createElement("div");
  const root = createRoot(host);
  const approval = { status: "pending", category: "space_delete", action_summary: "我的空间", expires_at: "2100-01-01" } as ApprovalItem;
  function Panel() {
    useSyncExternalStore(subscribeLanguage, getLocale);
    return <><LanguagePicker save={save} />
      <ApprovalCard item={approval} onResolve={async () => {}} />
      <WatchSchedulePanel jobs={[]} loading={false} loadFailed={false} disabled={false} refresh={vi.fn()}
        save={vi.fn()} run={vi.fn()} toggle={vi.fn()} remove={vi.fn()} history={vi.fn()} /></>;
  }
  try {
    act(() => root.render(<Panel />));
    expect(host.textContent).toContain("批准一次");
    const start = Array.from(host.querySelectorAll("button")).find(b => b.textContent === "新建盯梢")!;
    act(() => start.click());
    const draft = host.querySelector(".watch-editor textarea") as HTMLTextAreaElement;
    expect(draft.value).toBe(watchInstruction());
    act(() => host.querySelector<HTMLElement>("#settings-languages > summary")!.click());
    await act(async () => { host.querySelector<HTMLButtonElement>('.language-picker button:has([lang="en"]:only-child)')!.click(); });
    expect(save).toHaveBeenCalledWith({ ui_locale: "en" });
    expect(getLanguages()).toEqual(en);
    expect(host.textContent).toContain("Allow once");
    expect(host.textContent).toContain("我的空间");
    expect(draft.value).toBe(watchInstruction());
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(draft, "my edits");
      draft.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(() => setLanguages(zh));
    expect(host.querySelector(".watch-editor textarea")).toBe(draft);
    expect(draft.value).toBe("my edits");
  } finally { act(() => root.unmount()); }
});

it("falls back to navigator.language in WebViews with an empty languages list", () => {
  vi.spyOn(navigator, "languages", "get").mockReturnValue([]);
  vi.spyOn(navigator, "language", "get").mockReturnValue("en-AU");
  expect(resolveLocale("auto")).toBe("en");
  expect(resolveLocale("auto", [])).toBe("zh-CN");
});

it.each([["2026-12-27", "日", "Sun"], ["2026-12-28", "一", "Mon"]])(
  "switches the axis, accessible name and open chart detail together for %s", async (date, zhDay, enDay) => {
    const host = document.createElement("div");
    const root = createRoot(host);
    const chart = { series: [], items: [{ date, total: 5, segments: {} }] };
    function Chart() {
      useSyncExternalStore(subscribeLanguage, getLocale);
      return <StackedBarsChart variant="briefing" chart={chart} />;
    }
    try {
      act(() => root.render(<Chart />));
      const bar = host.querySelector<HTMLButtonElement>(".sbc-column")!;
      act(() => bar.click());
      for (const [settings, day, colon] of [[zh, `周${zhDay}`, "："], [en, enDay, ": "], [zh, `周${zhDay}`, "："]] as const) {
        await act(() => setLanguages(settings));
        expect(bar.getAttribute("aria-label")).toBe(`${date} ${day}${colon}5`);
        expect(bar.querySelector(".sbc-date b")?.textContent).toBe(day);
        expect(host.querySelector(".sbc-detail time")?.textContent).toBe(`${date.slice(5)} ${day}`);
      }
    } finally { act(() => root.unmount()); }
  },
);

it("renders complete status counts, task groups, memory actions and Wiki empty states on a live switch", async () => {
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const api = vi.fn(async (path: string) => Response.json(path === "system/doctor" ? {
    human: ["system", "models"].map(id => ({ id, title: id, status: "error", message: "Check" })),
  } : { kind: path.split("/")[1], content: "draft", entries: [] }));
  const tasks = [{ id: 1, title: "Test", status: "running" },
    { id: 2, depends_on: [1], dependency_mode: "pipeline", status: "queued" }] as Subtask[];
  const page = { id: 1, title: "Page", entities: [] } as WikiPage;
  const noop = vi.fn();
  function Panel() {
    useSyncExternalStore(subscribeLanguage, getLocale);
    return <>
      <DoctorPanel api={api} onDismiss={noop} onAction={noop} />
      <SubtaskBoard tasks={tasks} filter="active" setFilter={noop} expansion={{}} setExpansion={noop} renderTask={() => null} />
      {(["profile", "behavior", "instructions"] as const).map(kind =>
        <MemorySetting key={kind} kind={kind} api={api} notify={noop} openConversation={noop} changed={noop} />)}
      <WikiInspector page={page} nodes={new Map()} edges={[]} toc={[]} issues={[]} active=""
        jump={noop} openPage={noop} openGraph={noop} openConversation={noop} />
    </>;
  }
  const texts = (selector: string) => Array.from(host.querySelectorAll(selector), node => node.textContent);
  try {
    await act(async () => root.render(<Panel />));
    act(() => host.querySelectorAll<HTMLButtonElement>(".memory-switch button:last-child").forEach(b => b.click()));
    expect(texts(".batch-doctor-summary .batch-lamp-label")).toEqual(["2 项需处理"]);
    expect(texts(".board-track-heading .track-meta > span:first-child")).toEqual(["0/2 已完成"]);
    expect(texts(".memory-setting .primary")).toEqual(["保存关于我", "保存回复风格与习惯", "保存模型分配偏好"]);
    await act(() => setLanguages(en));
    expect(texts(".batch-doctor-summary .batch-lamp-label")).toEqual(["Needs attention: 2"]);
    expect(texts(".board-track-heading .track-meta > span:first-child")).toEqual(["0/2 complete"]);
    expect(texts(".board-filters [aria-pressed=true]")).toEqual(["In progress"]);
    expect(texts(".memory-setting .primary")).toEqual(["Save About me", "Save Reply style & preferences", "Save Model preferences"]);
    expect(texts(".wiki-inspector-content [role=group] > small")).toEqual(["No outgoing links yet", "No incoming links yet"]);
    expect(api).toHaveBeenCalledTimes(4);
  } finally { act(() => root.unmount()); host.remove(); }
});

it("localizes punctuation and item counts without reformatting names", async () => {
  const host = document.createElement("div");
  const root = createRoot(host);
  const item = { id: 1, source_message_id: 2, title: "Title", quote: "Note", reason: "", status: "open",
    space_slug: null, space_name: null, created_at: "2026-12-27", todo_message_id: null } as const;
  try {
    await setLanguages(en);
    act(() => root.render(<>
      <AttentionCards cards={[{ title: "Test", summary: "", receipts: ["A", "B", "C"] }]} />
      <BriefingLooseEnds date={item.created_at} items={[item]} />
      <BriefingLooseEnds date={item.created_at} items={[item, { ...item, id: 2 }]} />
    </>));
    expect(host.querySelector("summary")?.textContent).toBe("View receipts (3)");
    expect(Array.from(host.querySelectorAll(".morning-loose-count"), n => n.textContent)).toEqual(["1 item", "2 items"]);
    expect(tr("已选 {0} / {1} 项", 1, 5)).toBe("1 of 5 selected");
    expect(tr("较早未处理 · {0} 项", 3)).toBe("Older requests: 3");
    const sources = ["甲、乙", "Work"].join(tr("、"));
    expect(tr("为保护隐私，云端整理已跳过这些来源：{0}。", sources)).toBe("For privacy, the cloud review skipped these sources: 甲、乙, Work.");
    expect(tr("Safari（Mac）")).toBe("Safari (Mac)");
    await setLanguages(zh);
    expect(tr("查看回执（{0}）", 3)).toBe("查看回执（3）");
    expect(tr("已选 {0} / {1} 项", 1, 5)).toBe("已选 1 / 5 项");
  } finally { act(() => root.unmount()); }
});

it("spaces update notices, privacy hints and image states by locale", async () => {
  const messages = () => [
    tr("本机已下载 {0}，当前运行 {1}。更新前会自动检查界面和所需组件，重启后生效。", "v2", "v1"),
    tr("本机已下载 {0}，当前运行 {1}。重启后生效。", "v2", "v1"),
    tr("更新已就绪，重启后生效。"),
    tr("刚刚已安排过重启，请等一分钟再试。"),
    tr("没设置 Dreaming 模型时，会跳过敏感记录。启用后，敏感记录也可能发给云端模型。"),
    tr("没设置 Dreaming 模型时，会跳过敏感记录。关闭后，仅本机模型可处理敏感记录。若使用云端模型，报告会注明跳过了哪些来源。"),
    tr("{0}（配图暂不可用）", tr("配图")),
    tr("{0}（正在加载）", "Diagram"),
  ];
  await setLanguages(zh);
  expect(messages()).toEqual([
    "本机已下载 v2，当前运行 v1。更新前会自动检查界面和所需组件，重启后生效。",
    "本机已下载 v2，当前运行 v1。重启后生效。",
    "更新已就绪，重启后生效。",
    "刚刚已安排过重启，请等一分钟再试。",
    "没设置 Dreaming 模型时，会跳过敏感记录。启用后，敏感记录也可能发给云端模型。",
    "没设置 Dreaming 模型时，会跳过敏感记录。关闭后，仅本机模型可处理敏感记录。若使用云端模型，报告会注明跳过了哪些来源。",
    "配图（配图暂不可用）",
    "Diagram（正在加载）",
  ]);
  await setLanguages(en);
  expect(messages()).toEqual([
    "Downloaded v2. Currently running v1. Neko checks required components before updating. Changes apply after restart.",
    "v2 is ready to use. Neko is running v1 until it restarts.",
    "The update is ready and will take effect after a restart.",
    "A restart was just scheduled. Wait a minute before trying again.",
    "Sensitive entries are skipped when no Dreaming model is set. Sensitive entries may be sent to the cloud.",
    "Sensitive entries are skipped when no Dreaming model is set. When off, only local models can process sensitive entries. Cloud reports list skipped sources.",
    "Illustration (image unavailable)",
    "Diagram (loading)",
  ]);
});

function workbench(signal: AbortSignal) {
  return createHostBridge({ pluginId: "sample", pluginName: "Sample", routeHash: "#sample", hash: "#sample",
    api: vi.fn(), subscribeEvents: () => () => {}, viewIds: [], signal,
    actions: { compose: vi.fn(), writeHash: vi.fn(), openHostRoute: vi.fn(), openView: vi.fn(), toast: vi.fn() } }).bridge;
}

it("never observes theme or locale for a pre-aborted workbench", async () => {
  const observe = vi.spyOn(window.MutationObserver.prototype, "observe");
  const listen = vi.spyOn(window, "addEventListener");
  const bridge = workbench(AbortSignal.abort());
  expect(observe).not.toHaveBeenCalled();
  expect(listen.mock.calls.some(([type]) => type === "resize")).toBe(false);
  await setLanguages(en);
  expect(bridge.locale.get()).toBe("zh-CN");
});

it("sends translated sandbox errors at boot and on each locale change until abort", async () => {
  const controller = new AbortController();
  const bridge = workbench(controller.signal);
  const postMessage = vi.fn();
  const port = { postMessage, close: vi.fn() } as unknown as MessagePort;
  try {
    connectWorkbenchPort(port, bridge, { js: "", css: "", routeHash: "#sample" }, controller.signal, vi.fn());
    expect(postMessage.mock.calls[0][0].messages.closed).toBe("工作台已关闭");
    await setLanguages(en);
    expect(postMessage.mock.lastCall![0]).toEqual({ type: "locale", value: "en", messages: {
      closed: "The workspace is closed", unavailable: "Workspace requests are unavailable",
      compose: "Start a draft from the workspace", invalidEntry: "Invalid workspace entry point",
    } });
    expect(() => sandboxWorkbenchDocument("bad", "bad", "https://localhost")).toThrow("Invalid workspace handshake parameters");
    expect(sandboxWorkbenchDocument("a".repeat(32), "b".repeat(32), "https://localhost")).not.toMatch(/工作台/);
  } finally { controller.abort(); }
  await setLanguages(zh);
  expect(bridge.locale.get()).toBe("en");
  expect(postMessage).toHaveBeenCalledTimes(2);
});

it("renders Token usage protection in both languages and permits the relaxed preset as custom", async () => {
  const node = document.createElement("div");
  const root = createRoot(node);
  const save = vi.fn();
  const settings = {
    budget_preset: "custom",
    budget_pipeline_tokens: "25000000", budget_pipeline_runs: "150", budget_task_steps: "1000",
    budget_daily_tokens: "360000000", budget_daily_runs: "2400",
    budget_dreaming_tokens: "15000000", budget_dreaming_calls: "180",
  } as const;
  try {
    await act(() => root.render(<BudgetSettings settings={settings} busy={false} save={save} />));
    const section = node.querySelector("details")!;
    expect(section.open).toBe(false);
    expect(section.querySelector("summary")?.textContent).toContain("自定义");
    act(() => section.querySelector("summary")!.click());
    expect(node.querySelector("b")?.textContent).toBe("Token 消耗保护");
    await act(async () => { await setLanguages(en); });
    // The global language subscription normally re-renders the settings page.
    await act(() => root.render(<BudgetSettings settings={settings} busy={false} save={save} />));
    expect(node.querySelector("b")?.textContent).toBe("Token usage protection");
    expect([...node.querySelectorAll("option")].map(option => option.textContent)).toEqual([
      "Light", "Balanced (recommended)", "Heavy use", "Custom",
    ]);
    await act(() => root.render(<BudgetSettings settings={{ ...settings, budget_preset: "relaxed" }} busy={false} save={save} />));
    expect(section.open).toBe(true);
    expect(section.querySelector("summary")?.textContent).toContain("Heavy use");
    expect(node.textContent).toContain("Daily background work: 360,000,000 tokens, up to 2,400 runs.");
    expect(node.textContent).toContain("Per Dreaming run: 15,000,000 tokens, up to 180 calls.");
    await act(() => root.render(<BudgetSettings settings={settings} busy={false} save={save} />));
    const fields = [...node.querySelectorAll<HTMLInputElement>('input[type="number"]')];
    expect([fields[0].max, fields[3].max, fields[5].max]).toEqual(["500000000", "1000000000", "100000000"]);
    expect(fields[3].valueAsNumber).toBe(360_000_000);
    await act(() => { node.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ budget_preset: "custom", budget_daily_tokens: 360_000_000 }));
  } finally {
    await act(() => root.unmount());
  }
});
