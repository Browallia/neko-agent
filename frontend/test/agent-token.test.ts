import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import {
  clearAgentToken,
  isAgentTokenRejectedResponse,
  readAgentToken,
  saveAgentToken,
  throwIfAgentAuthFailed,
} from "../src/lib/agent-token.ts";

test("agent tokens migrate once and persist across sessions until cleared", (t) => {
  const first = new Window({ url: "http://localhost" });
  const next = new Window({ url: "http://localhost" });
  first.sessionStorage.setItem("agentToken", "legacy");
  Object.assign(globalThis, { localStorage: first.localStorage, sessionStorage: first.sessionStorage });
  t.after(() => {
    Reflect.deleteProperty(globalThis, "localStorage");
    Reflect.deleteProperty(globalThis, "sessionStorage");
  });

  assert.equal(readAgentToken(), "legacy");
  assert.equal(first.localStorage.getItem("agentToken"), "legacy");
  assert.equal(first.sessionStorage.getItem("agentToken"), null);
  saveAgentToken("saved");

  Object.assign(globalThis, { sessionStorage: next.sessionStorage });
  assert.equal(readAgentToken(), "saved");
  next.sessionStorage.setItem("agentToken", "stale");
  assert.equal(readAgentToken(), "saved");
  clearAgentToken();
  assert.equal(readAgentToken(), "");
  assert.equal(first.localStorage.getItem("agentToken"), null);
  assert.equal(next.sessionStorage.getItem("agentToken"), null);
});

test("only a marked 401 can reject the current agent token", (t) => {
  const browser = new Window({ url: "http://localhost" });
  Object.assign(globalThis, { localStorage: browser.localStorage, sessionStorage: browser.sessionStorage });
  t.after(() => {
    Reflect.deleteProperty(globalThis, "localStorage");
    Reflect.deleteProperty(globalThis, "sessionStorage");
  });

  let locks = 0;
  const lockSession = () => {
    locks++;
    clearAgentToken();
  };
  const rejected = new Response(null, { status: 401, headers: { "x-neko-auth": "INVALID_TOKEN" } });
  const proxyResponses = [
    new Response("<html>Sign in</html>", { status: 401, headers: { "Content-Type": "text/html" } }),
    Response.json({ detail: "请输入正确的访问令牌" }, { status: 401 }),
    new Response(null, { status: 401, headers: { "X-Neko-Auth": "other" } }),
  ];
  saveAgentToken("saved");

  for (const response of proxyResponses) {
    assert.equal(isAgentTokenRejectedResponse(response), false);
    assert.throws(() => throwIfAgentAuthFailed(response, "saved", lockSession), /网关或代理鉴权已失效.*本地令牌已保留/);
    assert.throws(() => throwIfAgentAuthFailed(response, "saved"), /网关或代理鉴权已失效/);
    assert.equal(browser.localStorage.getItem("agentToken"), "saved");
    assert.equal(locks, 0);
  }

  const success = new Response(null, { headers: { "X-Neko-Auth": "invalid_token" } });
  assert.equal(isAgentTokenRejectedResponse(success), false);
  assert.doesNotThrow(() => throwIfAgentAuthFailed(success, "saved", lockSession));
  assert.equal(isAgentTokenRejectedResponse(rejected), true);
  assert.throws(() => throwIfAgentAuthFailed(rejected, "previous", lockSession), /请输入正确的访问令牌/);
  assert.equal(browser.localStorage.getItem("agentToken"), "saved");
  assert.equal(locks, 0);

  assert.throws(() => throwIfAgentAuthFailed(rejected, "saved", lockSession), /请输入正确的访问令牌/);
  assert.equal(browser.localStorage.getItem("agentToken"), null);
  assert.equal(locks, 1);

  saveAgentToken("saved");
  assert.throws(() => throwIfAgentAuthFailed(rejected, "saved"), /请输入正确的访问令牌/);
  assert.equal(browser.localStorage.getItem("agentToken"), null);
});
