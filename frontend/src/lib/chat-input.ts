const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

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
  if (valid.length !== chosen.length) warnings.push("请选择非空且不超过 10 MiB 的附件");
  if (valid.length > remaining) warnings.push(`每条消息最多上传 ${MAX_ATTACHMENTS} 个附件`);
  return { files, warning: warnings.join("。") };
}
