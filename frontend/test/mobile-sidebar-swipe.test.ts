import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import { installMobileSidebarSwipe, sidebarSwipeAction } from "../src/lib/mobile-sidebar-swipe.ts";

function fixture({ open = false, allowOpen = true, width = 390 } = {}) {
  const win = new Window();
  win.happyDOM.setViewport({ width, height: 844 });
  const doc = win.document;
  doc.body.innerHTML = `<div class="shell"><aside><p>Nav</p>
    <button class="nav"><span>Navigate</span></button><a href="#nav">Nav link</a>
    <input type="range"><button role="switch">Toggle</button>
  </aside><button class="mask"></button><main>
    <p>Chat text</p><div class="wide" style="overflow-x:auto"><pre><code>wide line</code></pre></div>
    <input><textarea></textarea><select></select><input type="range">
    <div contenteditable="true"><span>Editable</span></div><button><span>Action</span></button>
  </main></div><dialog>Overlay</dialog><div popover>Popover</div>`;
  const changes: boolean[] = [];
  const dispose = installMobileSidebarSwipe({
    main: doc.querySelector("main")!, sidebar: doc.querySelector("aside")!, mask: doc.querySelector(".mask")!,
    open, allowOpen, setOpen: value => changes.push(value),
  });
  type Point = [x: number, y: number, id?: number];
  function send(selector: string, type: string, points: Point[], changed = points) {
    const target = doc.querySelector(selector)!;
    const touches = (coordinates: Point[]) => coordinates.map(([clientX, clientY, identifier = 0]) =>
      new win.Touch({ clientX, clientY, identifier, target }));
    const event = new win.TouchEvent(type, { bubbles: true, cancelable: true,
      touches: touches(points), changedTouches: touches(changed) });
    target.dispatchEvent(event);
    return event.defaultPrevented;
  }
  function swipe(selector = "main p", x = 65, dx = 90) {
    assert.equal(send(selector, "touchstart", [[x, 100]]), false);
    assert.equal(send(selector, "touchmove", [[x + dx, 102]]), false);
    return send(selector, "touchend", [], [[x + dx, 102]]);
  }
  function size(selector: string, scrollWidth: number) {
    Object.defineProperties(doc.querySelector(selector)!, {
      scrollWidth: { value: scrollWidth, configurable: true }, clientWidth: { value: 280 },
    });
  }
  return { doc, changes, send, swipe, dispose, size };
}

test("swipe action requires proper direction, minimum distance and horizontal dominance", () => {
  assert.equal(sidebarSwipeAction("open", 56, 0), "open");
  assert.equal(sidebarSwipeAction("close", -56, -12), "close");
  assert.equal(sidebarSwipeAction("open", 55, 0), undefined);
  assert.equal(sidebarSwipeAction("open", -100, 0), undefined);
  assert.equal(sidebarSwipeAction("close", 100, 0), undefined);
  assert.equal(sidebarSwipeAction("open", 70, -50), undefined); // exact ratio is not enough
  assert.equal(sidebarSwipeAction("close", -80, 120), undefined);
});

test("opens only from main; left edge is reserved up to but not including 20px", () => {
  const f = fixture();
  assert.equal(f.swipe("aside p"), false);
  assert.equal(f.swipe("main p", 19), false);
  assert.deepEqual(f.changes, []);
  assert.equal(f.swipe("main p", 20), true);
  assert.deepEqual(f.changes, [true]);
});

test("closes from the sidebar or its clickable mask, but leaves a tap native", () => {
  const f = fixture({ open: true });
  assert.equal(f.swipe("main p", 180, -90), false);
  assert.equal(f.swipe(".mask", 335, 0), false);
  assert.equal(f.swipe("aside p", 180, -90), true);
  assert.equal(f.swipe(".mask", 335, -90), true);
  assert.deepEqual(f.changes, [false, false]);
});

test("drawer nav buttons and links can start close swipes, but taps and conflicting controls are left alone", () => {
  const f = fixture({ open: true });
  const button = f.doc.querySelector<HTMLButtonElement>("button.nav")!;
  let clicks = 0;
  button.addEventListener("click", () => clicks++);
  assert.equal(f.swipe("button.nav span", 180, 0), false);
  // happy-dom does not synthesize clicks from touch events; Chromium tests that path.
  button.click();
  assert.equal(clicks, 1);
  for (const target of ["aside input", "aside [role=switch]"]) {
    assert.equal(f.swipe(target, 180, -90), false, target);
  }
  assert.deepEqual(f.changes, []);
  assert.equal(f.swipe("button.nav span", 180, -90), true);
  assert.equal(f.swipe("aside a", 180, -90), true);
  assert.deepEqual(f.changes, [false, false]);
});

test("a vertical start is not reinterpreted as a swipe even if the finger later moves sideways", () => {
  const f = fixture();
  f.send("main p", "touchstart", [[60, 100]]);
  f.send("main p", "touchmove", [[63, 118]]);
  assert.equal(f.send("main p", "touchend", [], [[150, 120]]), false);
  assert.deepEqual(f.changes, []);
});

test("checks actual horizontal overflow on ancestors, not just element tags", () => {
  const f = fixture();
  f.size(".wide", 900);
  assert.equal(f.swipe("code"), false);
  f.doc.querySelector<HTMLElement>(".wide")!.style.overflowX = "scroll";
  assert.equal(f.swipe("code"), false);
  f.size(".wide", 281);
  assert.equal(f.swipe("code"), false);
  f.size(".wide", 280);
  assert.equal(f.swipe("code"), true);
  f.size(".wide", 900);
  f.doc.querySelector<HTMLElement>(".wide")!.style.overflowX = "hidden";
  assert.equal(f.swipe("code"), true);
  assert.deepEqual(f.changes, [true, true]);
});

