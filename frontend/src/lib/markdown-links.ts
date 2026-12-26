function webLinkUrl(href: string) {
  if (!/^https?:\/\/[^/?#]/i.test(href) || /[\\\s\u0000-\u001f\u007f-\u009f]/.test(href)) return undefined;
  try {
    const url = new URL(href);
    return url.hostname ? url : undefined;
  } catch {
    return undefined;
  }
}

export function isWebLink(href: string) {
  return Boolean(webLinkUrl(href));
}

export function secureWebLink(href: string) {
  const url = webLinkUrl(href);
  return Boolean(url && url.protocol === "https:" && !url.username && !url.password);
}

export function isWikiPageLink(href: string) {
  const id = /^#wiki\/page\/([1-9]\d*)$/.exec(href)?.[1];
  return id !== undefined && Number.isSafeInteger(Number(id));
}
