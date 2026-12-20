export function localMarkdownPath(value: string): string | undefined {
  if (!/\.md$/i.test(value) || /[\u0000-\u001f\u007f\\]/.test(value))
    return;
  if (value.startsWith("//") || /^[a-z][a-z\d+.-]*:/i.test(value))
    return;
  return /^(?:\/|~\/|\.{1,2}\/)|^[^/:]+\/|^[^/:]+\.md$/i.test(value)
    ? value
    : undefined;
}

export function markdownLinkPath(href: string) {
  try {
    return localMarkdownPath(decodeURIComponent(href));
  } catch {
    return undefined;
  }
}

type TextPart = { text: string; path?: string };

// Match one unquoted path at a time, keeping adjacent punctuation in the prose.
const pathPunctuation = "[\\s<>\"'`\\[\\]()，。；！？、：（）【】《》「」『』“”‘’,;!?:]";
const barePath = new RegExp(
  "(?<![\\w./~@%?&#=+\\\\-])(?:/(?!/)|~/|\\.{1,2}/|(?=[a-z\\d_-]))" +
    "[^" + pathPunctuation.slice(1, -1) + "]*?\\.md" +
    "(?=$|" + pathPunctuation + "|\\.(?![\\w./]))",
  "gi",
);

export function splitMarkdownPaths(text: string): TextPart[] {
  if (!/\.md\b/i.test(text)) return [{ text }];
  const parts: TextPart[] = [];
  let start = 0;
  for (const match of text.matchAll(barePath)) {
    const path = localMarkdownPath(match[0]);
    if (!path) continue;
    if (match.index > start) parts.push({ text: text.slice(start, match.index) });
    parts.push({ text: path, path });
    start = match.index + path.length;
  }
  if (start < text.length) parts.push({ text: text.slice(start) });
  return parts;
}
