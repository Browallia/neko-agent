import { expect, test, vi } from "vitest";
import { QuickSearchDialog } from "../../src/components/quick-search-dialog";
import { highlightParts, type AppApi, type QuickItem } from "../../src/lib/batch-a";
import { button, click, edit, key, mount, tick } from "./dom";

const note = (label: string): QuickItem => ({ id: "1", kind: "wiki", label, snippet: "🐈笔记 <b>原文</b>", highlights: [[1, 3]] });
const groups = (label: string) => Response.json({ groups: { wiki: [note(label)] } });

test("offsets are Unicode code points, and invalid ranges never drop text", () => {
  expect(highlightParts("🐈笔记", [[1, 3], [1, 2], [3, 99]])).toEqual([
    { text: "🐈", match: false }, { text: "笔记", match: true },
  ]);
});

test("starts in notes on the notes page, highlights plain text, and Shift+Enter quotes", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>().mockResolvedValue(groups("装修笔记"));
  const onQuote = vi.fn();
  const onOpen = vi.fn();
  const { el } = mount(<QuickSearchDialog api={api} initialScope="wiki" onDismiss={() => {}} onOpen={onOpen} onQuote={onQuote} />);
  await tick(0);
  expect(api.mock.calls[0][0]).toContain("scope=wiki");
  expect(button(el, "笔记")?.getAttribute("aria-pressed")).toBe("true");
  expect(el.querySelector("mark")?.textContent).toBe("笔记");
  expect(el.querySelector("b")).toBeNull();
  expect(el.textContent).toContain("<b>原文</b>");
  key(el.querySelector("input")!, "Enter", { shiftKey: true });
  expect(onQuote).toHaveBeenCalledWith(note("装修笔记"));
  expect(onOpen).not.toHaveBeenCalled();
});

test("debounces typing and ignores old results even if a cancelled response arrives", async () => {
  vi.useFakeTimers();
  let resolveOld!: (result: Response) => void;
  const api = vi.fn<AppApi>().mockImplementation(path => {
    const query = new URL(path, "https://local.test/").searchParams.get("q");
    return query === "旧" ? new Promise(resolve => { resolveOld = resolve; }) : Promise.resolve(groups(query || "推荐"));
  });
  const { el } = mount(<QuickSearchDialog api={api} initialScope="all" onDismiss={() => {}} onOpen={() => {}} onQuote={() => {}} />);
  await tick();
  const field = el.querySelector("input")!;
  edit(field, "旧");
  await tick(179);
  expect(api).toHaveBeenCalledTimes(1);
  await tick(1);
  const oldSignal = api.mock.calls[1][1]?.signal;
  edit(field, "新");
  expect(oldSignal?.aborted).toBe(true);
  expect(el.querySelector(".batch-result")).toBeNull();
  await tick(180);
  expect(el.querySelector(".batch-result strong")?.textContent).toBe("新");
  resolveOld(groups("旧结果"));
  await tick();
  expect(el.querySelector(".batch-result strong")?.textContent).toBe("新");
  click(button(el, "话题"));
  await tick(180);
  expect(api.mock.calls.at(-1)?.[0]).toContain("scope=topics");
});
