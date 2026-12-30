import { tr, getLocale, subscribeLanguage } from "../i18n/index.ts";
import { useSyncExternalStore, createElement, Fragment, memo, useRef, useState, type ReactNode } from "react";
import MarkdownIt, { type Token } from "markdown-it";
import { Check, Copy } from "lucide-react";
import { localMarkdownPath, markdownLinkPath } from "../lib/markdown-artifacts";
import { isWebLink, isWikiPageLink, secureWebLink } from "../lib/markdown-links";
import { ArtifactText, MarkdownArtifactLink } from "./artifact-links";
import { CollapsibleContent } from "./collapsible-content.tsx";

function CodeBlock({ lang, code, threshold, chatCode }: {
  lang: string; code: string; threshold?: number; chatCode?: boolean;
}) {
  useSyncExternalStore(subscribeLanguage, getLocale);
  const [expanded, setExpanded] = useState(false);
  const [selectionHint, setSelectionHint] = useState(false);
  const [revealCode, setRevealCode] = useState(0);
  const content = useRef<HTMLElement>(null);
  const long = threshold !== undefined && code.split("\n").length > threshold;
  const [copied, setCopied] = useState(false);
  const pre = <pre className={long && !expanded ? "md-code-preview" : undefined}>
    <code ref={content}>{code}</code>
  </pre>;
  return (
    <div className="md-code" data-neko-part="md-code">
      <div className="md-code-head">
        <span>{lang || "code"}</span>
        <button
          type="button"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(code);
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            } catch {
              if ((!chatCode && threshold === undefined) || !content.current) return;
              setExpanded(true);
              if (chatCode) setRevealCode(value => value + 1);
              const range = document.createRange();
              range.selectNodeContents(content.current);
              const selection = window.getSelection();
              selection?.removeAllRanges();
              selection?.addRange(range);
              setSelectionHint(true);
            }
          }}
        >
          {copied ? <Check /> : <Copy />}
          {copied ? tr("已复制") : tr("复制")}
        </button>
      </div>
      {long && <button type="button" className="pill" aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>{expanded ? tr("收起代码") : tr("展开全部")}</button>}
      {selectionHint && <small role="status">{tr("剪贴板不可用，请手动复制")}</small>}
      {chatCode ? <CollapsibleContent kind="code" longCode={code.split("\n").length > 18} reveal={revealCode}>
        {pre}
      </CollapsibleContent> : pre}
    </div>
  );
}

const parser = new MarkdownIt({ html: false, linkify: true }).disable("image");
parser.linkify.set({ fuzzyLink: false, fuzzyEmail: false });
parser.validateLink = (url) =>
  isWebLink(url) || isWikiPageLink(url) || Boolean(markdownLinkPath(url));

type TutorialMarkdown = {
  renderImage: (src: string, alt: string) => ReactNode;
  onRelativeLink: (href: string) => (() => void) | undefined;
  collapsibleCodeThreshold: number;
};

const tutorialParser = new MarkdownIt({ html: false, linkify: true });
tutorialParser.linkify.set({ fuzzyLink: false, fuzzyEmail: false });
tutorialParser.validateLink = (href) => !/^(?:javascript|vbscript|data|file):/i.test(href);

