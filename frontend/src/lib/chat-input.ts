import { tr } from "../i18n/index.ts";
import type { ChatSubmission, Turn } from "./chat-types";

const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_MIB = 30;
const MAX_ATTACHMENT_BYTES = MAX_ATTACHMENT_MIB * 1024 * 1024;

// Decode one bitmap at a time. Never replace an image with a larger encoding.
export async function prepareImage(file: File): Promise<File> {
  if (file.size <= 4 * 1024 * 1024 || !/^image\/(jpeg|png)$/.test(file.type) ||
      typeof createImageBitmap !== "function") return file;
  let bitmap: ImageBitmap | undefined;
  let best = file;
  try {
    bitmap = await createImageBitmap(file);
    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d");
    if (!context) return file;
    for (const [edge, quality] of [[3072, .9], [2304, .84], [1600, .78]]) {
      const scale = Math.min(1, edge / Math.max(bitmap.width, bitmap.height));
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise<Blob | null>(resolve =>
        canvas.toBlob(resolve, file.type === "image/png" ? "image/webp" : "image/jpeg", quality));
      if (blob && blob.size > 0 && blob.size < best.size && blob.size <= MAX_ATTACHMENT_BYTES) {
        const extension = blob.type === "image/webp" ? "webp" : blob.type === "image/png" ? "png" : "jpg";
        best = new File([blob], file.name.replace(/\.[^.]+$/, "") + "." + extension, { type: blob.type });
        if (best.size <= 4 * 1024 * 1024) break;
      }
    }
  } catch { /* Unsupported or malformed images still go through the normal size checks. */ }
  finally { bitmap?.close(); }
  return best;
}

export function clipboardImages(data: Pick<DataTransfer, "items" | "files">): File[] {
  const images: File[] = [];
  for (const item of Array.from(data.items)) {
    if (item.kind !== "file" || !item.type.startsWith("image/")) continue;
    const file = item.getAsFile();
    if (file) images.push(file);
  }
  return images.length ? images : Array.from(data.files).filter((file) => file.type.startsWith("image/"));
}

export function appendAttachments(current: File[], chosen: File[]) {
  const valid = chosen.filter((file) => file.size > 0 && file.size <= MAX_ATTACHMENT_BYTES);
  const remaining = MAX_ATTACHMENTS - current.length;
  const files = [...current, ...valid.slice(0, remaining)];
  const warnings = [];
  if (valid.length !== chosen.length) warnings.push(tr("请选择非空且不超过 {0} MiB 的附件", MAX_ATTACHMENT_MIB));
  if (valid.length > remaining) warnings.push(tr("每条消息最多上传 {0} 个附件", MAX_ATTACHMENTS));
  return { files, warning: warnings.join("。") };
}


export async function postChat(
  api: (path: string, options: RequestInit) => Promise<Response>,
  { text, selected, attachments, reference, decisionReply, mentions }: ChatSubmission,
): Promise<Turn> {
  const pointers = mentions?.length ? mentions.map(({ kind, id }) => ({ kind, id })) : undefined;
  const form = new FormData();
  if (attachments.length) {
    const field = attachments.length === 1 ? "file" : "files";
    for (const file of attachments) form.append(field, file);
    form.append("text", text);
    form.append("provider", selected);
    if (pointers) form.append("mentions", JSON.stringify(pointers));
    if (reference) {
      form.append("reply_to", String(reference.reply_to));
      form.append("quoted_role", reference.quoted_role);
      if (reference.is_excerpt) form.append("quoted_text", reference.quoted_text);
    }
  }
  const response = await api(attachments.length ? "chat/upload" : "chat/send", {
    method: "POST",
    headers: attachments.length ? {} : { "Content-Type": "application/json" },
    body: attachments.length ? form : JSON.stringify({
      text,
      provider: selected,
      reply_to: reference?.reply_to,
      quoted_role: reference?.quoted_role,
      quoted_text: reference?.is_excerpt ? reference.quoted_text : undefined,
      decision_reply: decisionReply,
      mentions: pointers,
    }),
  });
  const { turn } = await response.json() as { turn: Turn };
  return turn;
}
