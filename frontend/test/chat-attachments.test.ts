import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { applyChatEvent, chatCursorAfter, showsReply, snapshotCursor, snapshotTurns, upsertChatTurn } from "../src/lib/chat-timeline.ts";
import { readEvents } from "../src/lib/event-stream.ts";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import { createRoot } from "react-dom/client";
import ts from "typescript";
import { appendAttachments, postChat, prepareImage } from "../src/lib/chat-input.ts";

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
      for (const extension of [".ts", ".tsx"]) {
        if (existsSync(new URL(specifier + extension, context.parentURL))) return nextResolve(specifier + extension, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
    if (url.endsWith(".tsx")) {
      return {
        format: "module",
        source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
          compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
        }).outputText,
        shortCircuit: true,
      };
    }
    return nextLoad(url, context);
  },
});
const { ChatComposer } = await import("../src/components/chat-composer.tsx");
const { MessageAttachments } = await import("../src/components/chat-attachment.tsx");
loader.deregister();

const composerBatchProps = { api: async () => Response.json({ items: [] }), mentions: [], onMentions() {}, voiceConfigured: false, onVoiceConnection() {} };
const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });

function mount(t: TestContext) {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  return { container, root };
}

function picture(name: string) {
  return new File(["image"], name, { type: "image/png" });
}

test("composer appends multiselect and repeated paste, limits count and removes one image", (t) => {
  const { container, root } = mount(t);
  const input = { current: null };
  const warning = t.mock.fn();
  function Composer() {
    const [files, setFiles] = useState<File[]>([]);
    return createElement(ChatComposer, {
      ...composerBatchProps,
      files, draft: "", disabled: false, input, quotePreview: null, failedChat: [],
      onFiles: setFiles, onQuote() {}, onDraft() {}, removeFailed() {}, send() {},
      chooseAttachments(chosen) {
        const updated = appendAttachments(files, chosen);
        setFiles(updated.files);
        warning(updated.warning);
      },
    });
  }
  act(() => root.render(createElement(Composer)));
  const picker = container.querySelector("input[type=file]")!;
  assert.equal(picker.multiple, true);
  const select = (...files: File[]) => {
    Object.defineProperty(picker, "files", { value: files, configurable: true });
    act(() => picker.dispatchEvent(new window.Event("change", { bubbles: true })));
  };
  const paste = (...files: File[]) => {
    const event = new window.Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", {
      value: {
        items: files.map((file) => ({ kind: "file", type: file.type, getAsFile: () => file })),
        files,
        getData: () => "",
      },
    });
    act(() => container.querySelector("textarea")!.dispatchEvent(event));
    assert.equal(event.defaultPrevented, true);
  };
  const previews = () => Array.from(container.querySelectorAll<HTMLImageElement>(".draft-attachments img"), (img) => img.alt);

  select(picture("选图1.png"), picture("选图2.png"));
  paste(picture("粘贴1.png"), picture("粘贴2.png"));
  paste(picture("粘贴3.png"));
  select(picture("超额.png"));
  assert.deepEqual(previews(), ["选图1.png", "选图2.png", "粘贴1.png", "粘贴2.png", "粘贴3.png"]);
  assert.match(warning.mock.calls.at(-1)!.arguments[0], /最多上传 5 个/);
  act(() => container.querySelector<HTMLButtonElement>('button[aria-label="移除附件 选图2.png"]')!.click());
  select(picture("再选.png"));
  assert.deepEqual(previews(), ["选图1.png", "粘贴1.png", "粘贴2.png", "粘贴3.png", "再选.png"]);
});

test("recovering a failed message restores every attachment", (t) => {
  const { container, root } = mount(t);
  const attachments = [picture("one.png"), picture("two.png")];
  const onFiles = t.mock.fn();
  const removeFailed = t.mock.fn();
  const submission = { text: "", selected: "auto", attachments };
  act(() => root.render(createElement(ChatComposer, {
    ...composerBatchProps,
    files: [], draft: "", disabled: false, input: { current: null }, quotePreview: null,
    failedChat: [submission],
    onFiles, onQuote() {}, onDraft() {}, chooseAttachments() {}, removeFailed, send() {},
  })));
  assert.match(container.textContent!, /发送未确认 · one.png、two.png/);
  const restore = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "恢复到输入框")!;
  act(() => restore.click());
  assert.deepEqual(onFiles.mock.calls[0].arguments, [attachments]);
  assert.deepEqual(removeFailed.mock.calls[0].arguments, [0]);
});

