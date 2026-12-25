import assert from "node:assert/strict";
import test from "node:test";
import { createLocalThemeAssetClient } from "../src/lib/local-theme-assets.ts";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

const assetPath = "plugins/paper/theme/assets/paper.png";

test("parallel assets share a token request even if the first caller aborts", async () => {
  const token = deferred<Response>();
  let mints = 0;
  const api = async (path: string, options?: RequestInit) => {
    assert.equal(path, "plugins/themes/local-token");
    assert.equal(options?.method, "POST");
    mints++;
    return token.promise;
  };
  const sent: (string | null)[] = [];
  const client = createLocalThemeAssetClient(async (_url, options) => {
    sent.push(new Headers(options?.headers).get("Authorization"));
    return new Response();
  });
  const first = new AbortController();
  const cancelled = client.fetch(api, assetPath, { signal: first.signal });
  const other = client.fetch(api, assetPath);
  first.abort();
  token.resolve(Response.json({ token: "shared" }));
  await assert.rejects(cancelled, { name: "AbortError" });
  await other;
  assert.equal(mints, 1);
  assert.deepEqual(sent, ["Bearer shared"]);
});

test("a repeated 401 is retried only once, a 409 is passed through without retry", async () => {
  let mints = 0;
  const api = async () => Response.json({ token: `token-${++mints}` });
  const sent: (string | null)[] = [];
  let status = 401;
  const client = createLocalThemeAssetClient(async (_url, options) => {
    sent.push(new Headers(options?.headers).get("Authorization"));
    return new Response(null, { status });
  });
  await assert.rejects(client.fetch(api, assetPath), { status: 401 });
  assert.deepEqual(sent, ["Bearer token-1", "Bearer token-2"]);
  status = 409;
  await assert.rejects(client.fetch(api, assetPath), { status: 409 });
  assert.deepEqual(sent, ["Bearer token-1", "Bearer token-2", "Bearer token-3"]);
});

test("reset prevents a late token response from replacing a new session credential", async () => {
  const late = deferred<Response>();
  let signal: AbortSignal | null | undefined;
  const sent: (string | null)[] = [];
  const client = createLocalThemeAssetClient(async (_url, options) => {
    sent.push(new Headers(options?.headers).get("Authorization"));
    return new Response();
  });
  const oldRequest = client.fetch(async (_path, options) => {
    signal = options?.signal;
    return late.promise;
  }, assetPath);
  client.reset();
  assert.equal(signal?.aborted, true);
  await client.fetch(async () => Response.json({ token: "new" }), assetPath);
  late.resolve(Response.json({ token: "old" }));
  await assert.rejects(oldRequest, { name: "AbortError" });
  await client.fetch(async () => assert.fail("expected cached credential"), assetPath);
  assert.deepEqual(sent, ["Bearer new", "Bearer new"]);
});

test("local management uses a distinct in-memory credential and returns conflict details", async () => {
  const sent: (string | null)[] = [];
  const client = createLocalThemeAssetClient(async (_url, options) => {
    sent.push(new Headers(options?.headers).get("Authorization"));
    return options?.method === "DELETE" ? Response.json({ references: ["avatar"] }, { status: 409 }) : new Response();
  });
  const api = async () => Response.json({ token: "picture-read", upload_token: "picture-management" });
  await client.fetch(api, assetPath);
  const response = await client.fetch(api, "plugins/paper/theme/uploads/usr_test.png", { method: "DELETE" }, true);
  assert.equal(response.status, 409);
  assert.deepEqual(await response.json(), { references: ["avatar"] });
  assert.deepEqual(sent, ["Bearer picture-read", "Bearer picture-management"]);
});