// Chat replies sometimes indent a fence beyond CommonMark's three spaces.
// Handle only those openers here, leaving normal list/quote parsing intact.
parser.block.ruler.before(
  "code",
  "indentedFence",
  (state, start, end, silent) => {
    const indent = state.sCount[start];
    if (indent - state.blkIndent < 4) return false;
    const line = (i: number) =>
      state.src.slice(state.bMarks[i] + state.tShift[i], state.eMarks[i]);
    const match = /^(`{3,}|~{3,})(.*)$/.exec(line(start));
    if (!match || (match[1][0] === "`" && match[2].includes("`"))) return false;
    if (silent) return true;
    const closes = (value: string) =>
      value.startsWith(match[1]) &&
      (match[1][0] === "`" ? /^`+\s*$/.test(value) : /^~+\s*$/.test(value));
    let i = start + 1;
    while (i < end && !closes(line(i))) i++;
    const token = state.push("fence", "code", 0);
    token.info = match[2];
    token.content = state.getLines(start + 1, i, indent, true);
    state.line = Math.min(i + 1, end);
    return true;
  },
  { alt: ["paragraph"] },
);

const classes: Record<string, string> = {
  p: "md-p",
  ul: "md-list",
  ol: "md-list",
  blockquote: "md-quote",
};

// Only emit known elements and attributes. Source HTML stays in text nodes.
type WikiMarkdownOptions = {
  link: (target: string, label: string) => ReactNode;
};

function renderTokens(tokens: Token[], options: { compact?: "links" | "label"; wiki?: WikiMarkdownOptions; tutorial?: TutorialMarkdown; threshold?: number; chatCode?: boolean } = {},
  linkArtifacts = !options.tutorial): ReactNode[] {
  const { wiki, tutorial, threshold = tutorial?.collapsibleCodeThreshold } = options;
  let index = 0;
  function read(linkArtifacts: boolean): ReactNode[] {
    const nodes: ReactNode[] = [];
    while (index < tokens.length) {
      const key = index;
      const token = tokens[index++];
      if (token.nesting === -1) break;
      const { tag, content } = token;
      if (token.nesting === 1) {
        const children = read(linkArtifacts && tag !== "a");
        if (token.hidden) {
          nodes.push(<Fragment key={key}>{children}</Fragment>);
        } else if (tag === "a") {
          const href = String(token.attrGet("href") || "");
          if (options.compact) {
            // Summaries never open local files or navigate inside the host. Labels
            // can live in a button, so they must not contain interactive elements.
            const url = isWebLink(href) ? new URL(href) : undefined;
            const bare = token.markup === "linkify" || token.markup === "autolink";
            const label = bare && url && href.length > 42 ? url.host : children;
            nodes.push(options.compact === "links" && url && !url.username && !url.password
              ? <a key={key} href={href} title={href} target="_blank" rel="noopener noreferrer">{label}</a>
              : <Fragment key={key}>{label}</Fragment>);
            continue;
          }
          const path = linkArtifacts && markdownLinkPath(href);
          const navigate = tutorial?.onRelativeLink(href);
          nodes.push(
            (tutorial ? secureWebLink(href) : isWebLink(href)) ? (
              <a
                key={key}
                href={href}
                target="_blank"
                rel="noopener noreferrer"
              >
                {children}
              </a>
            ) : !tutorial && isWikiPageLink(href) ? (
              <a key={key} href={href}>{children}</a>
            ) : navigate ? (
              <button key={key} className="plugin-doc-link" type="button" onClick={navigate}>{children}</button>
            ) : path ? (
              <MarkdownArtifactLink key={key} path={path}>{children}</MarkdownArtifactLink>
            ) : (
              <Fragment key={key}>{children}</Fragment>
            ),
          );
        } else if (wiki && tag === "blockquote" && token.meta?.wikiCallout) {
          const { tone, fold, title } = token.meta.wikiCallout as { tone: string; fold?: string; title: string };
          const className = "wiki-callout is-" + tone;
          nodes.push(fold
            ? <details key={key} className={className} open={fold === "+"}><summary>{title}</summary>{children}</details>
            : <div key={key} className={className} role="note"><strong>{title}</strong>{children}</div>);
        } else if (tag === "table") {
          nodes.push(
            <div className="md-table-wrap" key={key}>
              <table className="md-table" data-neko-part="md-table">{children}</table>
            </div>,
          );
        } else if (/^h[1-6]$/.test(tag)) {
          nodes.push(
            createElement(
              tag,
              { key, id: wiki ? token.attrGet("id") ?? undefined : undefined, className: "md-h md-h" + Math.min(4, Number(tag[1])) },
              children,
            ),
          );
        } else if (tag === "td" || tag === "th") {
          const align = String(token.attrGet("style")).split(":")[1];
          const style =
            align === "center" || align === "right" || align === "left"
              ? { textAlign: align }
              : undefined;
          nodes.push(createElement(tag, { key, style }, children));
        } else if (
          /^(p|ol|ul|li|blockquote|strong|em|s|thead|tbody|tr)$/.test(tag)
        ) {
          const start = tag === "ol" ? token.attrGet("start") : null;
          const palette = wiki && tag === "ul" && tokens.slice(key + 1, index - 1).every(item =>
            item.type === "inline" ? /^[^`\n]{1,20}\s+`#[\da-f]{6}`$/i.test(item.content)
              : item.tag === "li" || item.tag === "p");
          nodes.push(
            createElement(
              tag === "s" ? "del" : tag,
              {
                key,
                className: palette ? "wiki-palette" : classes[tag],
                start: start ?? undefined,
              },
              children,
            ),
          );
        } else {
          nodes.push(<Fragment key={key}>{children}</Fragment>);
        }
      } else if (token.type === "image" && tutorial) {
        const alt = token.children?.map((child) => child.content).join("") || content;
        nodes.push(<Fragment key={key}>{tutorial.renderImage(String(token.attrGet("src") ?? ""), alt)}</Fragment>);
      } else if (wiki && token.type === "wiki_link") {
        nodes.push(<Fragment key={key}>{wiki.link(String(token.meta?.target ?? ""), content)}</Fragment>);
      } else if (token.children) {
        nodes.push(
          <Fragment key={key}>{renderTokens(token.children, options, linkArtifacts)}</Fragment>,
        );
      } else if (token.type === "fence" || token.type === "code_block") {
        nodes.push(
          <CodeBlock
            key={key}
            threshold={wiki ? 25 : threshold}
            chatCode={options.chatCode}
            lang={token.info.trim().split(/\s+/)[0]}
            code={content.replace(/\n$/, "")}
          />,
        );
      } else if (token.type === "code_inline") {
        const path = linkArtifacts && localMarkdownPath(content);
        const swatch = wiki && /^#[\da-f]{6}$/i.test(content);
        const code = <code className="md-inline" key={key}>
          {swatch && <i className="wiki-swatch" aria-hidden="true" style={{ backgroundColor: content }} />}{content}
        </code>;
        nodes.push(path
          ? <MarkdownArtifactLink key={key} path={path}>{code}</MarkdownArtifactLink>
          : code);
      } else if (token.type === "softbreak" || token.type === "hardbreak") {
        nodes.push(<br key={key} />);
      } else if (token.type === "hr") {
        nodes.push(<hr className="md-hr" key={key} />);
      } else {
        nodes.push(linkArtifacts && token.type === "text"
          ? <ArtifactText key={key} text={content} />
          : content);
      }
    }
    return nodes;
  }
  return read(linkArtifacts);
}

export const Markdown = memo(function Markdown({ text, compact, inline = false, tutorial, collapsibleCodeThreshold, chatCode }: {
  text: string;
  inline?: boolean;
  compact?: "links" | "label";
  tutorial?: TutorialMarkdown;
  collapsibleCodeThreshold?: number;
  chatCode?: boolean;
}) {
  if (compact) return text ? <span className="md-compact">
    {renderTokens(parser.parseInline(text, {}), { compact }, false)}
  </span> : null;
  if (tutorial) return text ? <div className="md" data-neko-part="md-root">
    {renderTokens(tutorialParser.parse(text, {}), { tutorial })}
  </div> : null;
  if (inline) return /\.md\b|#wiki\/page\//i.test(text) ? renderTokens(parser.parseInline(text, {})) : text;
  return text ? (
    <div className="md" data-neko-part="md-root">{renderTokens(parser.parse(text, {}), { threshold: collapsibleCodeThreshold, chatCode })}</div>
  ) : null;
});

export function WikiMarkdownTokens({ tokens, link }: WikiMarkdownOptions & { tokens: Token[] }) {
  return <div className="md" data-neko-part="md-root">{renderTokens(tokens, { wiki: { link } })}</div>;
}
