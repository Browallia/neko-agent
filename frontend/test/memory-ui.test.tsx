import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryInlineText } from "../src/components/memory-inline-text";
import { MemoryRefsCapsule } from "../src/components/memory-refs";
import { MemorySetting } from "../src/components/memory-setting";
import type { MemoryEntry, MemoryKind, MemoryView } from "../src/lib/memory-trust";

const original = '**夜间习惯**：过了 `00:00` 先检查未做完的事。';
const other = "另一条偏好";
const quote = "晚上先看看有没有事情没做完。";
let container: HTMLDivElement;
let root: Root;
let session: AbortController;
const noop = () => {};
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  session = new AbortController();
});
afterEach(() => {
  act(() => root.unmount());
  session.abort();
  container.remove();
});

function view(texts: string[], kind: MemoryKind = "behavior", snapshot = 20): MemoryView {
  return {
    kind, content: texts.map(text => `- ${text}\r\n`).join(""), latest_snapshot_id: snapshot, can_undo: true,
    entries: texts.map((text, i): MemoryEntry => ({ text, line_no: i + 1, source_type: i ? "user_edit" : "user_chat",
      ...(i === 0 && { source_message_id: 17, source_excerpt: quote, message_available: true }) })),
  };
}
function button(name: string) {
  const element = [...container.querySelectorAll("button")].find(el => el.textContent?.trim() === name);
  expect(element, name).toBeDefined();
  return element!;
}
async function click(el: HTMLElement) { await act(async () => { el.click(); }); }
function toggle(index = 0) { return container.querySelectorAll<HTMLButtonElement>(".memory-row-toggle")[index]; }
async function typeInto(element: HTMLTextAreaElement | HTMLInputElement, value: string) {
  const proto = element instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
function fixture(initial: MemoryView) {
  let current = initial;
  const requests: { path: string; method?: string; body?: object }[] = [];
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(init.body as string) : undefined;
    requests.push({ path, method: init?.method, body });
    if (path === "messages/17") return Response.json({ filed: 0 });
    if (path.endsWith("/rollback")) { current = initial; return Response.json(current); }
    if (path === "memory/entry") {
      const texts = current.entries.flatMap(entry => entry.text === (body.old_text ?? body.text) ? body.new_text ?? [] : entry.text);
      const previous = current.latest_snapshot_id;
      current = view(texts, current.kind, previous! + 1);
      return Response.json({ snapshot_id: current.latest_snapshot_id, undo_snapshot_id: previous });
    }
    return Response.json(current);
  });
  return { api, requests, replace: (next: MemoryView) => { current = next; } };
}

