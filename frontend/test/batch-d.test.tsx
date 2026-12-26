import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatCoalescingBar, ChatCoalescingSettings } from "../src/components/chat-coalescing";
import { MorningBriefingCard } from "../src/components/morning-briefing-card";
import type { LooseEnd } from "../src/lib/batch-d";
import { applyChatEvent, chatCursorAfter } from "../src/lib/chat-timeline";
import { updateLooseEndInBriefings } from "../src/lib/message-update";
import type { Turn } from "../src/lib/chat-types";

const noop = () => {};
const stamp = "2026-12-26T08:00:00+08:00";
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
