import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import ts from "typescript";

const loader = registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith("/cat-thinking.css")) {
      return { format: "module", source: "", shortCircuit: true };
    }
    if (url.endsWith("/cat-thinking.tsx")) {
      const source = readFileSync(new URL(url), "utf8");
      return {
        format: "module",
        source: ts.transpileModule(source, {
          compilerOptions: { module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
        }).outputText,
        shortCircuit: true,
      };
    }
    return nextLoad(url, context);
  },
});
const { CatThinking } = await import("../src/components/cat-thinking.tsx");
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

test("six scenes pair their SVG with the chosen line and rotate without repeating", (t) => {
  const expected = [
    ["yarn", "正在玩毛线球…", "把乱掉的线头理顺中…", "滚着毛线球找线索…"],
    ["paw", "正在认真磨爪子…", "踩奶构思中…", "伸出小肉垫翻资料…"],
    ["fish", "叼着小鱼干去打听…", "顺着网线摸鱼找资料…", "闻着小鱼干香味检索中…"],
    ["ears", "竖起耳朵搜寻线索…", "正在翻找靠谱答案…", "灵敏捕捉关键信息中…"],
    ["tail", "晃着尾巴整理回复…", "快写好啦，稍等喵…", "理顺思路准备汇报…"],
    ["box", "钻进纸箱翻翻看…", "正在把零散线索拼起来…", "在百宝箱里翻找答案…"],
  ];
  let tick: () => void;
  t.mock.method(window, "setInterval", (callback: () => void, delay: number) => {
    tick = callback;
    assert.equal(delay, 4500);
    return 123;
  });
  const clear = t.mock.method(window, "clearInterval", () => {});
  let rolls: number[] = [];
  t.mock.method(Math, "random", () => rolls.shift());

  const { container, root } = mount(t);
  const assertScene = (index: number, line: number) => {
    assert.equal(container.querySelector("svg")?.getAttribute("data-cat-scene"), expected[index][0]);
    assert.equal(container.textContent, expected[index][line + 1]);
  };

  act(() => root.render(createElement(CatThinking)));
  assertScene(0, 2);
  rolls = [.99, 0];
  act(() => tick());
  assertScene(5, 0);
  for (let line = 0; line < 3; line++) {
    for (let index = 0; index < expected.length; index++) {
      rolls = [Math.max(0, index - 1) / 5 + .01, line / 3 + .01];
      act(() => tick());
      assertScene(index, line);
    }
  }
  act(() => root.render(null));
  assert.equal(clear.mock.calls[0]?.arguments[0], 123);
});

test("raw steps appear only on click and follow status updates while expanded", (t) => {
  const { container, root } = mount(t);
  const first = "python3 - <<'EOF'\nprint('ready')\nEOF";
  const render = (liveStatus?: string) => act(() => root.render(createElement(CatThinking, { liveStatus })));

  render();
  assert.equal(container.querySelector("button"), null);
  render(first);
  const button = container.querySelector("button")!;
  assert.equal(button.getAttribute("aria-expanded"), "false");
  assert.ok(container.querySelector(".tide-fold[inert]"));

  act(() => button.click());
  assert.equal(button.getAttribute("aria-expanded"), "true");
  assert.equal(container.querySelector("code")?.textContent, first);
  const detail = window.document.getElementById(button.getAttribute("aria-controls")!);
  assert.equal(detail?.textContent, first);
  assert.equal(detail?.hasAttribute("inert"), false);

  render("正在读取结果…");
  assert.equal(container.querySelector("code")?.textContent, "正在读取结果…");
  act(() => button.click());
  assert.equal(button.getAttribute("aria-expanded"), "false");
  assert.ok(container.querySelector(".tide-fold[inert] code"));

  render("正在联网检索…");
  assert.equal(container.querySelector(".cat-thinking__caption")?.textContent, "正在联网检索…");
});

test("stop is independent of expanded steps and locks while cancellation is pending", t => {
  const { container, root } = mount(t);
  const stop = t.mock.fn();
  const render = (stopping: boolean) => act(() => root.render(createElement(CatThinking, {
    liveStatus: "核对路线", stop, stopping,
  })));
  render(false);
  const button = container.querySelector<HTMLButtonElement>('button[aria-label="停止回复"]')!;
  assert.equal(button.type, "button");
  assert.equal(button.title, "停止回复");
  assert.equal(button.textContent, "");
  act(() => button.click());
  assert.equal(container.querySelector(".cat-thinking__toggle")?.getAttribute("aria-expanded"), "false");
  render(true);
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute("aria-busy"), "true");
  act(() => button.click());
  assert.equal(stop.mock.callCount(), 1);
});
