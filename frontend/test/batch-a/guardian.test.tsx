import { act } from "react";
import { expect, test, vi } from "vitest";
import { GuardianBanner } from "../../src/components/library";
import { WikiReader } from "../../src/components/wiki/wiki-reader";
import type { Turn } from "../../src/lib/chat-types";
import type { WikiPage } from "../../src/lib/wiki/wiki-types";
import { button, click, mount } from "./dom";

const fingerprint = "0123456789abcdef";
const guardian = { wiki_page_id: 7, title: "发布", message: "发布 · 待核对：窗口变更", fingerprint };

test("Guardian keeps navigation separate, waits for acknowledgement and preserves non-Wiki notices", async () => {
  const visit = vi.fn();
  const request = vi.fn().mockResolvedValueOnce(undefined).mockResolvedValueOnce({ id: 7 });
  const banner = (guard: Turn["guardian"]) => <GuardianBanner turn={{ guardian: guard } as Turn} visit={visit} request={request} />;
  const { el, render } = mount(banner({ ...guardian, kind: "conflict" }));
  click(el.querySelector("button"));
  expect(visit).toHaveBeenCalledWith({ wikiPage: 7 });
  await act(async () => button(el, "已核对")!.click());
  expect(request).toHaveBeenCalledWith("wiki/7/resolve-conflict", "POST", { fingerprint });
  expect(el.textContent).toContain("窗口变更");
  await act(async () => button(el, "已核对")!.click());
  expect(el.textContent).toBe("");
  render(banner({ ...guardian, kind: "rule", fingerprint: "new" }));
  await act(async () => button(el, "不再提醒")!.click());
  expect(request).toHaveBeenLastCalledWith("wiki/7/resolve-conflict", "POST", { fingerprint: "new", mute_rule: true });
  render(banner({ title: "", message: "待办提醒" }));
  expect(el.textContent).toBe("待办提醒");
  expect(el.querySelector("button")).toBeNull();
});

test("only current Wiki pages expose the fingerprint-bound review action", () => {
  const page = { id: 7, title: "发布", conflict_note: "窗口变更", guardian_fingerprint: fingerprint } as WikiPage;
  const onResolve = vi.fn();
  const { el, render } = mount(<WikiReader page={page} spaceName="工作" onResolve={onResolve}>正文</WikiReader>);
  click(button(el, "已核对"));
  expect(onResolve).toHaveBeenCalledWith(fingerprint);
  render(<WikiReader page={page} spaceName="工作">历史版本</WikiReader>);
  expect(button(el, "已核对")).toBeUndefined();
  render(<WikiReader page={{ ...page, conflict_note: "" }} spaceName="工作" onResolve={onResolve}>正文</WikiReader>);
  expect(el.querySelector(".is-warning")).toBeNull();
  expect(el.textContent).toContain("自动沉淀");
});
