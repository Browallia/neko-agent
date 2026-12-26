import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useDrops } from "../src/hooks/use-drops";
import type { AppEvent, SubscribeEvents } from "../src/hooks/use-events";
import { DropDoorSheet, DropReceiptCard, type DropSheetMode } from "../src/components/drop-door-sheet";
import { ChatCoalescingBar, ChatCoalescingSettings } from "../src/components/chat-coalescing";
import { MorningBriefingCard } from "../src/components/morning-briefing-card";
import { dropForm, mergeDropReceipt, type DropReceipt, type LooseEnd } from "../src/lib/batch-d";
import { applyChatEvent, chatCursorAfter } from "../src/lib/chat-timeline";
import { prepareDropImageUpload } from "../src/lib/image-optimize";
import { updateLooseEndInBriefings } from "../src/lib/message-update";
import type { Turn } from "../src/lib/chat-types";

const noop = () => {};
const stamp = "2026-12-26T08:00:00+08:00";
const receipt: DropReceipt = {
  id: 7, message_id: 21, requested_target: "auto", requested_space: null, resolved_target: "space",
  status: "processing", space_slug: "life", todo_message_id: null, wiki_page_id: null, url: null, url_title: null,
  summary: "", degraded_note: "", note: "", created_at: stamp, updated_at: stamp, revision: 1,
};
const loose: LooseEnd = {
  id: 3, title: "预约体检", quote: "回头要约一下体检", reason: "还没预约", status: "open",
  source_message_id: 31, todo_message_id: null, space_name: "生活", space_slug: "life", created_at: "2026-12-23T08:00:00+08:00",
};
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.useRealTimers();
});
function button(text: string) {
  const found = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === text);
  expect(found, text).toBeTruthy();
  return found!;
}

const fixtureImage = new File([Uint8Array.from([255, 216, 255, 224, 0, 1])], "小票.jpg", { type: "image/jpeg" });

