import { tr } from "../i18n/index.ts";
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

export function agentAuthHeaders(token: string, init?: HeadersInit): Headers {
  const headers = new Headers(init);
  const trimmed = token.trim();
  if (trimmed && !headers.has("Authorization")) headers.set("Authorization", "Bearer " + trimmed);
  return headers;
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
    throw Error(tr("请刷新页面重新连接，登录信息已保留。"));
  }
  if (token === readAgentToken()) onTokenRejected();
  throw Error(tr("请输入正确的访问口令"));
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

export class DevicePairError extends Error {
  readonly status: number | null;

  constructor(message: string, status: number | null = null) {
    super(message);
    this.name = "DevicePairError";
    this.status = status;
  }
}

export function isPairedDeviceToken(token: unknown): token is string {
  return typeof token === "string" && /^neko_dev_[A-Za-z0-9_-]{43}$/.test(token);
}

export async function redeemDevicePairCode(code: string): Promise<void> {
  if (!PAIR_CODE_PATTERN.test(code)) throw new DevicePairError(tr("配对码无效，请扫描新的二维码"), 400);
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
    throw new DevicePairError(
      response.status === 400 ? tr("配对码无效或已过期，请重新扫码") : tr("设备配对失败，请重新扫码"),
      response.status,
    );
  }
  if (!isPairedDeviceToken(result?.token)) {
    throw new DevicePairError(tr("设备未能完成验证，请重新扫码"), response.status);
  }
  saveAgentToken(result.token);
}

export async function verifyAccessToken(token: string, fetcher: typeof fetch = fetch): Promise<boolean> {
  const response = await fetcher("./api/devices", {
    method: "GET",
    headers: { Authorization: `Bearer ${token}` },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(15_000),
  });
  return response.ok;
}

export type LoginCredentialDeps = {
  redeem?: (code: string) => Promise<void>;
  verifyToken?: (token: string) => Promise<boolean>;
  saveToken?: (token: string) => void;
};

export async function submitLoginCredential(
  input: string,
  deps: LoginCredentialDeps = {},
): Promise<"paired" | "token"> {
  const raw = input.trim();
  if (!raw) throw new DevicePairError(tr("请输入访问口令或 8 位配对码"), 400);
  const redeem = deps.redeem ?? redeemDevicePairCode;
  const verifyToken = deps.verifyToken ?? verifyAccessToken;
  const saveToken = deps.saveToken ?? saveAgentToken;
  const code = normalizePairCode(raw);
  if (code) {
    try {
      await redeem(code);
      return "paired";
    } catch (error) {
      const pairError = error instanceof DevicePairError ? error : null;
      // An 8-character explicit AGENT_TOKEN (e.g. "password") matches [A-Z2-7]{8}.
      // When pairing rejects the code with 400, fall back to verifying raw as a master/device token.
      if (pairError?.status === 400) {
        try {
          if (await verifyToken(raw)) {
            saveToken(raw);
            return "token";
          }
        } catch {
          // Keep the original pairing error if fallback verification cannot complete.
        }
      }
      throw error;
    }
  }
  saveToken(raw);
  return "token";
}
