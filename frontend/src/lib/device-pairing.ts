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
    if (!document.execCommand("copy")) throw Error("请选择并手动复制链接");
  }
}

export function remainingPairSeconds(expiresAt: number, now: number): number {
  return Math.max(0, Math.ceil(expiresAt - now / 1000));
}
