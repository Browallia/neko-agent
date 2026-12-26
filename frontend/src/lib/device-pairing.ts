import { tr } from "../i18n/index.ts";
export type PairingEndpoint = {
  url: string;
  label: string;
  scope: "lan" | "vpn" | "remote" | "configured" | "browser";
  ephemeral?: boolean;
};

function isDisallowedPairingHost(host: string): boolean {
  if (
    host === "localhost"
    || host.endsWith(".localhost")
    || host === "::1"
    || host === "::"
    || host === "::ffff:0:0"
    || /^(?:0|127)\./.test(host)
    || /^169\.254\./.test(host)
    || /^198\.(?:18|19)\./.test(host)
    || /^fe[89ab][0-9a-f]:/.test(host)
    || /^::ffff:7f[0-9a-f]{2}:[0-9a-f]{1,4}$/.test(host)
    || /^::ffff:a9fe:[0-9a-f]{1,4}$/.test(host)
    || /^::ffff:c61[23]:[0-9a-f]{1,4}$/.test(host)
  ) {
    return true;
  }
  return false;
}

export function browserPairingEndpoint(href: string): PairingEndpoint | undefined {
  let address: URL;
  try {
    address = new URL(".", href);
  } catch {
    return undefined;
  }
  if (
    (address.protocol !== "http:" && address.protocol !== "https:")
    || address.username
    || address.password
  ) {
    return undefined;
  }
  const host = address.hostname.toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, "");
  if (!host || isDisallowedPairingHost(host)) return undefined;
  const subpath = address.pathname === "/" ? "" : address.pathname.replace(/\/+$/, "");
  return { url: address.href, label: `${address.host}${subpath}`, scope: "browser" };
}

export function pairingEndpoints(
  endpoints: PairingEndpoint[],
  authMode: "token" | "lan" | "local_only",
  browser?: PairingEndpoint,
): PairingEndpoint[] {
  if (authMode === "local_only") return [];
  if (authMode !== "token" || !browser || endpoints.some(item => item.url === browser.url)) {
    return endpoints;
  }
  return [...endpoints, browser];
}

export function selectPairingEndpoint(
  endpoints: PairingEndpoint[],
  currentUrl?: string,
  preferred?: string,
  saved?: string,
): PairingEndpoint | undefined {
  return (
    endpoints.find(item => item.url === preferred)
    ?? endpoints.find(item => item.url === currentUrl)
    ?? endpoints.find(item => item.url === saved)
    ?? endpoints[0]
  );
}

export function pairingLink(endpoint: string, code?: string): string {
  const url = new URL(endpoint);
  if (code) url.searchParams.set("pair", code);
  return url.href;
}

export async function copyPairingLink(input: HTMLInputElement) {
  try {
    await navigator.clipboard.writeText(input.value);
  } catch {
    input.focus();
    input.select();
    input.setSelectionRange(0, input.value.length);
    if (!document.execCommand("copy")) throw Error(tr("请选择并手动复制链接"));
  }
}

export function remainingPairSeconds(expiresAt: number, now: number): number {
  return Math.max(0, Math.ceil(expiresAt - now / 1000));
}
