import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import { createRoot } from "react-dom/client";
import ts from "typescript";
import { appendAttachments } from "../src/lib/chat-input.ts";

const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "../lib/chat-input") return nextResolve(specifier + ".ts", context);
    if (specifier === "./chat-attachment") return nextResolve(specifier + ".tsx", context);
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith("/chat-attachment.css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
    if (url.endsWith("/chat-composer.tsx") || url.endsWith("/chat-attachment.tsx")) {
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
      files, draft: "", disabled: false, input, quotePreview: null, pendingChat: [], failedChat: [],
      onFiles: setFiles, onQuote() {}, onDraft() {}, removePending() {}, removeFailed() {}, send() {},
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

test("recovering a failed message restores every queued attachment", (t) => {
  const { container, root } = mount(t);
  const attachments = [picture("one.png"), picture("two.png")];
  const onFiles = t.mock.fn();
  const removeFailed = t.mock.fn();
  const submission = { text: "", selected: "auto", attachments };
  act(() => root.render(createElement(ChatComposer, {
    files: [], draft: "", disabled: false, input: { current: null }, quotePreview: null,
    pendingChat: [{ id: 1, value: submission }], failedChat: [submission],
    onFiles, onQuote() {}, onDraft() {}, chooseAttachments() {}, removePending() {}, removeFailed, send() {},
  })));
  assert.match(container.textContent!, /待发送 · one.png、two.png/);
  const restore = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "恢复到输入框")!;
  act(() => restore.click());
  assert.deepEqual(onFiles.mock.calls[0].arguments, [attachments]);
  assert.deepEqual(removeFailed.mock.calls[0].arguments, [0]);
});

test("message renders each thumbnail and opens the exact attachment, including legacy messages", async (t) => {
  const { container, root } = mount(t);
  const api = t.mock.fn(async () => new Response(picture("photo.png")));
  const open = t.mock.fn();
  const attachments = [
    { id: 31, name: "same.png", mime: "image/png" },
    { id: 32, name: "same.png", mime: "image/png" },
    { id: 33, name: "notes.txt", mime: "application/octet-stream" },
  ];
  await act(async () => root.render(createElement(MessageAttachments, {
    turn: { id: 12, attachment: "same.png", mime: "image/png", attachments },
    api, open,
  })));
  assert.equal(container.querySelectorAll(".message-attachments img").length, 2);
  assert.deepEqual(api.mock.calls.map(({ arguments: [path] }) => path), [
    "messages/12/attachments/31", "messages/12/attachments/32",
  ]);
  act(() => container.querySelectorAll("button")[1].click());
  assert.deepEqual(open.mock.calls[0].arguments, ["messages/12/attachments/32", attachments[1]]);
  assert.match(container.textContent!, /notes.txt/);

  await act(async () => root.render(createElement(MessageAttachments, {
    turn: { id: 7, attachment: "legacy.png", mime: "image/png" },
    api, open,
  })));
  assert.equal(container.querySelectorAll(".message-attachments img").length, 1);
  assert.equal(api.mock.calls.at(-1)?.arguments[0], "messages/7/attachment");
});