describe("随手存", () => {
  it("uses multipart for the selected destination and repeated image fields", async () => {
    expect(await prepareDropImageUpload(fixtureImage)).toEqual({ file: fixtureImage, optimized: false });
    const form = dropForm("stable-key", "space", "life", " https://example.test/route ", [fixtureImage, fixtureImage]);
    expect(form.get("client_key")).toBe("stable-key");
    expect(form.get("space_slug")).toBe("life");
    expect(form.get("text")).toBe("https://example.test/route");
    expect(form.getAll("files")).toHaveLength(2);
    expect(dropForm("same", "todo", "life", "写一句话", []).get("space_slug")).toBeNull();
  });

  it("keeps GIFs intact and rejects unsupported files before upload", async () => {
    const gif = new File(["GIF89a"], "动图.gif", { type: "image/gif" });
    expect((await prepareDropImageUpload(gif)).file).toBe(gif);
    await expect(prepareDropImageUpload(new File(["invalid"], "文件.pdf"))).rejects.toThrow(/请选择 PNG/);
  });

  it("keeps completed receipts and undo tombstones ahead of stale acknowledgements", () => {
    const done = { ...receipt, status: "done" as const };
    const undo = { ...done, revision: 2, status: "undone" as const, message_id: null };
    expect(mergeDropReceipt([done], receipt)).toEqual([done]);
    expect(mergeDropReceipt([receipt], done)).toEqual([done]);
    expect(mergeDropReceipt([undo], receipt)).toEqual([undo]);
    expect(mergeDropReceipt([done], { ...receipt, revision: 2 })[0].status).toBe("processing");
  });

  it("replays receipt updates over an in-flight list and replaces the list on reconnect", async () => {
    let push: (event: AppEvent) => void = noop;
    const subscribe: SubscribeEvents = listener => { push = listener; return noop; };
    let resolveRead!: (response: Response) => void;
    const api = vi.fn(() => new Promise<Response>(resolve => { resolveRead = resolve; }));
    function TestList() {
      const state = useDrops(true, api, subscribe);
      return <output>{state.receipts.filter(item => item.status !== "undone").map(item => item.status).join(",")}</output>;
    }
    act(() => root.render(<TestList />));
    act(() => push({ type: "sync" }));
    await act(async () => {
      push({ type: "drop_updated", receipt: { ...receipt, status: "done" } });
      resolveRead(Response.json([receipt]));
    });
    expect(container.textContent).toBe("done");
    await act(async () => { push({ type: "sync" }); resolveRead(Response.json([])); });
    expect(container.textContent).toBe("");
    expect(api).toHaveBeenCalledTimes(2);
  });

  it("offers camera and picker controls and preserves the same retry key after a failed upload", async () => {
    const saved = vi.fn();
    const api = vi.fn()
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce(Response.json({ receipt }));
    act(() => root.render(<DropDoorSheet api={api} mode={{ kind: "capture" }} receipts={[]} spaces={[]}
      loaded loadError={false} refresh={noop} close={noop} saved={saved} select={noop} undo={async () => {}}
      openWiki={noop} openAttachment={noop} preview={noop} />));
    const camera = container.querySelector<HTMLInputElement>('input[capture="environment"]')!;
    const picker = container.querySelector<HTMLInputElement>('input[type="file"][multiple]')!;
    const cameraClick = vi.spyOn(camera, "click");
    const pickerClick = vi.spyOn(picker, "click");
    expect(button("存下来").disabled).toBe(true);
    act(() => { button("拍一张").click(); button("选图片").click(); });
    expect(cameraClick).toHaveBeenCalledOnce();
    expect(pickerClick).toHaveBeenCalledOnce();
    Object.defineProperty(picker, "files", { configurable: true, value: [fixtureImage] });
    await act(async () => { picker.dispatchEvent(new Event("change", { bubbles: true })); });
    expect(container.textContent).toContain("小票.jpg");
    expect(button("存下来").disabled).toBe(false);
    const submit = () => container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await act(async () => { submit(); });
    expect(container.querySelector('[role="alert"]')!.textContent).toContain("重试");
    await act(async () => { submit(); });
    const keys = api.mock.calls.map(([, request]) => (request.body as FormData).get("client_key"));
    expect(keys[0]).toBeTruthy();
    expect(keys[0]).toBe(keys[1]);
    expect(saved).toHaveBeenCalledWith(receipt, fixtureImage);
  });

  it("surfaces degraded receipt text and offers edit, view and undo without joining the chat", () => {
    const edit = vi.fn(), view = vi.fn(), undo = vi.fn();
    const degraded = { ...receipt, status: "done" as const, summary: "午饭小票 68 元", degraded_note: "原图已存好（当前无法读图，可以补一句备注）。" };
    act(() => root.render(<DropReceiptCard receipt={degraded} spaceName="生活" busy={false} close={noop} edit={edit} view={view} undo={undo} />));
    expect(container.textContent).toContain("已收进「生活」");
    expect(container.textContent).toContain(degraded.degraded_note);
    act(() => { button("改去向").click(); button("查看").click(); button("撤销").click(); });
    for (const callback of [edit, view, undo]) expect(callback).toHaveBeenCalledOnce();
    act(() => root.render(<DropReceiptCard receipt={{ ...receipt, status: "undone" }} busy={false} close={noop} edit={edit} view={view} undo={undo} />));
    expect(container.textContent).toBe("");
  });

  it("edits without re-sending the original payload", async () => {
    const mode: DropSheetMode = { kind: "edit", id: receipt.id };
    const api = vi.fn().mockResolvedValue(Response.json({ receipt }));
    act(() => root.render(<DropDoorSheet api={api} mode={mode} receipts={[receipt]} spaces={[{ slug: "life", name: "生活" }]}
      loaded loadError={false} refresh={noop} close={noop} saved={noop} select={noop} undo={async () => {}}
      openWiki={noop} openAttachment={noop} preview={noop} />));
    act(() => button("存进笔记").click());
    act(() => button("生活").click());
    await act(async () => { container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(api).toHaveBeenCalledWith("drops/7", expect.objectContaining({
      method: "PATCH", body: JSON.stringify({ target: "space", space_slug: "life", note: "" }),
    }));
  });
});

describe("连发消息", () => {
  it("counts down from the server deadline, accepts an extension and then retires the bar", async () => {
    vi.useFakeTimers({ now: 100_000 });
    const flush = vi.fn(async () => {});
    const render = (deadline: number) => act(() => root.render(<ChatCoalescingBar flush={flush} replying={false}
      wait={{ ids: [1], flush_at_ms: deadline }} />));
    render(102_500);
    expect(container.querySelector("strong")?.textContent).toBe("3 秒后");
    act(() => vi.advanceTimersByTime(625));
    expect(container.querySelector("strong")?.textContent).toBe("2 秒后");
    render(104_625);
    expect(container.querySelector("strong")?.textContent).toBe("4 秒后");
    await act(async () => { button("现在就回").click(); });
    expect(flush).toHaveBeenCalledOnce();
    act(() => vi.advanceTimersByTime(4000));
    expect(container.textContent).toBe("");
  });

  it("exposes the three allowed numeric settings and keeps the previous selection on failure", async () => {
    const save = vi.fn(async () => false);
    act(() => root.render(<ChatCoalescingSettings value={0} busy={false} save={save} />));
    expect(button("关闭发完立刻回").getAttribute("aria-pressed")).toBe("true");
    await act(async () => { button("2.5 秒推荐").click(); });
    expect(save).toHaveBeenCalledWith(2500);
    expect(container.querySelector('[role="alert"]')).toBeTruthy();
    expect(button("关闭发完立刻回").getAttribute("aria-pressed")).toBe("true");
    await act(async () => { button("4 秒从容补充").click(); });
    expect(save).toHaveBeenLastCalledWith(4000);
    act(() => root.render(<ChatCoalescingSettings value={4000} busy={false} save={save} />));
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    await act(async () => { toggle.click(); });
    expect(save).toHaveBeenLastCalledWith(0);
  });

  it("does not mutate turns or a running chat cursor when the server announces a wait", () => {
    const turns: Turn[] = [];
    const cursor = { id: 1, seq: 2, status: "" };
    const event = { type: "chat_coalescing" as const, ids: [2, 3], flush_at_ms: 7000 };
    expect(applyChatEvent(turns, cursor, event)).toBe(turns);
    expect(chatCursorAfter(cursor, event)).toBe(cursor);
  });
});

describe("晨报", () => {
  const props = { scheduledAt: null, editSchedule: noop, finishTodo: async () => true, openSpace: noop,
    openEcho: noop, openDreaming: noop, openProposals: noop };

  it("omits an empty section and shows source location and all open actions when available", async () => {
    const locate = vi.fn(), perform = vi.fn(async () => {});
    const render = (items: LooseEnd[]) => act(() => root.render(<MorningBriefingCard {...props} actOnLooseEnd={perform} locateLooseEnd={locate}
      briefing={{ date: stamp.slice(0, 10), sections: [{ kind: "loose_ends", items }] }} />));
    render([]);
    expect(container.textContent).not.toContain("近一周差点漏掉的事");
    render([loose]);
    expect(container.querySelector(".morning-loose-quote")?.textContent).toContain(loose.quote);
    expect(container.querySelector(".morning-loose-meta")?.textContent).toContain("3 天前");
    act(() => button("看原话").click());
    expect(locate).toHaveBeenCalledWith(31);
    for (const [label, action] of [["建待办", "todo"], ["继续聊", "continue"], ["已处理", "done"]]) {
      await act(async () => { button(label).click(); });
      expect(perform).toHaveBeenLastCalledWith(3, action);
    }
    render([{ ...loose, status: "converted_todo" }]);
    expect(container.textContent).toContain("已建为待办");
    expect(container.querySelector(".morning-loose-actions")).toBeNull();
  });

  it("applies an action receipt to every copy without inventing items in unrelated briefings", () => {
    const existing = { morning_briefing: { date: "2026-12-26", sections: [{ kind: "loose_ends", items: [loose] }] } } as Turn;
    const unrelated = { morning_briefing: { date: "2026-12-27", sections: [] } } as unknown as Turn;
    const updated = { ...loose, status: "done" as const };
    const turns = updateLooseEndInBriefings([existing, { ...existing }, unrelated], updated);
    expect(turns[0].morning_briefing?.sections[0]).toEqual({ kind: "loose_ends", items: [updated] });
    expect(turns[1].morning_briefing).toEqual(turns[0].morning_briefing);
    expect(turns[2]).toBe(unrelated);
  });
});
