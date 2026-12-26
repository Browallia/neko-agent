import { tr } from "../i18n/index.ts";
import { useLayoutEffect, useRef, useState } from "react";
import type { WorkspaceNavSlot } from "./registry";
import { connectWorkbenchPort, isWorkbenchHello, randomBridgeToken, sandboxWorkbenchDocument, WORKBENCH_SANDBOX, type HostBridge } from "./host-bridge.ts";

export function SandboxWorkbench({ slot, bridge, signal, readAssets }: {
  slot: WorkspaceNavSlot;
  bridge: HostBridge;
  signal: AbortSignal;
  readAssets: (signal: AbortSignal) => Promise<{ js: string; css: string }>;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");
  const [attempt, setAttempt] = useState(0);
  const label = slot.label;
  const routeHash = slot.route_hash;

  useLayoutEffect(() => {
    const mount = container.current;
    if (!mount || signal.aborted) return;
    const controller = new AbortController();
    const token = randomBridgeToken();
    const nonce = randomBridgeToken();
    const iframe = document.createElement("iframe");
    iframe.title = label;
    iframe.className = "sandbox-workbench-frame";
    iframe.setAttribute("sandbox", WORKBENCH_SANDBOX);
    iframe.referrerPolicy = "no-referrer";
    iframe.hidden = true;
    // Created imperatively so a session abort can remove the frame immediately,
    // including before React commits the lock screen or next navigation.
    let timer: number | undefined;
    let connect: ((event: MessageEvent) => void) | undefined;
    const destroy = () => {
      iframe.remove();
      controller.abort();
      if (connect) window.removeEventListener("message", connect);
      window.clearTimeout(timer);
    };
    const fail = () => {
      if (controller.signal.aborted) return;
      destroy();
      setStatus("failed");
    };
    signal.addEventListener("abort", destroy, { once: true });
    setStatus("loading");
    timer = window.setTimeout(fail, 15_000);
    void readAssets(controller.signal).then(assets => {
      if (controller.signal.aborted) return;
      connect = event => {
        if (!isWorkbenchHello(event, iframe.contentWindow, token) || controller.signal.aborted) return;
        window.removeEventListener("message", connect!);
        const channel = new MessageChannel();
        iframe.contentWindow!.postMessage({ type: "neko:connect", token }, "*", [channel.port2]);
        connectWorkbenchPort(channel.port1, bridge, { ...assets, routeHash }, controller.signal, ok => {
          if (!ok) { fail(); return; }
          window.clearTimeout(timer);
          iframe.hidden = false;
          setStatus("ready");
        });
      };
      window.addEventListener("message", connect);
      let loaded = false;
      iframe.addEventListener("load", () => {
        // A sandbox cannot prevent its own document navigating in every engine.
        // Never retain a bridge for a document that replaced the bootstrap.
        if (loaded) fail();
        loaded = true;
      });
      iframe.srcdoc = sandboxWorkbenchDocument(token, nonce, location.origin);
      mount.append(iframe);
    }).catch(fail);
    return () => {
      signal.removeEventListener("abort", destroy);
      destroy();
    };
  }, [attempt, bridge, label, readAssets, routeHash, signal]);

  return <>
    {status === "loading" && <p role="status">{tr("正在加载")}{label}…</p>}
    {status === "failed" && <div role="alert"><p>{tr("页面加载失败，请重试")}</p>
      <button type="button" onClick={() => setAttempt(n => n + 1)}>{tr("重试")}</button></div>}
    <div className="sandbox-workbench" ref={container} />
  </>;
}
