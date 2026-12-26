import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test, { type TestContext } from "node:test";
import { Window } from "happy-dom";
import { act, createElement } from "react";
import type { PendingItem } from "../src/lib/pending-inbox.ts";

const window = new Window();
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import("react-dom/client");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "../lib/pending-inbox" ? specifier + ".ts" : specifier, context);
  },
});
const { usePendingInbox } = await import("../src/hooks/use-pending-inbox.ts");
loader.deregister();

function setup(t: TestContext) {
  const root = createRoot(window.document.createElement("div"));
  t.after(() => act(() => root.unmount()));
  const timers = new Map<number, { run: () => void; delay: number }>();
  let nextTimer = 0;
  t.mock.method(window, "setTimeout", (run: () => void, delay: number) => {
    timers.set(++nextTimer, { run, delay });
    return nextTimer;
  });
  t.mock.method(window, "clearTimeout", (id: number) => { timers.delete(id); });

  const requests: { path: string; resolve: (response: Response) => void }[] = [];
  const api = (path: string) => new Promise<Response>(resolve => { requests.push({ path, resolve }); });
  const subscribe = () => () => {};
  let inbox!: ReturnType<typeof usePendingInbox>;
  function View() {
    inbox = usePendingInbox(true, api, subscribe);
    return null;
  }
  return {
    requests,
    render: () => act(async () => root.render(createElement(View))),
    get inbox() { return inbox; },
    delays: () => [...timers.values()].map(timer => timer.delay),
    async runTimer(delay: number) {
      const entry = [...timers].find(([, timer]) => timer.delay === delay);
      assert.ok(entry, `expected timer for ${delay}ms`);
      timers.delete(entry[0]);
      await act(async () => { entry[1].run(); });
    },
    async respond(index: number, items: PendingItem[], proposal_count = 0, count = items.length) {
      await act(async () => requests[index].resolve(Response.json({ items, count, proposal_count })));
    },
  };
}

const decision = (id: number, state_version = 1): PendingItem => ({
  kind: "decision", item_uid: `decision:${id}:test`, message_id: id, state_version,
  created_at: "", decision: { status: "pending", questions: [] },
});

test("direct apply discards an in-flight snapshot and filters older pending versions on refresh", async t => {
  const view = setup(t);
  const item = decision(4);
  await view.render();
  await view.runTimer(40);
  await view.respond(0, [item], 1);
  await act(async () => view.inbox.refresh());
  await view.runTimer(40);

  await act(async () => view.inbox.apply({ item_uid: item.item_uid, state_version: 2, status: "resolved" }));
  await view.respond(1, [item], 2);
  assert.deepEqual(view.inbox.items, []);
  assert.equal(view.inbox.proposal_count, 1);

  await view.runTimer(40);
  await view.respond(2, [item, decision(4, 2)], 3);
  assert.deepEqual(view.inbox.items, []);
  assert.equal(view.inbox.proposal_count, 3);

  await act(async () => view.inbox.refresh());
  await view.runTimer(40);
  const reopened = decision(4, 3);
  await view.respond(3, [reopened]);
  assert.deepEqual(view.inbox.items, [reopened]);
});

test("an approval still pending on a slower server does not restart the expiry timer", async t => {
  const view = setup(t);
  const item = {
    kind: "approval", item_uid: "approval:slow", state_version: 1,
    created_at: "", approval: { expires_at: new Date(Date.now() - 10_000).toISOString() },
  } as PendingItem;
  await view.render();
  await view.runTimer(40);
  await view.respond(0, [item]);
  await view.runTimer(1000);
  assert.equal(view.inbox.receipts[item.item_uid].status, "expired");
  await view.runTimer(40);
  await view.respond(1, [item]);
  assert.deepEqual(view.inbox.items, []);
  assert.deepEqual(view.delays(), []);
});

test("items repeated across pending pages keep their newest version", async t => {
  const view = setup(t);
  const firstPage = Array.from({ length: 100 }, (_, index) => decision(index + 1));
  firstPage[0] = decision(1, 3);
  await view.render();
  await view.runTimer(40);
  await view.respond(0, firstPage, 0, 103);
  assert.equal(view.requests[1].path, "pending-decisions?offset=100");
  await view.respond(1, [decision(1, 2), decision(2, 2), decision(101)], 0, 103);
  assert.equal(view.inbox.items.length, 101);
  assert.equal(view.inbox.items.find(item => item.message_id === 1)?.state_version, 3);
  assert.equal(view.inbox.items.find(item => item.message_id === 2)?.state_version, 2);
});
