import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import {
  agentAuthHeaders,
  clearAgentToken,
  DevicePairError,
  isAgentTokenRejectedResponse,
  normalizePairCode,
  readAgentToken,
  saveAgentToken,
  submitLoginCredential,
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

test("agent requests omit Authorization without a token and preserve caller headers", () => {
  const initial = { "Content-Type": "application/json" };
  const anonymous = agentAuthHeaders("", initial);
  assert.equal(anonymous.has("Authorization"), false);
  assert.equal(agentAuthHeaders("   ", initial).has("Authorization"), false);
  assert.equal(anonymous.get("Content-Type"), "application/json");
  assert.equal(agentAuthHeaders("saved", initial).get("Authorization"), "Bearer saved");
  assert.equal(agentAuthHeaders("saved", { authorization: "Bearer override" }).get("Authorization"), "Bearer override");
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

test("login credential redeems 8-char pair codes and falls back for 8-char explicit tokens", async (t) => {
  const browser = new Window({ url: "http://localhost" });
  Object.assign(globalThis, { localStorage: browser.localStorage, sessionStorage: browser.sessionStorage });
  t.after(() => {
    Reflect.deleteProperty(globalThis, "localStorage");
    Reflect.deleteProperty(globalThis, "sessionStorage");
  });

  assert.equal(normalizePairCode("abcdef23"), "ABCDEF23");
  assert.equal(normalizePairCode("password"), "PASSWORD");

  // 1) Valid 8-char pairing code redeems device token without calling verifyToken.
  let redeemedCode = "";
  let verifyCalls = 0;
  const paired = await submitLoginCredential("abcdef23", {
    redeem: async (code) => {
      redeemedCode = code;
      saveAgentToken("neko_dev_" + "a".repeat(43));
    },
    verifyToken: async () => {
      verifyCalls++;
      return false;
    },
  });
  assert.equal(paired, "paired");
  assert.equal(redeemedCode, "ABCDEF23");
  assert.equal(verifyCalls, 0);
  assert.equal(readAgentToken(), "neko_dev_" + "a".repeat(43));

  // 2) 8-char explicit AGENT_TOKEN like "password" falls back when pair endpoint rejects with 400.
  clearAgentToken();
  let verifiedRaw = "";
  const fallback = await submitLoginCredential("password", {
    redeem: async () => {
      throw new DevicePairError("配对码无效或已过期，请重新扫码", 400);
    },
    verifyToken: async (token) => {
      verifiedRaw = token;
      return token === "password";
    },
  });
  assert.equal(fallback, "token");
  assert.equal(verifiedRaw, "password");
  assert.equal(readAgentToken(), "password");

  // 3) Invalid 8-char code when token verification also fails keeps error and does not save token.
  clearAgentToken();
  await assert.rejects(
    () => submitLoginCredential("badcode2", {
      redeem: async () => {
        throw new DevicePairError("配对码无效或已过期，请重新扫码", 400);
      },
      verifyToken: async () => false,
    }),
    /配对码无效或已过期/,
  );
  assert.equal(readAgentToken(), "");

  // 4) Non-400 pairing error (e.g. 429 rate limit) does not silently fall back to token verification.
  let rateLimitVerifyCalls = 0;
  await assert.rejects(
    () => submitLoginCredential("password", {
      redeem: async () => {
        throw new DevicePairError("配对尝试过多，请稍后再试", 429);
      },
      verifyToken: async () => {
        rateLimitVerifyCalls++;
        return true;
      },
    }),
    /配对尝试过多/,
  );
  assert.equal(rateLimitVerifyCalls, 0);
  assert.equal(readAgentToken(), "");

  // 5) Non-8-char token skips pairing and saves directly.
  const regular = await submitLoginCredential("my-long-master-token", {
    redeem: async () => {
      throw new Error("should not redeem");
    },
    verifyToken: async () => {
      throw new Error("should not verify");
    },
  });
  assert.equal(regular, "token");
  assert.equal(readAgentToken(), "my-long-master-token");
});
