import assert from "node:assert/strict";
import test from "node:test";
import { createPwaInstall } from "../src/lib/pwa-install.ts";

function setup({ standalone = false, safariStandalone = false, desktop = true } = {}) {
  const displayMode = Object.assign(new EventTarget(), { matches: standalone });
  const win = Object.assign(new EventTarget(), {
    matchMedia: (query: string) =>
      query === "(display-mode: standalone)" ? displayMode : { matches: desktop },
    navigator: { standalone: safariStandalone },
  });
  return { win, displayMode, install: createPwaInstall(win as unknown as Window) };
}

test("beforeinstallprompt triggers one native prompt and waits for the user's choice", async () => {
  const { win, install } = setup();
  let calls = 0;
  const { promise: userChoice, resolve } = Promise.withResolvers<{ outcome: "dismissed" }>();
  const event = Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
    prompt: async () => { calls++; },
    userChoice,
  });
  assert.equal(win.dispatchEvent(event), false);
  assert.equal(install.getStatus(), "prompt");
  const result = install.requestInstall();
  assert.equal(calls, 1);
  assert.equal(await install.requestInstall(), undefined);
  resolve({ outcome: "dismissed" });
  assert.equal(await result, "dismissed");
  assert.equal(await install.requestInstall(), "guide");
  assert.equal(calls, 1);
});

test("appinstalled clears the pending event and hides the entry", async () => {
  const { win, install } = setup();
  const statuses: string[] = [];
  const unsubscribe = install.subscribe(() => statuses.push(install.getStatus()));
  win.dispatchEvent(new Event("beforeinstallprompt", { cancelable: true }));
  win.dispatchEvent(new Event("appinstalled"));
  assert.deepEqual(statuses, ["prompt", "installed"]);
  assert.equal(await install.requestInstall(), undefined);
  unsubscribe();
});

test("standalone mode hides the entry for both display mode and Safari", async () => {
  const { displayMode, install } = setup({ standalone: true });
  assert.equal(install.getStatus(), "installed");
  assert.equal(await install.requestInstall(), undefined);
  const statuses: string[] = [];
  install.subscribe(() => statuses.push(install.getStatus()));
  displayMode.matches = false;
  displayMode.dispatchEvent(new Event("change"));
  assert.deepEqual(statuses, ["guide"]);
  assert.equal(setup({ safariStandalone: true }).install.getStatus(), "installed");
});

test("absence or failure of a native prompt falls back to the manual guide", async () => {
  const { win, install } = setup();
  assert.equal(install.getStatus(), "guide");
  assert.equal(await install.requestInstall(), "guide");
  win.dispatchEvent(Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
    prompt: async () => { throw Error("prompt unavailable"); },
  }));
  assert.equal(await install.requestInstall(), "guide");
});

test("the desktop control leaves the browser's mobile install promotion alone", () => {
  const { win, install } = setup({ desktop: false });
  assert.equal(win.dispatchEvent(new Event("beforeinstallprompt", { cancelable: true })), true);
  assert.equal(install.getStatus(), "guide");
});
