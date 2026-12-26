import { tr } from "../i18n/index.ts";
import { useEffect, useId, useState } from "react";
import { createPortal } from "react-dom";
import { Markdown } from "./markdown";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import { httpsUrl } from "./plugin-setup-guide";

type Scalar = string | boolean | number;
export type Match = Record<string, Scalar[]>;
type Values = Record<string, Scalar | Scalar[]>;
type Api = (path: string, options?: RequestInit) => Promise<Response>;
type Topic = { id: string; path: string; title: string; match_config?: Match };
export type DocsMeta = {
  entry: string;
  title: string;
  topics?: Topic[];
};
type Tutorial = {
  path: string;
  content: string;
  title: string;
  base_dir: string;
  quick_links: { label: string; url: string; match_config?: Match }[];
};

export function matchesConfig(condition: Match | undefined, config: Values) {
  return Object.entries(condition ?? {}).every(([key, values]) => values.some((value) => value === config[key]));
}

function resolvePath(base: string, href: string, allowParent: boolean) {
  const result = base ? base.split("/") : [];
  for (const segment of href.split("/")) {
    if (segment === ".") continue;
    if (segment === ".." && allowParent && result.length) {
      result.pop();
      continue;
    }
    let part: string;
    try {
      part = decodeURIComponent(segment);
    } catch {
      return;
    }
    if (!part || part.startsWith(".") || /[/\\:?#\u0000-\u001f\u007f-\u009f]|%[0-9a-f]{2}/i.test(part)) return;
    result.push(part);
  }
  return result.join("/");
}

const imageTypes = new Set(["image/webp", "image/png", "image/jpeg"]);

function PluginDocImage({ endpoint, alt, api }: { endpoint: string; alt: string; api: Api }) {
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);
  const [enlarged, setEnlarged] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;
    async function load() {
      const response = await api(endpoint, { signal: controller.signal, redirect: "error" });
      if (!response.ok) throw Error(tr("图片不可用"));
      const blob = await response.blob();
      if (!imageTypes.has(blob.type)) throw Error(tr("图片格式无效"));
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }
    void load().catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [api, endpoint]);
  if (failed) return <span className="plugin-doc-image-unavailable">{tr("{0}（配图暂不可用）", alt || tr("配图"))}</span>;
  if (!url) return <span>{tr("{0}（正在加载）", alt || tr("配图"))}</span>;
  return <>
    <button type="button" className="plugin-doc-image" aria-label={tr("放大 {0}", alt || tr("配图"))}
      onClick={() => setEnlarged(true)}>
      <img src={url} alt={alt} onError={() => setFailed(true)} />
    </button>
    {enlarged && createPortal(
      <ModalDialog className="preview plugin-image-preview" aria-label={alt || tr("配图预览")}
        onDismiss={() => setEnlarged(false)}>
        <div className="preview-head"><DialogClose label={tr("关闭配图预览")} /></div>
        <img src={url} alt={alt} onError={() => setFailed(true)} />
      </ModalDialog>,
      document.body,
    )}
  </>;
}

type DocsProps = { pluginId: string; meta: DocsMeta; config: Values; api: Api };

function PluginDocsBody(props: DocsProps) {
  const { meta, config } = props;
  const matched = meta.topics?.find((topic) =>
    topic.match_config && matchesConfig(topic.match_config, config))?.path ?? meta.entry;
  return <PluginDocsArticle key={matched} {...props} initialPath={matched} />;
}

