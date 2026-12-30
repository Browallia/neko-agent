import { expect, test, vi } from "vitest";
import { SearchDetailDialog } from "../../src/components/search-detail-dialog";
import { VoiceSettings } from "../../src/components/voice-settings";
import type { AppApi } from "../../src/lib/batch-a";
import { button, click, edit, mount, tick } from "./dom";

test("archived detail loads the full turn, uses a read-only preview and restores only on intent", async () => {
  vi.useFakeTimers();
  const turn = { id: 10, content: "我的完整原话", reply: "完整答复 <b>原样显示</b>", domain: "life", filed: 1, created_at: "2026-12-26T14:20:00+08:00" };
  const api = vi.fn<AppApi>().mockResolvedValue(Response.json(turn));
  const onQuote = vi.fn();
  const onRestore = vi.fn().mockResolvedValue(false);
  const { el } = mount(<SearchDetailDialog item={{ kind: "message", label: "短摘要", id: "10" }} api={api}
    spaceName={() => "生活"} onDismiss={() => {}} onQuote={onQuote} onRestore={onRestore} />);
  await tick();
  expect(api.mock.calls[0][0]).toBe("messages/10");
  expect(el.textContent).toContain(turn.reply);
  expect(el.textContent).toContain("生活");
  expect(el.querySelector("b, textarea")).toBeNull();
  click(button(el, "引用到聊天"));
  expect(onQuote).toHaveBeenCalledWith(turn);
  expect(onRestore).not.toHaveBeenCalled();
  click(button(el, "取消归档回主聊"));
  await tick();
  expect(onRestore).toHaveBeenCalledWith(turn);
  expect(el.querySelector('[role="alert"]')?.textContent).toContain("没能移回主会话");
});

test("voice settings send an explicit, minimal patch and surface host permission plainly", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("isSecureContext", true);
  const api = vi.fn<AppApi>().mockResolvedValueOnce(Response.json({ stt_configured: true }))
    .mockRejectedValueOnce(Object.assign(new Error("private diagnostic"), { status: 403 }));
  const onChange = vi.fn();
  const { el, render } = mount(<VoiceSettings api={api} configured={false} onChange={onChange} />);
  expect(el.querySelector("details")?.open).toBe(false);
  el.querySelector("details")!.open = true;
  edit(el.querySelector('input[type="url"]')!, "https://voice.example.test/v1");
  click(button(el, "保存"));
  await tick();
  expect(api.mock.calls[0][0]).toBe("settings");
  expect(JSON.parse(api.mock.calls[0][1]?.body as string)).toEqual({ stt_base_url: "https://voice.example.test/v1" });
  expect(onChange).toHaveBeenCalledExactlyOnceWith(true);
  expect(el.querySelector("input")?.value).toBe("");
  render(<VoiceSettings api={api} configured onChange={onChange} />);
  click(button(el, "关闭转写服务"));
  await tick();
  expect(JSON.parse(api.mock.calls[1][1]?.body as string)).toEqual({ stt_base_url: "" });
  expect(el.textContent).toContain("请在主机上修改语音设置");
  expect(el.textContent).not.toContain("private diagnostic");
});

test("web settings follow a remote snapshot without resetting drafts on unrelated renders", async () => {
  const { WebSearchSettings } = await import("../../src/components/web-search-settings");
  const save = vi.fn();
  const { el, render } = mount(<WebSearchSettings busy={false} save={save} />);
  const section = el.querySelector("details")!;
  expect(section.open).toBe(false);
  const summary = el.querySelector("summary")!;
  expect(summary.textContent).toContain("标准模式");
  click(summary);
  const settings = { execution_permission_mode: "full_access", intranet_access: "allowlist",
    intranet_allowlist: "[::1]", web_search_mode: "builtin", web_search_provider: "searxng",
    web_search_searxng_base_url: "https://search.example" };
  render(<WebSearchSettings busy={false} settings={settings} save={save} />);
  expect([...el.querySelectorAll("select")].map(s => s.value)).toEqual(["full_access", "allowlist", "builtin", "searxng", ""]);
  const hosts = el.querySelector("input")!;
  expect(hosts.value).toBe("[::1]");
  expect(el.querySelector<HTMLInputElement>("input[type=url]")!.value).toBe("https://search.example");
  expect(summary.textContent).toContain("完全访问");
  edit(hosts, "trusted.example");
  click(summary);
  expect(section.open).toBe(false);
  click(summary);
  render(<WebSearchSettings busy={false} settings={{ ...settings }} save={save} />);
  expect(hosts.value).toBe("trusted.example");
  const review = section.querySelector("details")!;
  expect(review.open).toBe(false);
  click(review.querySelector("summary"));
  edit(review.querySelector("input")!, "example/app");
  click(button(el, "保存联网设置"));
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ trusted_event_repos: "example/app" }));
  expect(save.mock.calls[0][0]).not.toHaveProperty("trusted_event_source");
});

test("settings sections toggle independently and save automatic rotation without losing drafts", async () => {
  vi.useFakeTimers();
  const { RotationSettings } = await import("../../src/components/rotation-settings");
  const { BudgetSettings } = await import("../../src/components/budget-settings");
  const save = vi.fn().mockResolvedValue(undefined);
  const { el } = mount(<>
    <BudgetSettings settings={{ budget_preset: "relaxed" }} busy={false} save={save} />
    <RotationSettings settings={{ context_rotate_max_tokens: "", context_idle_rotate_hours: "4" }} busy={false} save={save} />
  </>);
  const [budget, rotation] = el.querySelectorAll("details");
  expect(budget.open || rotation.open).toBe(false);
  expect(budget.querySelector("summary")?.textContent).toContain("重度开发");
  expect(rotation.querySelector("summary")?.textContent).toContain("70%");
  click(budget.querySelector("summary"));
  click(rotation.querySelector("summary"));
  expect(budget.open && rotation.open).toBe(true);
  const hours = rotation.querySelector<HTMLInputElement>('[name="hours"]')!;
  hours.value = "8";
  click(rotation.querySelector("summary"));
  expect(budget.open).toBe(true);
  expect(rotation.open).toBe(false);
  click(rotation.querySelector("summary"));
  click(button(rotation, "保存设置"));
  await tick();
  expect(save).toHaveBeenCalledWith({ context_rotate_max_tokens: null, context_idle_rotate_hours: 8 });
});

test("trusted review explains public disclosure and when built-in tools are unavailable", async () => {
  const { WebSearchSettings } = await import("../../src/components/web-search-settings");
  const save = vi.fn();
  const view = (mode: string) => <WebSearchSettings busy={false} save={save} settings={{ web_search_mode: mode }} />;
  const { el, render } = mount(view("auto"));
  const review = el.querySelector("form details")!;
  click(review.querySelector("summary"));
  expect(review.textContent).toContain("搜索词和抓取地址");
  expect(review.textContent).toContain("请勿对私有或敏感 PR 启用");
  for (const mode of ["auto", "native", "off", "builtin"]) {
    render(view(mode));
    expect(review.textContent?.includes("可信 PR 才能使用内置联网工具")).toBe(mode === "native" || mode === "off");
  }
});
