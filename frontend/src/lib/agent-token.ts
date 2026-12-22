const TOKEN_KEY = "agentToken";

export function readAgentToken(): string {
  const saved = localStorage.getItem(TOKEN_KEY);
  if (saved) return saved;
  const legacy = sessionStorage.getItem(TOKEN_KEY);
  if (legacy) saveAgentToken(legacy);
  return legacy || "";
}

export function saveAgentToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
  sessionStorage.removeItem(TOKEN_KEY);
}

export function clearAgentToken(): void {
  localStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(TOKEN_KEY);
}

export function isAgentTokenRejectedResponse(response: Response): boolean {
  return response.status === 401 && response.headers.get("X-Neko-Auth")?.toLowerCase() === "invalid_token";
}

export function throwIfAgentAuthFailed(
  response: Response,
  token: string,
  onTokenRejected = clearAgentToken,
): void {
  if (response.status !== 401) return;
  if (!isAgentTokenRejectedResponse(response)) {
    throw Error("网关或代理鉴权已失效，请刷新页面重连（本地令牌已保留）");
  }
  if (token === readAgentToken()) onTokenRejected();
  throw Error("请输入正确的访问令牌");
}

const CLIENT_ID_KEY = "nekoClientId";
export function nekoClientId(): string {
  const saved = localStorage.getItem(CLIENT_ID_KEY);
  if (saved && /^[A-Za-z0-9_-]{1,64}$/.test(saved)) return saved;
  // getRandomValues also works when the Hub is accessed over LAN HTTP.
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  localStorage.setItem(CLIENT_ID_KEY, id);
  return id;
}

export function browserDevice(ua = navigator.userAgent, touchPoints = navigator.maxTouchPoints) {
  const [platform, label] =
    /iPad/.test(ua) || (/Macintosh/.test(ua) && touchPoints > 1) ? ["ipados", "iPad"]
    : /iPhone|iPod/.test(ua) ? ["ios", "iPhone"]
    : /Android/.test(ua) ? ["android", "Android"]
    : /Windows/.test(ua) ? ["windows", "Windows"]
    : /Macintosh/.test(ua) ? ["macos", "Mac"]
    : /Linux/.test(ua) ? ["linux", "Linux"]
    : ["other", "Web"];
  const browser =
    /Edg(?:A|iOS)?\//.test(ua) ? "Edge"
    : /Firefox\/|FxiOS\//.test(ua) ? "Firefox"
    : /Chrome\/|CriOS\//.test(ua) ? "Chrome"
    : /Safari\//.test(ua) ? "Safari"
    : "Browser";
  return { platform, name: `${label} / ${browser}` };
}

export function takePairCode(location: { href: string }, history: Pick<History, "replaceState" | "state">): string | null {
  const url = new URL(location.href);
  const codes = url.searchParams.getAll("pair");
  if (!codes.length) return null;
  url.searchParams.delete("pair");
  history.replaceState(history.state, "", url.pathname + url.search + url.hash);
  return codes.length === 1 ? codes[0] : "";
}

export const PAIR_CODE_PATTERN = /^[A-Z2-7]{8}$/;

export function normalizePairCode(value: string): string | null {
  const normalized = value.trim().toUpperCase();
  return PAIR_CODE_PATTERN.test(normalized) ? normalized : null;
}

export async function redeemDevicePairCode(code: string): Promise<void> {
  if (!PAIR_CODE_PATTERN.test(code)) throw Error("配对码无效，请扫描新的二维码");
  const response = await fetch("./api/devices/pair", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Neko-Client-Id": nekoClientId() },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15_000),
    body: JSON.stringify({ code, ...browserDevice() }),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Error(typeof result?.detail === "string" ? result.detail : "设备配对失败，请重新扫码");
  }
  if (typeof result?.token !== "string" || !/^neko_dev_[A-Za-z0-9_-]{43}$/.test(result.token)) {
    throw Error("未收到有效设备令牌，请重新扫码");
  }
  saveAgentToken(result.token);
}
