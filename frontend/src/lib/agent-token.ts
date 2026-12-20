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
