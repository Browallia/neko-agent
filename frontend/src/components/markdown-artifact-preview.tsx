import { tr } from "../i18n/index.ts";
import { useEffect, useId, useState } from "react";
import { Check, Copy } from "lucide-react";
import { Markdown } from "./markdown";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";
import "./markdown-artifacts.css";

export type MarkdownArtifact = {
  path: string;
  name: string;
  content: string;
  size: number;
  updated_at: string;
  truncated: boolean;
};

function copyFromDialog(path: string, button: HTMLButtonElement) {
  const input = document.createElement("textarea");
  input.value = path;
  input.readOnly = true;
  input.className = "markdown-artifact-copy-buffer";
  button.closest("dialog")?.append(input);
  try {
    input.select();
    input.setSelectionRange(0, path.length);
    return document.execCommand("copy");
  } finally {
    input.remove();
    button.focus({ preventScroll: true });
  }
}

export function MarkdownArtifactPreview({ path, read, close }: {
  path: string;
  read: (path: string, signal: AbortSignal) => Promise<MarkdownArtifact>;
  close: () => void;
}) {
  const title = useId();
  const [result, setResult] = useState<MarkdownArtifact>();
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState("");
  const [copyStatus, setCopyStatus] = useState("");
  const fullPath = result?.path ?? path;

  useEffect(() => {
    setError("");
    setResult(undefined);
    const controller = new AbortController();
    const timeout = setTimeout(() => {
      controller.abort();
      setError(tr("读取 Markdown 文件超时，请检查网络后重试。"));
    }, 12_000);
    read(path, controller.signal).then(
      (artifact) => {
        if (!controller.signal.aborted) setResult(artifact);
      },
      (reason: unknown) => {
        if (!controller.signal.aborted)
          setError(reason instanceof Error && reason.message
            ? reason.message
            : tr("读取 Markdown 文件失败，请重试。"));
      },
    ).finally(() => clearTimeout(timeout));
    return () => {
      clearTimeout(timeout);
      controller.abort();
    };
  }, [path, read, attempt]);

  async function copyPath(button: HTMLButtonElement) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(fullPath);
      } else if (!copyFromDialog(fullPath, button)) {
        throw Error("Clipboard unavailable");
      }
      setCopyStatus(tr("已复制"));
    } catch {
      setCopyStatus(tr("无法访问剪贴板，请选中文件路径复制。"));
    }
  }

  return (
    <ModalDialog sheet className="drawer subtask-report-viewer markdown-artifact-preview"
      aria-labelledby={title} onDismiss={close}>
      <header data-sheet-header>
        <div>
          <h2 id={title}>{result?.name ?? path.split("/").at(-1)}</h2>
          <small className="markdown-artifact-path">{fullPath}</small>
        </div>
        <SheetHandle />
        <div className="subtask-report-actions">
          <button type="button" onClick={(event) => void copyPath(event.currentTarget)}>
            {copyStatus === tr("已复制") ? <Check /> : <Copy />}
            {copyStatus === tr("已复制") ? tr("已复制") : tr("复制路径")}
          </button>
          <DialogClose label={tr("关闭 Markdown 预览")} />
        </div>
      </header>
      <div className="subtask-report-content" aria-busy={!result && !error}>
        {copyStatus && <small role="status">{copyStatus}</small>}
        {error ? (
          <>
            <p role="alert">{error}</p>
            <button type="button" onClick={() => setAttempt(n => n + 1)}>{tr("重试")}</button>
          </>
        ) : result ? (
          <>
            {result.truncated && <p role="status">{tr("文件超过 512 KB，预览仅显示开头 512 KB。")}</p>}
            {result.content ? <Markdown text={result.content} /> : <p>{tr("文件为空。")}</p>}
          </>
        ) : <p role="status">{tr("正在读取 Markdown 文件…")}</p>}
      </div>
    </ModalDialog>
  );
}
