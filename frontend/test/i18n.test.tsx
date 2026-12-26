import { act, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { LanguagePicker } from "../src/components/language-picker";
import { ChatCoalescingSettings } from "../src/components/chat-coalescing";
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
  const domains = import.meta.glob<string[]>("../src/i18n/zh/*.ts", { eager: true, import: "default" });
  const keys = Object.values(domains).flat();
  expect(Object.keys(english).sort()).toEqual(keys.sort());
  const slots = (text: string) => text.match(/\{\d+\}/g)?.sort() ?? [];
  for (const [key, text] of Object.entries(english)) {
    expect(text.trim(), key).not.toBe("");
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
      <ChatCoalescingSettings value={0} busy={false} save={async () => true} />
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
    await act(async () => { host.querySelector<HTMLButtonElement>('.language-picker button:has([lang="en"]:only-child)')!.click(); });
    expect(save).toHaveBeenCalledWith({ ui_locale: "en" });
    expect(getLanguages()).toEqual(en);
    expect(host.textContent).toContain("Group short messages");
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
