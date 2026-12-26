import { useEffect, useRef, useState, type FormEvent } from "react";
import { MonitorSmartphone } from "lucide-react";

import type { SubscribeEvents } from "../hooks/use-events";
import {
  browserPairingEndpoint,
  copyPairingLink,
  pairingEndpoints,
  pairingLink,
  remainingPairSeconds,
  selectPairingEndpoint,
  type PairingEndpoint,
} from "../lib/device-pairing";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { QrCode } from "./qr-code";
import "./devices-dialog.css";

type Api = (path: string, options?: RequestInit) => Promise<Response>;
type Client = { key: string; name: string; last_seen_at: number; tabs: number };
type Device = Client & { id: string; alias: string; online: boolean };
type DeviceList = {
  auth_mode: "token" | "lan" | "local_only";
  token_source?: "auto" | "explicit" | "lan_legacy" | "none";
  bind_host: string;
  listen_restricted: boolean;
  lan_reachable?: boolean;
  current_key: string | null;
  endpoints: PairingEndpoint[];
  devices: Device[];
  active_clients: Client[];
};
type PairCode = { code: string; expires_at: number };

const ADDRESS_KEY = "nekoPairAddress";
const endpointScope = {
  lan: "同一 Wi-Fi 或局域网",
  vpn: "同一私有网络",
  remote: "远程访问",
  configured: "自定义地址",
  browser: "当前访问",
};

export function SidebarDevicesButton({ count, onClick }: { count?: number | null; onClick: () => void }) {
  const status = count === undefined ? "连接中" : count === null ? "重连中" : `${count} 在线`;
  const label = `设备 · ${status}`;
  return (
    <button type="button" className="sidebar-footer-row sidebar-devices" data-neko-protected="device-pairing" aria-label={label} title={label}
      aria-haspopup="dialog" onClick={onClick}>
      <MonitorSmartphone className="sidebar-devices-icon" size={16} aria-hidden="true" />
      <span className="sidebar-devices-count" aria-hidden="true">
        {count == null ? "…" : count > 99 ? "99+" : count}
      </span>
    </button>
  );
}

function usePairCode(enabled: boolean, api: Api, subscribe: SubscribeEvents) {
  const [pair, setPair] = useState<PairCode>();
  const [now, setNow] = useState(Date.now);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    if (!enabled) {
      setPair(undefined);
      return;
    }
    const abort = new AbortController();
    let code: PairCode | undefined;
    let rotating = false;
    let checking = false;

    async function post(path: string, body: object) {
      return (await api(path, {
        method: "POST", body: JSON.stringify(body), signal: abort.signal,
        headers: { "Content-Type": "application/json" },
      })).json();
    }

    async function rotate(reason?: "used" | "expired") {
      if (rotating || abort.signal.aborted) return;
      rotating = true;
      setPending(true);
      setError("");
      setMessage("");
      try {
        const { code: nextCode, ttl_seconds } = await post("devices/pair-code", { replace_code: code?.code });
        const receivedAt = Date.now();
        const next: PairCode = { code: nextCode, expires_at: receivedAt / 1000 + ttl_seconds };
        if (abort.signal.aborted) return;
        code = next;
        setNow(receivedAt);
        setPair(next);
        if (reason === "used") setMessage("新设备已接入，二维码已刷新");
        if (reason === "expired") setMessage("配对码已更新");
      } catch (error) {
        if (!abort.signal.aborted) {
          setPair(undefined);
          setError(error instanceof Error ? error.message : "生成配对码失败");
        }
      } finally {
        rotating = false;
        if (!abort.signal.aborted) setPending(false);
      }
    }

    async function check() {
      if (rotating || checking || !code) return;
      checking = true;
      const queried = code;
      try {
        const { status } = await post("devices/pair-code/status", { code: queried.code });
        if (code === queried && !rotating && (status === "used" || status === "expired")) {
          code = undefined;
          setPair(undefined);
          await rotate(status);
        }
      } catch {
        // Retry status on the next poll. The local countdown hides expired codes.
      } finally {
        checking = false;
      }
    }

    refresh.current = () => void rotate();
    const unsubscribe = subscribe(event => {
      if (event.type === "sync" || (event.type === "devices" && event.pair_changed)) void check();
    });
    const poll = window.setInterval(() => void check(), 5000);
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    void rotate();
    return () => {
      abort.abort();
      unsubscribe();
      window.clearInterval(poll);
      window.clearInterval(tick);
      refresh.current = () => {};
    };
  }, [enabled, api, subscribe]);
  return { pair, now, pending, message, error, refresh };
}

