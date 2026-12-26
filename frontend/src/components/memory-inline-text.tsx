import { createElement, Fragment, type ReactNode } from "react";
import MarkdownIt, { type Token } from "markdown-it";

const markdown = new MarkdownIt({ html: false, linkify: false });

function inlineTokens(text: string) {
  return markdown.parseInline(text, {})[0]?.children ?? [];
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
      } else if (tag === "a" && links && typeof href === "string" && /^(?:https:\/\/|#wiki\/page\/)/i.test(href)) {
        parent.push(<a key={key} href={href} {...(/^https:/i.test(href) && { target: "_blank", rel: "noopener noreferrer" })}>{frame.children}</a>);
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
  return root;
}

/** A display-only projection. Callers must keep using the original text for writes. */
export function MemoryInlineText({ text, clamp = false, stripBullet = false, links = true, heading = false }: {
  text: string; clamp?: boolean; stripBullet?: boolean; links?: boolean; heading?: boolean;
}) {
  let tokens = inlineTokens(stripBullet ? text.replace(/^\s*[-*+] +/, "") : text);
  if (heading) {
    const start = tokens.findIndex(token => token.type !== "text" || token.content.trim());
    const end = tokens.findIndex(token => token.type === "strong_close");
    if (start >= 0 && tokens[start].type === "strong_open" && end > start) tokens = tokens.slice(start, end + 1);
  }
  return <span className={`memory-inline-text${clamp ? " is-clamped" : ""}`}>{renderInline(tokens, links)}</span>;
}
