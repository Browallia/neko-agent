import { createElement, Fragment, type ReactNode } from "react";
import MarkdownIt, { type Token } from "markdown-it";
import { isWikiPageLink, secureWebLink } from "../lib/markdown-links";

const markdown = new MarkdownIt({ html: false, linkify: false });

function inlineTokens(text: string) {
  return markdown.parseInline(text, {})[0]?.children ?? [];
}

function headingTokens(tokens: Token[]) {
  const start = tokens.findIndex(token => token.type !== "text" || token.content.trim());
  if (tokens[start]?.type !== "strong_open") return;
  let depth = 1;
  for (let i = start + 1; i < tokens.length; i++) {
    if (tokens[i].type === "strong_open") depth++;
    else if (tokens[i].type === "strong_close" && --depth === 0) return tokens.slice(start, i + 1);
  }
}

function renderInline(tokens: Token[], links: boolean): ReactNode[] {
  const root: ReactNode[] = [];
  const stack: { token: Token; children: ReactNode[] }[] = [];
  tokens.forEach((token, key) => {
    const children = stack.at(-1)?.children ?? root;
    if (token.nesting === 1) {
      stack.push({ token, children: [] });
    } else if (token.nesting === -1) {
      const frame = stack.pop();
      if (!frame) return;
      const parent = stack.at(-1)?.children ?? root;
      const tag = frame.token.tag;
      const href = frame.token.attrGet("href");
      if (tag === "strong" || tag === "em" || tag === "s") {
        parent.push(createElement(tag === "s" ? "del" : tag, { key }, frame.children));
      } else if (tag === "a" && links && typeof href === "string" && secureWebLink(href)) {
        parent.push(<a key={key} href={href} target="_blank" rel="noopener noreferrer">{frame.children}</a>);
      } else if (tag === "a" && links && typeof href === "string" && isWikiPageLink(href)) {
        parent.push(<a key={key} href={href}>{frame.children}</a>);
      } else {
        parent.push(<Fragment key={key}>{frame.children}</Fragment>);
      }
    } else if (token.type === "code_inline") {
      children.push(<code key={key} className="memory-code">{token.content}</code>);
    } else if (token.type === "softbreak" || token.type === "hardbreak") {
      children.push(" ");
    } else if (token.type === "image") {
      // Show alt text only; never fetch an image from a memory.
      children.push(<Fragment key={key}>{renderInline(token.children ?? [], false)}</Fragment>);
    } else {
      children.push(token.content);
    }
  });
  // Preserve text even if a projected token stream ends with unclosed frames.
  while (stack.length) {
    const { children } = stack.pop()!;
    (stack.at(-1)?.children ?? root).push(<Fragment key={tokens.length + stack.length}>{children}</Fragment>);
  }
  return root;
}

/** A display-only projection. Callers must keep using the original text for writes. */
export function MemoryInlineText({ text, clamp = false, stripBullet = false, links = true, heading = false }: {
  text: string; clamp?: boolean; stripBullet?: boolean; links?: boolean; heading?: boolean;
}) {
  const tokens = inlineTokens(stripBullet ? text.replace(/^\s*[-*+] +/, "") : text);
  const title = heading ? headingTokens(tokens) : undefined;
  const content = <span className={`memory-inline-text${clamp ? " is-clamped" : ""}`}>{renderInline(title ?? tokens, links)}</span>;
  // Keep the toggle named without repeating the body visually when there's no title.
  return heading && !title ? <span className="memory-sr-only">{content}</span> : content;
}
