import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatCoalescingSettings, ChatWait } from "../src/components/chat-coalescing";
import { MorningBriefingCard } from "../src/components/morning-briefing-card";
import type { LooseEnd } from "../src/lib/batch-d";
import { updateLooseEndInBriefings } from "../src/lib/message-update";
import type { BriefingAction, MorningBriefing, Turn } from "../src/lib/chat-types";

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
});
function button(text: string) {
  const found = [...container.querySelectorAll("button")].find(b => b.textContent?.trim() === text);
  expect(found, text).toBeTruthy();
  return found!;
}

describe("连发消息", () => {
  it("flushes a visible wait", () => {
    const flush = vi.fn();
    act(() => root.render(<ChatWait until={Date.now() + 2500} flush={flush} />));
    button("立即发送").click();
    expect(flush).toHaveBeenCalledOnce();
  });
  it("exposes the three allowed numeric settings and keeps the previous selection on failure", async () => {
    const save = vi.fn(async () => false);
    act(() => root.render(<ChatCoalescingSettings value={0} busy={false} save={save} />));
    expect(button("关闭发完立刻回 · 推荐").getAttribute("aria-pressed")).toBe("true");
    await act(async () => { button("2.5 秒").click(); });
    expect(save).toHaveBeenCalledWith(2500);
    expect(container.querySelector('[role="alert"]')).toBeTruthy();
    expect(button("关闭发完立刻回 · 推荐").getAttribute("aria-pressed")).toBe("true");
    await act(async () => { button("4 秒从容补充").click(); });
    expect(save).toHaveBeenLastCalledWith(4000);
    act(() => root.render(<ChatCoalescingSettings value={4000} busy={false} save={save} />));
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    await act(async () => { toggle.click(); });
    expect(save).toHaveBeenLastCalledWith(0);
  });
});

describe("晨报", () => {
  const props = { scheduledAt: null, editSchedule: noop, finishTodo: async () => true, openSpace: noop,
    openEcho: noop, openDreaming: noop, openProposals: noop };

  it("counts visible pending items across both covers as digest entries are resolved", () => {
    const actionable: BriefingAction[] = [
      { id: 1, source_kind: "subtask", title: "修复 #766 早报回归", item_kind: "subtask_failed", live_status: "open" },
      { id: 2, source_kind: "approval", title: "审批任务", item_kind: "approval", live_status: "open" },
    ];
    const render = (resolved: number, mixed = true) => {
      const sections: MorningBriefing["sections"] = [{
        kind: "watch_digest", schema_version: 2, watches: [], overflow_count: 0,
        actionable: actionable.map((item, i) => ({ ...item, live_status: i < resolved ? "resolved" : "open" })),
        overnight: { completed_count: 0, recovered_count: 0, dismissed_stale_count: 0, items: [], overflow_count: 0 },
      }];
      if (mixed) sections.push(
        { kind: "todos", items: [{ id: 3, content: "检查日志" }, { id: 4, content: "整理笔记" },
          { id: 5, content: "已完成事项", done: true }, { id: 6, content: "旧待办", archived: true }] },
        { kind: "echoes", items: [{ id: 7, decision_quote: "跟进发布" }] },
      );
      act(() => root.render(<MorningBriefingCard {...props} briefing={{ date: stamp.slice(0, 10), sections }} />));
    };
    render(0, false);
    expect(container.querySelectorAll(".morning-columns > div")).toHaveLength(1);
    expect(container.querySelector(".morning-action-title strong")?.textContent).toBe("修复 早报回归");
    for (const [resolved, total] of [[0, 5], [1, 4], [2, 3]]) {
      render(resolved);
      const actual = container.querySelectorAll(".morning-action-row, input[type=checkbox]:not(:checked), .morning-echoes blockquote").length;
      expect(actual).toBe(total);
      expect(container.querySelector(".morning-summary-desktop")?.textContent).toBe(`${total} 项需要你处理`);
      expect(container.querySelector(".morning-summary-mobile")?.textContent).toBe(`${total} 项待处理`);
      expect(container.querySelectorAll(".morning-overnight li")).toHaveLength(resolved);
    }
  });

  it("closes wiki management from either step and keeps the long title in the delete label", () => {
    const title = "用于验证 Dreaming 管理按钮不会被完整笔记标题撑宽的长笔记标题".repeat(4);
    const remove = vi.fn(async () => true);
    act(() => root.render(<MorningBriefingCard {...props} deleteWiki={remove} briefing={{
      date: stamp.slice(0, 10), sections: [{ kind: "wiki", items: [{ id: 8, title, space_slug: "work" }] }],
    }} />));
    const menu = () => container.querySelector<HTMLButtonElement>(".morning-wiki-menu")!;
    act(() => menu().click());
    const deleteButton = button("删除");
    expect(deleteButton.getAttribute("aria-label")).toBe(`删除 ${title}`);
    expect(menu().getAttribute("aria-expanded")).toBe("true");
    act(() => menu().click());
    expect(menu().getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector(".morning-wiki-confirm-delete")).toBeNull();
    act(() => menu().click());
    act(() => button("删除").click());
    expect(button("确认删除")).toBeTruthy();
    act(() => button("取消").click());
    expect(menu().getAttribute("aria-expanded")).toBe("false");
    expect(remove).not.toHaveBeenCalled();
  });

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

describe("早报提醒", () => {
  const props = { scheduledAt: null, editSchedule: noop, finishTodo: async () => true,
    openSpace: noop, openEcho: noop, openDreaming: noop, openProposals: noop };

  it("routes an open action and moves it to the folded receipt after reconciliation", () => {
    const openBriefingTarget = vi.fn();
    const target = { kind: "message", message_id: 42, subtask_id: 7 } as const;
    function render(status: "open" | "resolved") {
      act(() => root.render(<MorningBriefingCard {...props} openBriefingTarget={openBriefingTarget}
        briefing={{ date: stamp.slice(0, 10), sections: [{
          kind: "watch_digest", schema_version: 2, overflow_count: 0,
          actionable: [{ id: 1, source_kind: "subtask", title: "[Needs review] Release (gpt-5)",
            summary: "Ready to ship?", item_kind: "decision", target, live_status: status, affected_count: 2 }],
          watches: [{ id: 2, source_kind: "custom_watch", title: "Coffee", occurrence_count: 2 }],
          overnight: { completed_count: 4, recovered_count: 0, dismissed_stale_count: 0, items: [], overflow_count: 0 },
        }] }} />));
    }
    render("open");
    const action = container.querySelector<HTMLButtonElement>(".morning-action-row")!;
    expect(action.textContent).toContain("待确认Release");
    expect(action.textContent).toContain("已暂停 2 项后续步骤");
    expect(action.textContent).not.toContain("gpt-5");
    act(() => action.click());
    expect(openBriefingTarget).toHaveBeenCalledWith(target);
    expect(container.querySelector<HTMLDetailsElement>(".morning-overnight")?.open).toBe(false);
    render("resolved");
    expect(container.querySelector(".morning-action-row")).toBeNull();
    expect(container.querySelector(".morning-all-clear")?.textContent).toContain("今早暂无需要立刻处理的事");
    expect(container.querySelector(".morning-overnight")?.textContent).toContain("Release · 已处理");
    expect(container.querySelector(".morning-watch-title")?.textContent).toContain("Coffee");
  });
});