test("message renders each thumbnail and opens the exact attachment, including legacy messages", async (t) => {
  const { container, root } = mount(t);
  // Response.blob() can finish after the initial React render in Node 24.
  const thumbnails = (count: number) => t.waitFor(async () => {
    await act(async () => new Promise<void>(resolve => setImmediate(resolve)));
    return container.querySelectorAll(".message-attachments img").length === count;
  });
  const api = t.mock.fn(async () => new Response(picture("photo.png")));
  const open = t.mock.fn();
  const preview = t.mock.fn();
  const attachments = [
    { id: 31, name: "same.png", mime: "image/png" },
    { id: 32, name: "same.png", mime: "image/png" },
    { id: 33, name: "notes.txt", mime: "application/octet-stream" },
  ];
  await act(async () => root.render(createElement(MessageAttachments, {
    turn: { id: 12, attachment: "same.png", mime: "image/png", attachments },
    api, open, preview,
  })));
  await thumbnails(2);
  assert.deepEqual(api.mock.calls.map(({ arguments: [path] }) => path), [
    "messages/12/attachments/31", "messages/12/attachments/32",
  ]);
  act(() => container.querySelectorAll("button")[1].click());
  assert.deepEqual(preview.mock.calls[0].arguments, [
    attachments.slice(0, 2).map(item => ({ ...item, path: `messages/12/attachments/${item.id}` })), 1,
  ]);
  act(() => container.querySelectorAll("button")[2].click());
  assert.equal(open.mock.calls[0].arguments[0], "messages/12/attachments/33");
  assert.match(container.textContent!, /notes.txt/);

  await act(async () => root.render(createElement(MessageAttachments, {
    turn: { id: 7, attachment: "legacy.png", mime: "image/png" },
    api, open, preview,
  })));
  await thumbnails(1);
  assert.equal(api.mock.calls.at(-1)?.arguments[0], "messages/7/attachment");
});

function renderTurns(turns) {
  return createElement("section", {}, turns.map((turn) => createElement(
    "article", { key: turn.id, id: `turn${turn.id}` },
    createElement("div", { className: "mine-row" }, turn.content),
    showsReply(turn) && createElement("div", { className: "reply" }, turn.reply),
  )));
}

function chatTurn(id, status, reply = "") {
  return { id, content: `用户 ${id}`, steer_status: status, reply };
}

test("busy composer clears immediately and renders the acknowledged queued message as a user bubble", async (t) => {
  const { root, container } = mount(t);
  const ack = Promise.withResolvers<Response>();
  const api = t.mock.fn(() => ack.promise);
  const initial = chatTurn(10, "running", "正在生成");
  function Chat() {
    const [draft, setDraft] = useState("追加消息");
    const [turns, setTurns] = useState([initial]);
    return createElement("div", {}, renderTurns(turns), createElement(ChatComposer, {
      ...composerBatchProps,
      files: [], draft, disabled: false, input: { current: null }, quotePreview: null, failedChat: [],
      onFiles() {}, onQuote() {}, onDraft: setDraft, chooseAttachments() {}, removeFailed() {},
      send() {
        setDraft("");
        void postChat(api, { text: draft, selected: "auto", attachments: [] })
          .then((turn) => setTurns((current) => upsertChatTurn(current, turn)));
      },
    }));
  }
  act(() => root.render(createElement(Chat)));
  const button = container.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!;
  assert.equal(button.disabled, false);
  act(() => button.click());
  assert.equal(container.querySelector("textarea")!.value, "");
  assert.equal(api.mock.calls.length, 1);
  assert.equal(container.querySelector(".chat-pending"), null);
  await act(async () => ack.resolve(Response.json({
    turn: { ...chatTurn(11, "queued"), content: "追加消息" }, status: "queued",
  })));
  assert.equal(container.querySelector("#turn11 .mine-row")?.textContent, "追加消息");
  assert.equal(container.querySelector("#turn11 .reply"), null);
  assert.equal(container.querySelector("#turn10 .reply")?.textContent, "正在生成");
});