test("slight overflow on main, aside or their shell ancestors does not swallow drawer gestures", () => {
  for (const open of [false, true]) {
    const f = fixture({ open });
    for (const selector of ["html", "body", ".shell", "main", "aside"]) {
      f.doc.querySelector<HTMLElement>(selector)!.style.overflowX = "auto";
      f.size(selector, 282);
    }
    assert.equal(open ? f.swipe("aside .nav", 180, -90) : f.swipe(), true);
    assert.deepEqual(f.changes, [!open]);
  }
});

test("leaves form controls, nested editable text and action buttons alone", () => {
  const f = fixture();
  for (const target of ["input", "textarea", "select", "[type=range]", "[contenteditable] span", "main button span"]) {
    assert.equal(f.swipe(target), false, target);
  }
  assert.deepEqual(f.changes, []);
});

test("a dialog or text selection blocks both a new swipe and a pending one", () => {
  const f = fixture();
  const dialog = f.doc.querySelector("dialog")!;
  dialog.setAttribute("open", "");
  assert.equal(f.swipe(), false);
  dialog.removeAttribute("open");
  f.send("main p", "touchstart", [[60, 100]]);
  dialog.setAttribute("open", "");
  assert.equal(f.send("main p", "touchend", [], [[150, 100]]), false);
  dialog.removeAttribute("open");
  const selection = f.doc.getSelection()!;
  selection.selectAllChildren(f.doc.querySelector("main p")!);
  assert.equal(f.swipe(), false);
  selection.removeAllRanges();
  f.send("main p", "touchstart", [[60, 100]]);
  selection.selectAllChildren(f.doc.querySelector("main p")!);
  assert.equal(f.send("main p", "touchend", [], [[150, 100]]), false);
  assert.deepEqual(f.changes, []);
});

test("an open popover blocks both opening and closing, including a pending swipe", t => {
  for (const open of [false, true]) {
    const f = fixture({ open });
    const querySelector = f.doc.querySelector.bind(f.doc);
    const popover = querySelector("[popover]")!;
    let shown = false;
    // happy-dom lacks native popover state; Chromium exercises the real selector.
    t.mock.method(f.doc, "querySelector", (selector: string) =>
      selector === "[popover]:popover-open" ? (shown ? popover : null) : querySelector(selector));
    const target = open ? "aside .nav" : "main p";
    const end = open ? 70 : 250;
    f.send(target, "touchstart", [[160, 100]]);
    shown = true;
    assert.equal(f.send(target, "touchend", [], [[end, 100]]), false);
    assert.equal(f.swipe(target, 160, end - 160), false);
    assert.deepEqual(f.changes, []);
    shown = false;
    assert.equal(f.swipe(target, 160, end - 160), true);
    assert.deepEqual(f.changes, [!open]);
  }
});

test("visible role=dialog and aria-modal overlays block gestures; hidden overlays do not", () => {
  for (const open of [false, true]) {
    for (const attr of ['role="dialog"', 'aria-modal="true"']) {
      const f = fixture({ open });
      f.doc.body.insertAdjacentHTML("beforeend", `<div class="overlay-wrapper"><div ${attr}>Overlay</div></div>`);
      const swipe = () => open ? f.swipe("aside .nav", 180, -90) : f.swipe();
      assert.equal(swipe(), false, attr);
      const wrapper = f.doc.querySelector<HTMLElement>(".overlay-wrapper")!;
      wrapper.style.visibility = "hidden";
      assert.equal(swipe(), true, attr);
      wrapper.style.display = "none";
      wrapper.style.visibility = "";
      assert.equal(swipe(), true, attr);
      assert.deepEqual(f.changes, [!open, !open]);
    }
  }
});

test("desktop and independent views (Wiki/plugin) cannot swipe open; a manually opened mobile drawer can still close", () => {
  assert.equal(fixture({ width: 1024 }).swipe(), false);
  assert.equal(fixture({ width: 1023 }).swipe(), true);
  assert.equal(fixture({ allowOpen: false }).swipe(), false);
  assert.equal(fixture({ open: true, allowOpen: false }).swipe("aside p", 180, -90), true);
});

test("multitouch anywhere, cancel, and a different touch identifier invalidate the gesture", () => {
  const f = fixture();
  f.send("main p", "touchstart", [[60, 100], [110, 100, 1]]);
  assert.equal(f.send("main p", "touchend", [], [[150, 100]]), false);
  f.send("main p", "touchstart", [[60, 100]]);
  f.send("aside p", "touchstart", [[60, 100], [110, 100, 1]], [[110, 100, 1]]);
  f.send("aside p", "touchend", [[60, 100]], [[110, 100, 1]]);
  assert.equal(f.send("main p", "touchend", [], [[150, 100]]), false);
  f.send("main p", "touchstart", [[60, 100]]);
  f.send("main p", "touchcancel", [], [[100, 100]]);
  assert.equal(f.send("main p", "touchend", [], [[150, 100]]), false);
  f.send("main p", "touchstart", [[60, 100]]);
  assert.equal(f.send("main p", "touchend", [], [[150, 100, 1]]), false);
  f.dispose();
  assert.equal(f.swipe(), false);
  assert.deepEqual(f.changes, []);
});