function PluginDocsArticle({ pluginId, meta, config, api, initialPath }: DocsProps & { initialPath: string }) {
  const [history, setHistory] = useState([initialPath]);
  const path = history.at(-1) ?? meta.entry;
  const endpoint = `plugins/${encodeURIComponent(pluginId)}/docs`;
  const [result, setResult] = useState<{ path: string; tutorial?: Tutorial; error?: boolean }>();
  const [retry, setRetry] = useState(0);
  const current = result?.path === path ? result : undefined;
  const tutorial = current?.tutorial;

  useEffect(() => {
    const controller = new AbortController();
    void api(`${endpoint}?${new URLSearchParams({ path })}`, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw Error(tr("教程不可用"));
        const tutorial: Tutorial = await response.json();
        if (!controller.signal.aborted) setResult({ path, tutorial });
      }).catch(() => {
        if (!controller.signal.aborted) setResult({ path, error: true });
      });
    return () => controller.abort();
  }, [api, endpoint, path, retry]);

  function navigate(next: string) {
    if (next !== path) {
      setResult(undefined);
      setHistory([...history, next]);
    }
  }

  return <div className="subtask-report-content" key={path} aria-busy={!current}>
    <nav className="plugin-doc-topics" aria-label={tr("教程章节")}>
      <button type="button" className="pill" aria-current={path === meta.entry ? "page" : undefined}
        onClick={() => navigate(meta.entry)}>{tr("概览")}</button>
      {meta.topics?.filter((topic) => topic.path !== meta.entry).map((topic) =>
        <button type="button" key={topic.id} className="pill"
          aria-current={path === topic.path ? "page" : undefined}
          onClick={() => navigate(topic.path)}>{topic.title}</button>)}
      {history.length > 1 && <button type="button" className="pill" onClick={() => {
        setResult(undefined);
        setHistory(history.slice(0, -1));
      }}>{tr("返回上一篇")}</button>}
    </nav>
    {current?.error ? <p role="alert">{tr("无法读取教程。")} <button type="button" className="pill"
      onClick={() => { setResult(undefined); setRetry(retry + 1); }}>{tr("重试")}</button></p>
      : tutorial ? <>
        {tutorial.quick_links.filter((link) => matchesConfig(link.match_config, config)).map((link, index) => {
          const href = httpsUrl(link.url);
          return href && <a key={index} className="plugin-doc-quick-link" href={href}
            target="_blank" rel="noopener noreferrer">{link.label}</a>;
        })}
        <Markdown text={tutorial.content} tutorial={{
          renderImage(src, alt) {
            const assetPath = resolvePath(tutorial.base_dir, src, false);
            if (!assetPath?.startsWith("docs/") || !/\.(?:webp|png|jpe?g)$/i.test(assetPath)) return alt;
            const url = `${endpoint}/assets/${assetPath.split("/").map(encodeURIComponent).join("/")}`;
            return <PluginDocImage key={url} endpoint={url} alt={alt} api={api} />;
          },
          onRelativeLink(href) {
            const target = resolvePath(tutorial.base_dir, href, true);
            if (target === "README.md" || /^(docs|templates)\/.+\.md$/i.test(target ?? "")) {
              return () => navigate(target!);
            }
          },
          collapsibleCodeThreshold: 25,
        }} />
      </> : <p role="status">{tr("正在读取教程…")}</p>}
  </div>;
}

export function PluginDocsPanel({ id, close, companion, onInputModality, ...props }: DocsProps & {
  id: string;
  close: () => void;
  companion: boolean;
  onInputModality: (keyboard: boolean) => void;
}) {
  const titleId = useId();
  return <ModalDialog id={id} modal={!companion} sheet={!companion}
    className={`subtask-report-viewer ${companion ? "plugin-docs-companion" : "drawer plugin-docs-drawer"}`}
    role={companion ? "complementary" : undefined} aria-labelledby={titleId} onDismiss={close}
    onPointerDownCapture={() => onInputModality(false)} onKeyDownCapture={() => onInputModality(true)}>
    <header data-sheet-header>
      <h2 id={titleId}>{props.meta.title}</h2>
      {!companion && <SheetHandle key="handle" />}
      <DialogClose key="close" label={tr("关闭图文配置教程")} />
    </header>
    <PluginDocsBody {...props} />
  </ModalDialog>;
}