test("steer, delta and completion render the same bubbles as a saved snapshot", (t) => {
  const { root, container } = mount(t);
  let turns = [];
  let cursor = { seq: 0, status: "" };
  const first = chatTurn(10, "queued");
  const second = chatTurn(11, "queued");
  const done = chatTurn(11, "done", "最终回复");
  for (const event of [
    { type: "chat_user_message", id: 10, turn: first },
    { type: "chat_started", id: 10 },
    { type: "chat_user_message", id: 11, turn: second },
    { type: "chat_steered", from_id: 10, to_id: 11, claimed_ids: [11] },
    { type: "chat_delta", id: 11, seq: 1, delta: "最终" },
    { type: "chat_done", id: 11, turn: done },
  ]) {
    turns = applyChatEvent(turns, cursor, event);
    cursor = chatCursorAfter(cursor, event);
  }
  act(() => root.render(renderTurns(turns)));
  assert.equal(container.querySelector("#turn10 .reply"), null);
  assert.equal(container.querySelectorAll("#turn11 .reply").length, 1);
  const live = container.innerHTML;
  act(() => root.render(renderTurns(snapshotTurns([], {
    messages: [{ ...first, steer_status: "merged", merged_into_id: 11 }, done],
  }))));
  assert.equal(container.innerHTML, live);
});

test("snapshot sequence deduplicates old delta frames", () => {
  const page = {
    messages: [chatTurn(11, "running")], generating_message_id: 11,
    generating_reply: "你好", generating_delta_seq: 3,
  };
  const cursor = snapshotCursor(page);
  const turns = snapshotTurns([], page);
  assert.equal(applyChatEvent(turns, cursor, { type: "chat_delta", id: 11, seq: 2, delta: "重播" }), turns);
  assert.equal(applyChatEvent(turns, cursor, { type: "chat_delta", id: 11, seq: 4, delta: "世界" })[0].reply, "你好世界");
  assert.equal(applyChatEvent(turns, cursor, { type: "chat_delta", id: 11, seq: 4, delta: "", replace: true })[0].reply, "");
});

test("a second tab builds its timeline from global SSE alone", async (t) => {
  const { root, container } = mount(t);
  const queued = chatTurn(11, "queued");
  const done = chatTurn(11, "done", "收到！");
  const frames = [
    { type: "chat_user_message", id: 11, turn: queued },
    { type: "chat_started", id: 11 },
    { type: "chat_delta", id: 11, seq: 1, delta: "收到" },
    { type: "chat_done", id: 11, turn: done },
  ];
  const tabA = t.mock.fn(async () => Response.json({ turn: queued, status: "started" }));
  const tabB = t.mock.fn(async () => new Response(frames.map((event) => `data: ${JSON.stringify(event)}

`).join("")));
  await postChat(tabA, { text: queued.content, attachments: [], selected: "auto" });
  let turns = [];
  let cursor = { seq: 0, status: "" };
  for await (const event of readEvents(await tabB("events"))) {
    turns = applyChatEvent(turns, cursor, event);
    cursor = chatCursorAfter(cursor, event);
    if (event.type === "chat_delta") assert.equal(turns[0].reply, "收到");
  }
  act(() => root.render(renderTurns(turns)));
  assert.equal(container.querySelector(".mine-row")?.textContent, queued.content);
  assert.equal(container.querySelector(".reply")?.textContent, done.reply);
  assert.deepEqual(tabB.mock.calls.map((call) => call.arguments), [["events"]]);
});

test("streaming tool events update only the matching turn and call", () => {
  const cursor = { id: 11, seq: 0, status: "" };
  const other = chatTurn(10, "done");
  const call = { id: "a", name: "dispatch_subtask", arguments: { title: "test" } };
  const start = { type: "chat_meta", id: 11, tool_call: call };
  let turns = applyChatEvent([other, chatTurn(11, "running")], cursor, start);
  assert.deepEqual(turns[1].tool_calls, [{ ...call, pending: true }]);
  turns = applyChatEvent(turns, cursor, start);
  turns = applyChatEvent(turns, cursor, { ...start, tool_call: { id: "b", name: "read" } });
  turns = applyChatEvent(turns, cursor, {
    type: "chat_meta", id: 11, tool_result: { id: "a", name: call.name, ok: true, summary: "started" },
    subtask: { id: 42 },
  });
  assert.equal(turns[0], other);
  assert.deepEqual(turns[1].tool_calls, [
    { ...call, pending: false, ok: true, summary: "started", subtask_id: 42 },
    { id: "b", name: "read", pending: true },
  ]);
});

