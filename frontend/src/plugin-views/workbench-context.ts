import type { ComposeRequest } from "../../../docs/workbench-bridge";
export type { ComposeRequest } from "../../../docs/workbench-bridge";

export type PluginCompose = {
  pluginId: string;
  pluginName: string;
  returnHash: string;
  text: string;
  quote?: ComposeRequest["quote"];
};

export type PluginDraft = { reference?: PluginCompose; pending?: PluginCompose };
export type ComposeChoice = "attach" | "replace" | "ignore";

export function ownWorkbenchHash(route: string, hash: unknown): hash is string {
  return /^#[a-z][a-z0-9-]{1,31}$/.test(route) && typeof hash === "string" &&
    hash.length <= 512 && /^[#][a-z0-9-]+(?:[/?][A-Za-z0-9._~!$&'()*+,;=:@/?%-]*)?$/.test(hash) &&
    !/%(?![a-f0-9]{2})/i.test(hash) && (hash === route || hash.startsWith(route + "/") || hash.startsWith(route + "?"));
}

export function offerPluginCompose(draft: string, state: PluginDraft, incoming: PluginCompose, hasAttachmentsOrQuote = false) {
  if (draft || state.reference || hasAttachmentsOrQuote) return { draft, state: { ...state, pending: incoming } };
  return { draft: incoming.text, state: { reference: incoming.quote ? incoming : undefined } };
}

export function resolvePluginCompose(draft: string, state: PluginDraft, choice: ComposeChoice) {
  const { pending, reference } = state;
  if (!pending) return { draft, state };
  return {
    draft: choice === "replace" && pending.text ? pending.text : draft,
    state: { reference: choice !== "ignore" && pending.quote ? pending : reference },
  };
}

export const CHAT_TEXT_LIMIT = 1800;

export function withPluginQuote(text: string, reference?: PluginCompose, dispatchPrefix?: RegExp) {
  if (!reference?.quote) return text;
  const { label, summary } = reference.quote;
  const clean = (value: string) => value.replace(/[\s\u0000-\u001f\u007f-\u009f]+/g, " ").trim();
  const prefix = `［${clean(reference.pluginName)} · ${clean(label)}］${summary ? ` ${clean(summary)}` : ""}`;
  const chars = Array.from(prefix);
  const context = chars.length > 300 ? chars.slice(0, 299).join("") + "…" : prefix;
  // Keep the user's explicit model dispatch at the start of the message.
  const dispatch = dispatchPrefix?.exec(text)?.[0];
  const body = dispatch ? text.slice(dispatch.length).trimStart() : text;
  return `${dispatch ? dispatch.trimEnd() + " " : ""}${context}${body ? "\n\n" + body : ""}`;
}
