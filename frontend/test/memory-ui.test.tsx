import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryEntryEditor } from "../src/components/memory-entry-actions";
import { MemoryInlineText } from "../src/components/memory-inline-text";
import { MemoryRefsCapsule } from "../src/components/memory-refs";
import { MemorySetting } from "../src/components/memory-setting";
import { secureWebLink, isWikiPageLink } from "../src/lib/markdown-links";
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
async function keydown(element: HTMLElement, key: string, options: KeyboardEventInit = {}) {
  await act(async () => {
    element.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...options }));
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
  it("keeps only safe destinations and renders special HTML characters as text", () => {
    const text = '[安全](HTTPS://example.org/path) [笔记](#wiki/page/2) [凭证](https://user:pass@example.org) '
      + '[无主机](https://) [非数字](#wiki/page/foo) [超范围](#wiki/page/9007199254740992) '
      + '[脚本](javascript:example) [数据](data:text/plain,example) &lt; &amp; <script>文本</script>';
    act(() => root.render(<MemoryInlineText text={text} />));
    const anchors = [...container.querySelectorAll("a")];
    expect(anchors.map(a => a.textContent)).toEqual(["安全", "笔记"]);
    expect(anchors[0].getAttribute("target")).toBe("_blank");
    expect(anchors[0].getAttribute("rel")).toBe("noopener noreferrer");
    expect(anchors[1].hasAttribute("target")).toBe(false);
    expect(container.querySelector("script")).toBeNull();
    expect(container.textContent).toContain("< & <script>文本</script>");
  });
  it.each([
    ["****夜间习惯****：说明", "夜间习惯"],
    ["**外层 __内层__ 后半**：说明", "外层 内层 后半"],
  ])("preserves an entire nested heading in %s", (text, title) => {
    act(() => root.render(<MemoryInlineText text={text} heading />));
    expect(container.textContent).toBe(title);
    expect(container.querySelector("strong strong")).not.toBeNull();
  });
});

it("validates the authority, credentials, controls and wiki page ID", () => {
  expect(secureWebLink("https://example.org/path")).toBe(true);
  for (const url of ["https://", "https:///example.org", "http://example.org", "https://user@example.org",
    "https://:pass@example.org", "https://ex\nample.org", "https://example.org/\u007f", "https://example.org/space here",
    "https://example.org\\path"]) expect(secureWebLink(url), url).toBe(false);
  expect(isWikiPageLink("#wiki/page/9007199254740991")).toBe(true);
  for (const url of ["#wiki/page/foo", "#wiki/page/0", "#wiki/page/2?x", "#wiki/page/9007199254740992"])
    expect(isWikiPageLink(url), url).toBe(false);
});

describe("MemoryEntryEditor", () => {
  it("consumes Escape without submitting or bubbling to the enclosing drawer", async () => {
    const onSave = vi.fn(), onCancel = vi.fn(), onParentKey = vi.fn();
    act(() => root.render(<div onKeyDown={onParentKey}>
      <MemoryEntryEditor original={original} busy={false} onSave={onSave} onCancel={onCancel} />
    </div>));
    const editor = container.querySelector("textarea")!;
    await typeInto(editor, "草稿");
    await keydown(editor, "Escape", { isComposing: true });
    expect(onCancel).not.toHaveBeenCalled();
    onParentKey.mockClear();
    await keydown(editor, "Escape");
    expect(onCancel).toHaveBeenCalledOnce();
    expect(onParentKey).not.toHaveBeenCalled();
    expect(onSave).not.toHaveBeenCalled();
  });
  it.each([{ metaKey: true }, { ctrlKey: true }])("saves only valid edits with %j", async modifiers => {
    const onSave = vi.fn();
    act(() => root.render(<MemoryEntryEditor original={original} busy={false} onSave={onSave} onCancel={noop} />));
    const editor = container.querySelector("textarea")!;
    for (const invalid of [original, " \n", "不合法\0的偏好"]) {
      await typeInto(editor, invalid);
      expect(button("保存").disabled).toBe(true);
      await keydown(editor, "Enter", modifiers);
    }
    const raw = "**原文** < > & \" ' \\ `代码`";
    await typeInto(editor, raw);
    await keydown(editor, "Enter");
    await keydown(editor, "Enter", { ...modifiers, repeat: true });
    expect(onSave).not.toHaveBeenCalled();
    await keydown(editor, "Enter", modifiers);
    expect(onSave).toHaveBeenCalledExactlyOnceWith(raw);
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
  it("keeps a single 61-character preference collapsed", async () => {
    await render(["长".repeat(61)]);
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector(".memory-capsule-detail")).toBeNull();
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
  it("does not roll back a forgotten preference after its version drifts", async () => {
    const { requests, notify, replace } = await render();
    await click(toggle());
    await click(button("忘掉"));
    await click(button("确认忘掉"));
    // The bytes still match but another write has advanced the snapshot.
    const drifted = view([other], "behavior", 22);
    replace(drifted);
    await act(async () => { notify.mock.calls[0][0].undo(); });
    expect(requests.some(item => item.path.endsWith("/rollback"))).toBe(false);
    expect(notify.mock.lastCall?.[0].message).toContain("后来又有改动，未撤销");
  });
  it("only shows the expanded body once when there is no bold title", async () => {
    await render(view([other]));
    await click(toggle());
    expect(toggle().querySelector(".memory-sr-only")?.textContent).toBe(other);
    expect(container.querySelector(".memory-setting-detail > p")?.textContent).toBe(other);
  });
  it("saves a settings entry with raw Markdown and keeps the other line intact", async () => {
    const { requests } = await render();
    await click(toggle());
    await click(button("修改"));
    const editor = container.querySelector("textarea")!;
    expect(editor.value).toBe(original);
    const raw = "**早上** < > & \" ' \\ `待办` &lt;";
    await typeInto(editor, raw);
    await keydown(editor, "Enter", { ctrlKey: true });
    expect(requests.find(item => item.method === "PATCH")?.body).toEqual({
      kind: "behavior", old_text: original, new_text: raw,
    });
    expect(toggle().querySelector("strong")?.textContent).toBe("早上");
    expect(toggle(1).textContent).toContain(other);
    await click(toggle());
    await click(button("修改"));
    expect(container.querySelector("textarea")?.value).toBe(raw);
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