test("composer only sends, including drafts and attachments, and never renders stop", (t) => {
  const { container, root } = mount(t);
  const send = t.mock.fn();
  function render(draft = "", files: File[] = [], disabled = false) {
    act(() => root.render(createElement(ChatComposer, {
      ...composerBatchProps,
      files, draft, disabled, input: { current: null }, quotePreview: null, failedChat: [],
      onFiles() {}, onQuote() {}, onDraft() {}, removeFailed() {}, chooseAttachments() {}, send,
    })));
    assert.equal(container.querySelector(".stop-reply-btn"), null);
    return container.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!;
  }
  assert.equal(render().disabled, true);
  const button = render("追加");
  assert.equal(button.textContent, "");
  assert.equal(button.title, "发送");
  act(() => button.click());
  assert.equal(send.mock.callCount(), 1);
  assert.deepEqual(send.mock.calls[0].arguments, []);
  assert.equal(render("", [picture("image.png")]).disabled, false);
  assert.equal(render("草稿", [], true).disabled, true);
});

test("a live plugin reminder inserts a card without taking over the active reply", async () => {
  const { mergeMessageUpdate } = await import("../src/lib/message-update.ts");
  const active = { ...chatTurn(11, "running"), reply: "仍在生成" };
  const reminder = { ...chatTurn(12, "done"), content: "", reply: "",
    attention_cards: [{ title: "已更新", summary: "查看工作台", receipts: [] }] };
  const turns = mergeMessageUpdate([active], reminder, active.id);
  assert.deepEqual(turns, [active, reminder]);
  assert.equal(showsReply(turns[0]), true);
  assert.equal(showsReply(turns[1]), false);
  assert.equal(showsReply({ ...reminder, reply: "旧提醒的回复" }), true);
  assert.deepEqual(mergeMessageUpdate([active], reminder, active.id, false), [active]);
});

test("attachment ceiling is inclusive at 30 MiB", () => {
  const limit = 30 * 1024 * 1024;
  const chosen = [limit, limit + 1].map(size => ({ name: "file", size } as File));
  const { files, warning } = appendAttachments([], chosen);
  assert.deepEqual(files, [chosen[0]]);
  assert.match(warning, /30 MiB/);
});

test("large image resizing preserves proportions and releases the decoded bitmap", async t => {
  let released = false;
  const fake = { width: 6000, height: 4000, close: () => { released = true; } };
  const original = globalThis.createImageBitmap;
  Object.assign(globalThis, { createImageBitmap: async () => fake });
  t.after(() => { Object.assign(globalThis, { createImageBitmap: original }); });
  const canvas = document.createElement("canvas");
  Object.assign(canvas, {
    getContext: () => ({ drawImage() {} }),
    toBlob: (cb: BlobCallback) => cb(new Blob(["compressed"], { type: "image/webp" })),
  });
  const create = t.mock.method(document, "createElement", () => canvas);
  try {
    const file = await prepareImage({ name: "photo.png", size: 32 << 20, type: "image/png" } as File);
    assert.equal(file.name, "photo.webp");
    assert.equal(canvas.width, 3072);
    assert.equal(canvas.height, 2048);
    assert.ok(released);
  } finally { create.mock.restore(); }
});

test("compression retains the smallest valid result when no pass reaches 4 MiB", async t => {
  const original = globalThis.createImageBitmap;
  Object.assign(globalThis, { createImageBitmap: async () => ({ width: 4000, height: 2000, close() {} }) });
  t.after(() => { Object.assign(globalThis, { createImageBitmap: original }); });
  const sizes = [31, 6, 8];
  const canvas = document.createElement("canvas");
  Object.assign(canvas, {
    getContext: () => ({ drawImage() {} }),
    toBlob: (cb: BlobCallback) => cb(new Blob([new Uint8Array(sizes.shift()! << 20)], { type: "image/jpeg" })),
  });
  const create = t.mock.method(document, "createElement", () => canvas);
  try {
    const saved = await prepareImage({ name: "large.jpg", size: 35 << 20, type: "image/jpeg" } as File);
    assert.equal(saved.size, 6 << 20);
    assert.deepEqual(appendAttachments([], [saved]).files, [saved]);
  } finally { create.mock.restore(); }
});