export function DevicesDialog({ api, subscribe, onDismiss, openPlugins, openDoctor }: {
  api: Api; subscribe: SubscribeEvents; onDismiss: () => void; openPlugins: () => void; openDoctor: () => void;
}) {
  const [data, setData] = useState<DeviceList>();
  const [loadError, setLoadError] = useState("");
  const [changeError, setChangeError] = useState("");
  const [preferred, setPreferred] = useState("");
  const [copy, setCopy] = useState<{ url: string; message: string }>();
  const [editing, setEditing] = useState<{ id: string; alias: string }>();
  const [confirm, setConfirm] = useState<string>();
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const reload = useRef<() => void>(() => {});
  useEffect(() => {
    const abort = new AbortController();
    let running = false;
    let dirty = false;
    async function load() {
      if (running) {
        dirty = true;
        return;
      }
      running = true;
      try {
        const result: DeviceList = await (await api("devices", { signal: abort.signal })).json();
        if (!abort.signal.aborted) {
          setData(result);
          setLoadError("");
        }
      } catch (error) {
        if (!abort.signal.aborted) setLoadError(error instanceof Error ? error.message : "设备列表加载失败");
      } finally {
        running = false;
        if (dirty && !abort.signal.aborted) {
          dirty = false;
          void load();
        }
      }
    }
    reload.current = () => void load();
    const unsubscribe = subscribe(event => {
      if (event.type === "devices" || event.type === "sync" || event.type === "plugins") void load();
    });
    void load();
    return () => { abort.abort(); unsubscribe(); };
  }, [api, subscribe]);

  const browserEndpoint = browserPairingEndpoint(window.location.href);
  const endpoints = data ? pairingEndpoints(data.endpoints, data.auth_mode, browserEndpoint) : [];
  const endpoint = selectPairingEndpoint(
    endpoints,
    browserEndpoint?.url,
    preferred,
    localStorage.getItem(ADDRESS_KEY) ?? undefined,
  );
  const { pair, now, pending, message, error, refresh } = usePairCode(
    Boolean(endpoint && data?.auth_mode === "token"), api, subscribe,
  );
  const seconds = pair ? remainingPairSeconds(pair.expires_at, now) : 0;
  const secondsLabel = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const url = endpoint && (data?.auth_mode !== "token" || (pair && seconds && !pending))
    ? pairingLink(endpoint.url, data?.auth_mode === "token" ? pair?.code : undefined) : "";
  const paired = data?.devices ?? [];
  const clients = [
    ...paired.map(device => ({ ...device, device })),
    ...(data?.active_clients ?? []).map(client => ({ ...client, online: true, device: undefined })),
  ].sort((a, b) => Number(b.online) - Number(a.online)
    || Number(b.key === data?.current_key) - Number(a.key === data?.current_key)
    || b.last_seen_at - a.last_seen_at);
  const remote = data?.endpoints.find(item => item.scope === "remote");

  async function change(device: Device, method: "PATCH" | "DELETE", event?: FormEvent) {
    event?.preventDefault();
    if (busy) return;
    setBusy(true);
    setChangeError("");
    try {
      await api("devices/" + encodeURIComponent(device.id), {
        method,
        ...(method === "PATCH" && editing ? {
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ alias: editing.alias }),
        } : {}),
      });
      setEditing(undefined);
      setConfirm(undefined);
      reload.current();
    } catch (error) {
      setChangeError(error instanceof Error ? error.message : "设备操作失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <ModalDialog className="devices-dialog" data-neko-protected="device-pairing" sheet aria-labelledby="devices-title" onDismiss={onDismiss}>
      <header className="devices-dialog-head" data-sheet-header>
        <SheetHandle />
        <h2 id="devices-title">设备与连接</h2>
        <DialogClose label="关闭设备与连接" />
      </header>
      <div className="devices-dialog-body">
        {loadError && <p role="alert">{loadError} <button type="button" className="pill" onClick={() => reload.current()}>重试</button></p>}
        {!data && !loadError && <p role="status">正在加载设备与连接…</p>}
        {data && (
          <>
            <section className="devices-connect" aria-labelledby="devices-connect-title">
              <h3 id="devices-connect-title">扫码连接新设备</h3>
              {!endpoint && <>
                <p className="devices-note">{browserEndpoint && data.auth_mode !== "token"
                  ? "当前网址暂不能扫码连接。请先让管理员开启访问口令保护。"
                  : data.listen_restricted
                    ? "当前仅允许本机访问，手机还不能扫码连接。可请管理员允许同一 Wi-Fi 下的设备访问，或通过远程连接插件从外网访问。"
                    : "暂时没有可供其他设备连接的网址。请联系管理员检查连接设置，或使用远程连接插件。"}</p>
                <details className="devices-note">
                  <summary>查看管理员配置方法</summary>
                  {browserEndpoint && data.auth_mode !== "token" ? <p>
                    {data.auth_mode === "lan" && <>移除 <code>AGENT_LAN</code>，或</>}配置 <code>AGENT_TOKEN</code> 以启用口令验证。
                  </p> : <p>
                    {data.listen_restricted && <>当前监听地址：<code>{data.bind_host}</code>。如需允许局域网直连，可移除 <code>HOST=127.0.0.1</code> 或改为 <code>HOST=0.0.0.0</code>。</>}
                    如需远程访问，请检查 <code>NEKO_PUBLIC_URL</code> 或远程连接插件的设置。
                  </p>}
                </details>
              </>}
              {endpoint && (
                <>
                  <label className="devices-address">
                    <span>连接地址</span>
                    <select value={endpoint.url} onChange={event => {
                      setPreferred(event.target.value);
                      setCopy(undefined);
                      localStorage.setItem(ADDRESS_KEY, event.target.value);
                    }}>
                      {endpoints.map(item => <option key={item.url} value={item.url}>
                        {endpointScope[item.scope]} · {item.label}{item.ephemeral ? "（临时）" : ""}
                      </option>)}
                    </select>
                  </label>
                  {url && <>
                    <QrCode url={url} className="devices-qr" label="设备连接二维码" />
                    <div className="devices-link">
                      <input ref={input} aria-label="设备连接链接" value={url} readOnly />
                      <button type="button" className="pill" onClick={async () => {
                        if (!input.current) return;
                        try {
                          await copyPairingLink(input.current);
                          setCopy({ url, message: "链接已复制" });
                        } catch {
                          setCopy({ url, message: "请选择并手动复制链接" });
                        }
                      }}>复制链接</button>
                    </div>
                    {copy?.url === url && <small role="status">{copy.message}</small>}
                  </>}
                  {data.auth_mode === "token" ? (
                    <div className="devices-pair-status">
                      <small>{pending ? "正在生成配对码…" : seconds ? `一次性配对码 · 剩余 ${secondsLabel}` : "配对码不可用"}</small>
                      <button type="button" className="pill" disabled={pending} onClick={() => refresh.current()}>换一个</button>
                    </div>
                  ) : <>
                    <p className="devices-note">同一局域网内的设备可直接连接，无需口令。</p>
                    <details className="devices-note"><summary>查看管理员配置方法</summary>
                      <p>移除 <code>AGENT_LAN</code> 可恢复自动生成的访问口令与扫码配对。</p>
                    </details>
                  </>}
                  {message && <small role="status">{message}</small>}
                  {error && <small role="alert">{error}</small>}
                </>
              )}
            </section>
            <section className="devices-list" aria-labelledby="devices-list-title">
              <h3 id="devices-list-title">在线与已配对设备</h3>
              {changeError && <p role="alert">{changeError}</p>}
              {clients.length ? <ul>{clients.map(({ key, name, tabs, last_seen_at, online, device }) => (
                <li key={key}>
                  <div className="devices-client">
                    <span className="sidebar-devices-dot" data-status={online ? "online" : "offline"} />
                    <div>
                      <strong>{device?.alias || name}{key === data.current_key && <small> · 当前</small>}</strong>
                      <small>{online ? (tabs > 1 ? `在线 · ${tabs} 个标签页` : "在线") :
                        `最近活跃 ${new Date(last_seen_at * 1000).toLocaleString()}`}</small>
                    </div>
                    {device && <>
                      <button type="button" className="pill" disabled={busy} onClick={() => {
                        setEditing({ id: device.id, alias: device.alias }); setConfirm(undefined); setChangeError("");
                      }}>重命名</button>
                      <button type="button" className="pill" disabled={busy} onClick={() => {
                        setConfirm(device.id); setEditing(undefined); setChangeError("");
                      }}>移除</button>
                    </>}
                  </div>
                  {device && editing?.id === device.id && <form className="devices-link" onSubmit={event => void change(device, "PATCH", event)}>
                    <input aria-label="设备备注名" placeholder={name} maxLength={40} value={editing.alias}
                      onChange={event => setEditing({ id: device.id, alias: event.target.value })} />
                    <button className="pill" disabled={busy}>保存</button>
                    <button className="pill" type="button" disabled={busy} onClick={() => setEditing(undefined)}>取消</button>
                  </form>}
                  {device && confirm === device.id && <div className="devices-pair-status">
                    <small>移除会立即断开该设备，重新连接需再次扫码。</small>
                    <button className="pill" type="button" disabled={busy} onClick={() => void change(device, "DELETE")}>确认移除</button>
                    <button className="pill" type="button" disabled={busy} onClick={() => setConfirm(undefined)}>取消</button>
                  </div>}
                </li>
              ))}</ul> : <p className="devices-note">暂无在线或已配对设备</p>}
            </section>
            <div className="devices-remote">
              <small>{remote ? `已通过 ${remote.label} 开启跨网访问` : "跨网访问可通过 Tailscale 或 Cloudflare 插件开启"}</small>
              <button className="pill" type="button" onClick={openPlugins}>{remote ? "管理插件" : "前往插件"}</button>
            </div>
          </>
        )}
        <button type="button" className="pill batch-doctor-entry" aria-haspopup="dialog" onClick={openDoctor}>系统一键体检</button>
      </div>
    </ModalDialog>
  );
}