describe("MemoryInlineText", () => {
  it("renders only allowlisted elements, with no image requests or unsafe anchors", () => {
    const text = '- **夜间** `00:00` *轻声* ~~旧~~ [站点](https://example.org) [笔记](#wiki/page/2) [本地](http://example.org) <img src=x onerror=alert(1)> ![说明](https://example.org/pixel.png)';
    act(() => root.render(<MemoryInlineText text={text} stripBullet clamp />));
    expect(container.querySelector("strong")?.textContent).toBe("夜间");
    expect(container.querySelector("code.memory-code")?.textContent).toBe("00:00");
    expect(container.querySelector("em")?.textContent).toBe("轻声");
    expect(container.querySelector("del")?.textContent).toBe("旧");
    expect([...container.querySelectorAll("a")].map(el => el.getAttribute("href"))).toEqual(["https://example.org", "#wiki/page/2"]);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<img src=x");
    expect(container.textContent).toContain("说明");
    expect(container.textContent).not.toMatch(/\*\*|`|^- /);
    expect(container.querySelector(".is-clamped")).not.toBeNull();
    act(() => root.render(<MemoryInlineText text={text} links={false} />));
    expect(container.querySelector("a")).toBeNull();
  });
});

describe("MemoryRefsCapsule", () => {
  async function render(items: string[]) {
    const { api, requests } = fixture(view(items));
    await act(async () => root.render(<MemoryRefsCapsule refs={items.map(text => ({ kind: "behavior", text }))}
      api={api} signal={session.signal} revision={0} changed={noop} notify={noop} openConversation={noop} openWiki={noop} />));
    expect(requests).toHaveLength(0);
    const details = container.querySelector("details")!;
    await act(async () => { details.open = true; details.dispatchEvent(new Event("toggle", { bubbles: true })); });
    return requests;
  }
  it("shows only two-line previews by default, then edits using the exact original Markdown", async () => {
    const requests = await render([original, other]);
    expect(container.querySelectorAll(".is-clamped")).toHaveLength(2);
    expect(container.querySelector("blockquote")).toBeNull();
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    await click(toggle());
    expect(container.querySelector("blockquote")?.textContent).toContain(quote);
    await click(button("修改"));
    const editor = container.querySelector("textarea")!;
    expect(editor.value).toBe(original);
    await typeInto(editor, "**新习惯**\n先检查 `待办`");
    await click(button("保存"));
    expect(requests.at(-1)).toEqual({ path: "memory/entry", method: "PATCH",
      body: { kind: "behavior", old_text: original, new_text: "**新习惯** 先检查 `待办`" } });
  });
  it("auto-expands the only short preference", async () => {
    await render([original]);
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
    expect(button("看原话")).toBeDefined();
  });
});

describe("MemorySetting", () => {
  async function render(initial = view([original, other])) {
    const mock = fixture(initial);
    const notify = vi.fn();
    const openConversation = vi.fn();
    await act(async () => root.render(<MemorySetting kind={initial.kind} api={mock.api} notify={notify} openConversation={openConversation}
      changed={noop} sessionSignal={session.signal} />));
    return { ...mock, notify, openConversation };
  }
  it("reveals quote and actions on one row only, and respects unsaved plain-text edits", async () => {
    const { openConversation } = await render();
    expect(container.textContent).not.toContain(quote);
    await click(toggle());
    expect(container.querySelector(".memory-setting-detail strong")?.textContent).toBe("夜间习惯");
    await click(button("看原话"));
    expect(openConversation).toHaveBeenCalledWith(17);
    await click(toggle(1));
    expect(container.textContent).not.toContain(quote);
    await click(button("纯文本"));
    await typeInto(container.querySelector("textarea")!, "- 草稿");
    await click(button("条目 2"));
    expect(button("修改").disabled).toBe(true);
    expect(button("忘掉").disabled).toBe(true);
    expect(button("撤回").disabled).toBe(true);
  });
  it("forgets the exact raw line after confirmation and undoes only the matching version", async () => {
    const { requests, notify } = await render();
    await click(toggle());
    await click(button("忘掉"));
    expect(requests.some(item => item.method === "DELETE")).toBe(false);
    await click(button("确认忘掉"));
    expect(requests.find(item => item.method === "DELETE")?.body).toEqual({ kind: "behavior", text: original });
    const notice = notify.mock.calls[0][0];
    expect(notice.duration).toBe(8000);
    await act(async () => { notice.undo(); });
    expect(requests.find(item => item.path.endsWith("/rollback"))?.body).toEqual({ snapshot_id: 20 });
  });
  it("saves a settings entry with raw Markdown and keeps the other line intact", async () => {
    const { requests } = await render();
    await click(toggle());
    await click(button("修改"));
    const editor = container.querySelector("textarea")!;
    expect(editor.value).toBe(original);
    await typeInto(editor, "**早上**先检查 `待办`");
    await click(button("保存"));
    expect(requests.find(item => item.method === "PATCH")?.body).toEqual({
      kind: "behavior", old_text: original, new_text: "**早上**先检查 `待办`",
    });
    expect(toggle().querySelector("strong")?.textContent).toBe("早上");
    expect(toggle(1).textContent).toContain(other);
  });
  it("keeps the saved excerpt when the original conversation is gone", async () => {
    const initial = view([original]);
    initial.entries[0].message_available = false;
    const { requests } = await render(initial);
    await click(toggle());
    expect(container.querySelector("blockquote")?.textContent).toContain(quote);
    expect(container.querySelector('[role="status"]')?.textContent).toContain("原对话已不可用");
    expect(container.textContent).not.toContain("看原话");
    expect(requests).toHaveLength(1);
  });
  it("reloads without writing if the version changes while editing", async () => {
    const { requests, replace } = await render();
    await click(toggle());
    await click(button("修改"));
    await typeInto(container.querySelector("textarea")!, "我的新规则");
    replace(view([original, "别处刚改的新规则"], "behavior", 21));
    await click(button("保存"));
    expect(requests.some(item => item.path === "memory/entry")).toBe(false);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("已重新读取");
    expect(container.textContent).toContain("别处刚改的新规则");
  });
  it("offers search/source filters for longer lists and keeps instruction edits in plain text", async () => {
    await render(view([original, ...Array.from({ length: 7 }, (_, i) => `规则 ${i}`)], "instructions"));
    const search = container.querySelector<HTMLInputElement>('input[type="search"]')!;
    expect(search).not.toBeNull();
    await click(button("来自对话"));
    expect(container.querySelectorAll(".memory-row")).toHaveLength(1);
    await click(button("全部"));
    await typeInto(search, "规则 6");
    expect(container.querySelectorAll(".memory-row")).toHaveLength(1);
    await click(toggle());
    await click(button("去纯文本编辑"));
    expect(document.activeElement).toBe(container.querySelector("textarea"));
  });
});
