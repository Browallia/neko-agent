import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { clearMediaCache, useMediaURL, type MediaApi } from "../src/lib/media-cache.ts";

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });

function setup(t: TestContext, api: MediaApi) {
  clearMediaCache();
  const container = document.createElement("div");
  const root = createRoot(container);
  function Preview({ path }: { path: string }) {
    const { url, error, unavailable, retry } = useMediaURL(path, api);
    return createElement("button", { onClick: retry, disabled: unavailable, "data-url": url }, error);
  }
  t.after(() => { act(() => root.unmount()); clearMediaCache(); });
  return {
    container,
    render: (...paths: string[]) => act(async () => root.render(paths.map((path, index) =>
      createElement(Preview, { key: index + path, path }),
    ))),
  };
}

test("concurrent consumers share a request and clearing revokes mounted URLs without refetching", async t => {
  const api = t.mock.fn<MediaApi>(async () => new Response("image"));
  const revoke = t.mock.method(URL, "revokeObjectURL");
  const { container, render } = setup(t, api);
  await render("media/img_a", "media/img_a");
  assert.equal(api.mock.callCount(), 1);
  assert.equal(api.mock.calls[0].arguments[1]?.cache, "no-cache");
  assert.equal(container.querySelectorAll("[data-url]").length, 2);
  await act(async () => clearMediaCache());
  assert.equal(revoke.mock.callCount(), 2);
  assert.equal(container.querySelectorAll("[data-url]").length, 0);
  assert.equal(api.mock.callCount(), 1);
});

test("removing the last consumer aborts a fetch; failed requests can retry while 404 is terminal", async t => {
  let signal: AbortSignal | null | undefined;
  let tries = 0;
  const api = t.mock.fn<MediaApi>(async (path, options) => {
    if (path === "media/slow") {
      signal = options?.signal;
      return new Promise<Response>((_, reject) => signal?.addEventListener("abort", () => reject(Error("aborted"))));
    }
    if (path === "media/gone") return new Response(null, { status: 404 });
    return ++tries === 1 ? new Response(null, { status: 503 }) : new Response("ok");
  });
  const { container, render } = setup(t, api);
  await render("media/slow", "media/slow");
  await render("media/slow");
  assert.equal(signal?.aborted, false);
  await render("media/temporary", "media/gone");
  assert.equal(signal?.aborted, true);
  const [retry, gone] = container.querySelectorAll("button");
  assert.match(gone.textContent!, /图片已清理/);
  assert.equal(gone.disabled, true);
  await act(async () => retry.click());
  assert.ok(retry.dataset.url);
  assert.equal(tries, 2);
});

for (const [count, size] of [[33, 1], [2, 25 * 1024 * 1024]]) {
  test(`LRU evicts when ${count === 33 ? "entry" : "byte"} capacity is exceeded`, async t => {
    const data = new Blob([new Uint8Array(size)]);
    const api = t.mock.fn<MediaApi>(async () => ({ ok: true, blob: async () => data }) as Response);
    const { render } = setup(t, api);
    for (let i = 0; i < count; i++) await render(`media/item-${i}`);
    await render(`media/item-${count - 1}`);
    assert.equal(api.mock.callCount(), count);
    await render("media/item-0");
    assert.equal(api.mock.callCount(), count + 1);
  });
}
