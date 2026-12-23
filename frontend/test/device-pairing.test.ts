import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import { browserDevice, nekoClientId, normalizePairCode, redeemDevicePairCode, takePairCode } from "../src/lib/agent-token.ts";
import {
  browserPairingEndpoint,
  copyPairingLink,
  pairingEndpoints,
  pairingLink,
  remainingPairSeconds,
  selectPairingEndpoint,
  type PairingEndpoint,
} from "../src/lib/device-pairing.ts";

test("proxy browser address becomes a pairing candidate with its base path", () => {
  const browser = browserPairingEndpoint("https://example.com/neko/?view=devices#connect");
  assert.deepEqual(browser, { url: "https://example.com/neko/", label: "example.com/neko", scope: "browser" });
  assert.equal(pairingLink(browser!.url, "ABCD2345"), "https://example.com/neko/?pair=ABCD2345");
  assert.equal(browserPairingEndpoint("https://example.com/")?.label, "example.com");
  assert.equal(browserPairingEndpoint("http://192.168.1.20:8123/room/next")?.url,
    "http://192.168.1.20:8123/room/");
});

test("local, link-local, fake-ip, and non-web browser addresses never become pairing candidates", () => {
  for (const host of [
    "localhost", "foo.localhost", "localhost.", "127.0.0.1", "127.42.0.2", "[::1]",
    "0.0.0.0", "0.1.2.3", "[::]", "[::ffff:127.0.0.1]", "[::ffff:0.0.0.0]",
    "169.254.1.2", "198.18.0.1", "198.19.255.1", "[fe80::1]",
    "[::ffff:169.254.1.2]", "[::ffff:198.18.0.1]",
  ]) {
    assert.equal(browserPairingEndpoint(`http://${host}:8000/`), undefined, host);
  }
  assert.equal(browserPairingEndpoint("file:///tmp/neko.html"), undefined);
  assert.equal(browserPairingEndpoint("https://user:secret@example.com/"), undefined);
});

test("auth mode gates browser candidates; current address wins without duplicating backend endpoints", () => {
  const browser = browserPairingEndpoint("https://example.com/neko/")!;
  const tunnel: PairingEndpoint = { url: "https://tunnel.example.net/", label: "Tunnel", scope: "remote" };
  assert.deepEqual(pairingEndpoints([], "token", browser), [browser]);
  assert.deepEqual(pairingEndpoints([tunnel], "lan", browser), [tunnel]);
  assert.deepEqual(pairingEndpoints([tunnel], "local_only", browser), []);

  const matching: PairingEndpoint = { ...browser, scope: "configured", label: "Configured" };
  const endpoints = pairingEndpoints([tunnel, matching], "token", browser);
  assert.deepEqual(endpoints, [tunnel, matching]);
  assert.equal(selectPairingEndpoint(endpoints, browser.url, undefined, tunnel.url), matching);
  assert.equal(selectPairingEndpoint(endpoints, browser.url, tunnel.url), tunnel);
  assert.equal(selectPairingEndpoint([tunnel, browser], browser.url, undefined, tunnel.url), browser);
});

test("normalizePairCode recognizes 8-char Base32 pairing codes and ignores full tokens", () => {
  assert.equal(normalizePairCode(" abcd2345 "), "ABCD2345");
  assert.equal(normalizePairCode("ABCD2348"), null);
  assert.equal(normalizePairCode("neko_dev_" + "a".repeat(43)), null);
  assert.equal(normalizePairCode("short"), null);
});

test("pairing links preserve a proxy base path and carry only the one-time code", () => {
  assert.equal(pairingLink("https://connect.example.net/neko/", "ABCD2345"),
    "https://connect.example.net/neko/?pair=ABCD2345");
  assert.equal(pairingLink("http://[fd00::2]:8123/"), "http://[fd00::2]:8123/");
  assert.equal(remainingPairSeconds(110, 105001), 5);
  assert.equal(remainingPairSeconds(110, 110001), 0);
});

test("pair parameters are removed synchronously, including malformed and repeated parameters", () => {
  const browser = new Window({ url: "http://localhost/neko/?pair=ABCD2345&from=share#plugins" });
  browser.history.replaceState({ keep: 1 }, "");
  assert.equal(takePairCode(browser.location, browser.history), "ABCD2345");
  assert.equal(browser.location.href, "http://localhost/neko/?from=share#plugins");
  assert.deepEqual(browser.history.state, { keep: 1 });
  assert.equal(takePairCode(browser.location, browser.history), null);

  browser.history.replaceState(null, "", "/?pair=invalid&pair=ABCD2345");
  assert.equal(takePairCode(browser.location, browser.history), "");
  assert.equal(browser.location.href, "http://localhost/");
});

test("anonymous redemption sends the durable client ID and stores only a valid device token", async t => {
  const browser = new Window({ url: "http://localhost/?pair=ABCD2345" });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(browser.location.search, "");
    assert.equal(url, "./api/devices/pair");
    assert.equal(options.headers.Authorization, undefined);
    assert.equal(options.headers["X-Neko-Client-Id"], browser.localStorage.getItem("nekoClientId"));
    assert.match(options.headers["X-Neko-Client-Id"], /^[0-9a-f]{32}$/);
    assert.equal(JSON.parse(options.body).code, "ABCD2345");
    return Response.json({ token: "neko_dev_" + "a".repeat(43) });
  });
  Object.assign(globalThis, { localStorage: browser.localStorage, sessionStorage: browser.sessionStorage });
  t.after(() => {
    Reflect.deleteProperty(globalThis, "localStorage");
    Reflect.deleteProperty(globalThis, "sessionStorage");
  });
  const code = takePairCode(browser.location, browser.history);
  await redeemDevicePairCode(code!);
  assert.equal(browser.localStorage.getItem("agentToken"), "neko_dev_" + "a".repeat(43));
  assert.equal(nekoClientId(), browser.localStorage.getItem("nekoClientId"));
  t.mock.restoreAll();
  t.mock.method(globalThis, "fetch", async () => Response.json({ detail: "配对码已过期" }, { status: 400 }));
  await assert.rejects(redeemDevicePairCode("ABCD2345"), /已过期/);
  assert.equal(browser.location.search, "");
  assert.equal(browser.localStorage.getItem("agentToken"), "neko_dev_" + "a".repeat(43));
  assert.deepEqual(browserDevice("Mozilla Macintosh Version/18.0 Safari/605.1", 5),
    { platform: "ipados", name: "iPad / Safari" });
});

test("HTTP clipboard fallback selects the pairing input and copies it", async t => {
  const input = {
    value: "http://192.168.1.2:8123/?pair=ABCD2345",
    focus() {},
    select() {},
    setSelectionRange(start: number, end: number) { assert.deepEqual([start, end], [0, this.value.length]); },
  };
  let copied = false;
  Object.assign(globalThis, { document: {
    execCommand(command: string) { copied = command === "copy"; return copied; },
  } });
  t.after(() => { Reflect.deleteProperty(globalThis, "document"); });
  await copyPairingLink(input as unknown as HTMLInputElement);
  assert.equal(copied, true);
});
