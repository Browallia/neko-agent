import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { Window } from "happy-dom";
import { act, createElement, useState } from "react";
import ts from "typescript";
import { markdownLinkPath, splitMarkdownPaths } from "../src/lib/markdown-artifacts.ts";

const window = new Window();
Object.assign(globalThis, {
  window,
  document: window.document,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const modules = new Map([
  ["./artifact-links", ".tsx"],
  ["../lib/markdown-artifacts", ".ts"], ["../lib/markdown-links", ".ts"],
  ["./markdown", ".tsx"],
  ["./modal-dialog", ".tsx"],
]);
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier + (modules.get(specifier) ?? ""), context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css"))
      return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module",
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
      shortCircuit: true,
    };
  },
});
const { Markdown } = await import("../src/components/markdown.tsx");
const { OpenMarkdownArtifact } = await import("../src/components/artifact-links.tsx");
const { MarkdownArtifactPreview } = await import("../src/components/markdown-artifact-preview.tsx");
loader.deregister();

test("local artifact paths preserve punctuation and skip URL and non-Markdown suffixes", () => {
  const source = "产物位于/home/example/neko-agent/docs/design.md。见（docs/设计.MD），【~/.personal-agent/reports/r.md】及 README.md.";
  const parts = splitMarkdownPaths(source);
  assert.equal(parts.map(({ text }) => text).join(""), source);
  assert.deepEqual(parts.flatMap(({ path }) => path ?? []), [
    "/home/example/neko-agent/docs/design.md",
    "docs/设计.MD",
    "~/.personal-agent/reports/r.md",
    "README.md",
  ]);
  for (const value of ["https://example.com/docs/a.md", "//example.com/a.md", "a.md.bak", "file:///tmp/a.md"]) {
    assert.equal(markdownLinkPath(value), undefined);
    assert.deepEqual(splitMarkdownPaths(value), [{ text: value }]);
  }
  assert.equal(markdownLinkPath("docs/%E8%AE%BE%E8%AE%A1%20v2.md"), "docs/设计 v2.md");
  assert.equal(markdownLinkPath("docs/%zz.md"), undefined);
});

test("chat paths open the same in-app preview and it renders Markdown and read errors", async (t) => {
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const calls: string[] = [];
  const explicit = "/home/example/neko-agent/docs/design v2.md";
  const bare = "/home/example/neko-agent/docs/design.md";
  const inline = "~/.personal-agent/reports/moved.MD";
  const read = async (path: string) => {
    calls.push(path);
    if (path === inline) throw Error("Markdown 文件不存在或已移动");
    return {
      path,
      name: path.split("/").at(-1)!,
      content: "# 设计\n\n| A | B |\n| - | - |\n| 1 | 2 |\n\n- 条目\n\n~~~js\nlet x = 1;\n~~~",
      size: 0,
      updated_at: "",
      truncated: true,
    };
  };
  function Harness() {
    const [path, open] = useState("");
    return createElement(OpenMarkdownArtifact.Provider, { value: open },
      createElement(Markdown, {
        text: "[查看设计](/home/example/neko-agent/docs/design%20v2.md)，" + bare + "。\n" +
          "行内：\x60" + inline + "\x60。\n" +
          "[外部](https://example.com/docs/readme.md) [docs/example.md](https://example.com/docs/example.md)" +
          "\n\n~~~text\n" + bare + "\n~~~",
      }),
      path && createElement(MarkdownArtifactPreview, { key: path, path, read, close: () => open("") }),
    );
  }
  await act(async () => root.render(createElement(Harness)));
  const links = [...container.querySelectorAll<HTMLAnchorElement>("a.markdown-artifact-link[role='button']")];
  assert.deepEqual(links.map((link) => link.title), [explicit, bare, inline]);
  assert.deepEqual(links.map((link) => link.textContent), ["查看设计", "design.md", inline]);
  assert.equal(links[1].nextSibling?.textContent, "。");
  assert.equal(container.querySelectorAll("a[target='_blank']").length, 2);
  for (const link of links) {
    const click = new window.MouseEvent("click", { bubbles: true, cancelable: true });
    await act(async () => link.dispatchEvent(click));
    assert.equal(click.defaultPrevented, true);
    assert.equal(calls.at(-1), link.title);
    assert.ok(container.querySelector("dialog[open]"));
  }
  assert.equal(container.querySelector("dialog [role='alert']")?.textContent, "Markdown 文件不存在或已移动");
  const space = new window.KeyboardEvent("keydown", { key: " ", bubbles: true, cancelable: true });
  await act(async () => links[0].dispatchEvent(space));
  assert.equal(space.defaultPrevented, true);
  assert.equal(calls.at(-1), explicit);
  assert.equal(container.querySelector("dialog h2")?.textContent, "design v2.md");
  assert.equal(container.querySelector("dialog small")?.textContent, explicit);
  assert.equal(container.querySelector("dialog h1")?.textContent, "设计");
  assert.equal(container.querySelector("dialog td")?.textContent, "1");
  assert.equal(container.querySelector("dialog li")?.textContent, "条目");
  assert.equal(container.querySelector("dialog pre")?.textContent, "let x = 1;");
  assert.match(container.querySelector("dialog [role='status']")?.textContent ?? "", /512 KB/);
});

test("preview aborts after 12 seconds and retries with a new signal", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const container = window.document.createElement("div");
  window.document.body.append(container);
  const root = createRoot(container);
  t.after(() => {
    act(() => root.unmount());
    container.remove();
  });
  const signals: AbortSignal[] = [];
  const read = async (path: string, signal: AbortSignal) => {
    signals.push(signal);
    if (signals.length === 1) {
      await new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
    }
    return { path, name: path, content: "# 成功", size: 8, updated_at: "", truncated: false };
  };
  await act(async () => root.render(createElement(MarkdownArtifactPreview, {
    path: "test.md", read, close: () => {},
  })));
  act(() => t.mock.timers.tick(11_999));
  assert.equal(signals[0].aborted, false);
  await act(async () => t.mock.timers.tick(1));
  assert.equal(signals[0].aborted, true);
  assert.match(container.querySelector('[role="alert"]')?.textContent ?? "", /超时/);
  const retry = [...container.querySelectorAll("button")].find(button => button.textContent === "重试");
  await act(async () => retry!.click());
  assert.equal(signals[1].aborted, false);
  assert.equal(container.querySelector('[role="alert"]'), null);
  assert.equal(container.querySelector("h1")?.textContent, "成功");
});
