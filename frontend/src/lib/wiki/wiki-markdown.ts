import { tr } from "../../i18n/index.ts";
import MarkdownIt, { type Token } from "markdown-it";
import { markdownLinkPath } from "../markdown-artifacts";
import { isWebLink, isWikiPageLink } from "../markdown-links";

const parser = new MarkdownIt({ html: false, linkify: true }).disable("image");
parser.linkify.set({ fuzzyLink: false, fuzzyEmail: false });
parser.validateLink = (url) => isWebLink(url) || isWikiPageLink(url) || Boolean(markdownLinkPath(url));

export const WIKI_LINK = /^\[\[([^\[\]|\n]+?)(?:\|([^\[\]\n]+?))?\]\]/;
const CALLOUT = /^\[!(note|tip|warning|danger|quote)\]([+-])?[ \t]*([^\n]*)(?:\n|$)/i;
const calloutTitles: Record<string, string> = {
  get note() { return tr("提示"); }, get tip() { return tr("技巧"); }, get warning() { return tr("注意"); }, get danger() { return tr("警告"); }, get quote() { return tr("引用"); },
};

parser.inline.ruler.before("link", "wiki_link", (state, silent) => {
  if (state.linkLevel || state.src.charCodeAt(state.pos) !== 91 || state.src.charCodeAt(state.pos + 1) !== 91) return false;
  const match = WIKI_LINK.exec(state.src.slice(state.pos, state.posMax));
  const target = match?.[1].trim();
  if (!match || !target) return false;
  if (!silent) {
    const token = state.push("wiki_link", "", 0);
    token.content = match[2]?.trim() || target;
    token.meta = { target };
  }
  state.pos += match[0].length;
  return true;
});

export type TocItem = { id: string; level: number; text: string };

export function parseWikiMarkdown(source: string, prefix = "wiki-h") {
  const env = {};
  const tokens = parser.parse(source, env);
  const toc: TocItem[] = [];
  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i];
    if (token.type === "blockquote_open") {
      const inline = tokens[i + 2];
      const match = inline?.type === "inline" && tokens[i + 1]?.type === "paragraph_open"
        ? CALLOUT.exec(inline.content) : null;
      if (match) {
        const tone = match[1].toLowerCase();
        token.meta = { wikiCallout: { tone, fold: match[2], title: match[3].trim() || calloutTitles[tone] } };
        inline.content = inline.content.slice(match[0].length);
        inline.children = parser.parseInline(inline.content, env)[0]?.children ?? [];
        if (!inline.content.trim() && tokens[i + 3]?.type === "paragraph_close") tokens.splice(i + 1, 3);
      }
    }
    if (token.type !== "heading_open") continue;
    const level = Number(token.tag[1]);
    const text = (tokens[i + 1]?.children ?? []).map((child) => child.content).join("");
    const slug = text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "").slice(0, 65);
    const id = `${prefix}-${toc.length + 1}${slug ? "-" + slug : ""}`;
    token.attrSet("id", id);
    toc.push({ id, level, text: text || tr("未命名章节") });
  }
  return { tokens, toc };
}
