export function isWebLink(href: string) {
  if (!/^https?:\/\/[^/?#]/i.test(href) || /[\\\s\u0000-\u001f\u007f-\u009f]/.test(href)) return false;
  try {
    return Boolean(new URL(href).hostname);
  } catch {
    return false;
  }
}

export function isWikiPageLink(href: string) {
  const id = /^#wiki\/page\/([1-9]\d*)$/.exec(href)?.[1];
  return id !== undefined && Number.isSafeInteger(Number(id));
}
