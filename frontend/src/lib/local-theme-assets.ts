import { tr } from "../i18n/index.ts";
import type { AssetApi } from "./theme-runtime.ts";

export function createLocalThemeAssetClient(fetcher: typeof fetch = fetch) {
  type Credential = { token: string; uploadToken?: string };
  let session = new AbortController();
  let credential: Credential | undefined;
  let pending: Promise<Credential> | undefined;

  function getCredential(api: AssetApi) {
    if (credential) return Promise.resolve(credential);
    if (!pending) {
      // Token acquisition belongs to this session, not to any one asset request.
      const signal = session.signal;
      pending = api("plugins/themes/local-token", { method: "POST", signal, redirect: "error" })
        .then(response => response.json()).then(({ token, upload_token }) => {
          signal.throwIfAborted();
          if (typeof token !== "string" || !token || /[^!-~]/.test(token)) throw Error(tr("无效的主题资源令牌"));
          return credential = { token, uploadToken: typeof upload_token === "string" && /^[!-~]+$/.test(upload_token) ? upload_token : undefined };
        }).finally(() => {
          if (!signal.aborted) pending = undefined;
        });
    }
    return pending;
  }

  return {
    reset() {
      session.abort();
      session = new AbortController();
      credential = pending = undefined;
    },
    async fetch(api: AssetApi, path: string, options: RequestInit = {}, manage = false) {
      const signal = options.signal ? AbortSignal.any([options.signal, session.signal]) : session.signal;
      async function attempt() {
        signal.throwIfAborted();
        const sent = await getCredential(api);
        signal.throwIfAborted();
        const headers = new Headers(options.headers);
        const token = manage ? sent.uploadToken : sent.token;
        if (!token) throw Error(tr("暂时无法管理图片，请刷新后重试"));
        headers.set("Authorization", "Bearer " + token);
        const response = await fetcher("./api/" + path, { ...options, cache: "no-store", redirect: "error", headers, signal });
        // Concurrent 401s for an old credential must not invalidate its replacement.
        if (response.status === 401 && credential === sent) credential = undefined;
        return response;
      }
      let response = await attempt();
      if (response.status === 401) {
        void response.body?.cancel().catch(() => {});
        response = await attempt();
      }
      if (!response.ok && !manage) throw Object.assign(new Error(tr("无法加载主题资源")), { status: response.status });
      return response;
    },
  };
}
