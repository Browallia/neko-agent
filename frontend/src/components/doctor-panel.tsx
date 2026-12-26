import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import { ChevronRight, Copy, RefreshCw, ShieldCheck, Stethoscope } from "lucide-react";
import type { AppApi } from "../lib/batch-a";
import { DialogClose, ModalDialog, SheetHandle } from "./modal-dialog";

const lamps = { get error() { return tr("需处理"); }, get warn() { return tr("可优化"); }, get ok() { return tr("正常"); } } as const;
type Status = keyof typeof lamps;
export type DoctorArea = "system" | "models" | "memory" | "network" | "plugins";
type Report = { human: { id: DoctorArea; title: string; message: string; status: Status; action?: string | null }[]; assistant_prompt?: string };

function DiagnosticActions({ prompt }: { prompt: string }) {
  const details = useRef<HTMLDetailsElement>(null);
  const [feedback, setFeedback] = useState("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(prompt);
      setFeedback(tr("已复制，可粘贴给编程助手排查。"));
    } catch {
      if (details.current) details.current.open = true;
      setFeedback(tr("没能直接复制，可以从下方选中文字手动复制。"));
    }
  }
  return <>
    <button type="button" className="batch-diagnostic-copy" onClick={() => void copy()}><Copy aria-hidden="true" />{tr("复制脱敏诊断给编程助手排查")}</button>
    {feedback && <p role="status" className="batch-copy-feedback">{feedback}</p>}
    <details ref={details} className="batch-diagnostic-details">
      <summary><ChevronRight aria-hidden="true" />{tr("查看脱敏排查信息")}</summary>
      <pre tabIndex={0}>{prompt}</pre>
    </details>
  </>;
}

export function DoctorPanel({ api, onDismiss, onAction }: { api: AppApi; onDismiss: () => void; onAction: (area: DoctorArea) => void }) {
  const [check, setCheck] = useState(0);
  const [receipt, setReceipt] = useState<{ check: number; report?: Report; error?: string }>();
  useEffect(() => {
    const request = new AbortController();
    void (async () => {
      try {
        const report: Report = await (await api("system/doctor", {
          method: "POST", headers: { "Content-Type": "application/json" }, signal: request.signal,
          body: JSON.stringify({ force: check > 0 }),
        })).json();
        if (!request.signal.aborted) setReceipt({ check, report });
      } catch (error) {
        if (!request.signal.aborted) setReceipt({ check, error: (error as { status?: number }).status === 403
          ? tr("请在主机或已配对的设备上运行体检。") : tr("暂时没能完成体检，请稍后再试。") });
      }
    })();
    return () => request.abort();
  }, [api, check]);
  const loading = receipt?.check !== check;
  const report = loading ? undefined : receipt?.report;
  const states = Object.keys(lamps) as Status[];
  const cards = (report?.human ?? []).map(card => card.id === "network" && card.status === "ok" && !window.isSecureContext ? {
    ...card, status: "warn" as const, message: tr("这台设备可以聊天，但当前连接不能在网页里用麦克风。需要语音输入时，可以用手机键盘上的听写。"), action: tr("查看连接方式"),
  } : card).sort((a, b) => states.indexOf(a.status) - states.indexOf(b.status));
  const hasCopy = !!report?.assistant_prompt && cards.some(item => item.status === "error");
  return <ModalDialog sheet className="batch-doctor" aria-labelledby="batch-doctor-title" onDismiss={onDismiss}>
    <header className="batch-doctor-head" data-sheet-header>
      <SheetHandle />
      <span className="batch-icon" data-kind="wiki"><Stethoscope aria-hidden="true" /></span>
      <div><h2 id="batch-doctor-title">{tr("系统一键体检")}</h2><p>{tr("只读检查，不影响对话")}</p></div>
      <button type="button" className="pill batch-doctor-refresh" disabled={loading} onClick={() => setCheck(check + 1)}>
        <RefreshCw className={loading ? "spin" : undefined} aria-hidden="true" />{tr("重新检查")}</button>
      <DialogClose label={tr("关闭体检")} />
    </header>
    <div className="batch-doctor-body" aria-busy={loading}>
      {loading ? <p className="batch-empty" role="status">{tr("正在检查，请稍等…")}</p> : receipt?.error ? <p className="batch-empty" role="alert">{receipt.error}</p> : <>
        <div className="batch-doctor-summary" role="status">
          {states.map(status => {
            const count = cards.filter(item => item.status === status).length;
            return !!count && <span key={status} className="batch-lamp-label" data-lamp={status}><i />{tr("{0} 项{1}", count, lamps[status])}</span>;
          })}
          <span className="batch-doctor-done">{tr("检查完成")}</span>
        </div>
        {cards.map(item => <article className="batch-doctor-card" data-lamp={item.status} key={item.id}>
          <i className="batch-lamp" aria-hidden="true" />
          <div className="batch-doctor-card-copy">
            <div className="batch-doctor-card-title"><h3>{item.title}</h3><span className="batch-lamp-label">{lamps[item.status]}</span></div>
            <p>{item.message}</p>
            <div className="batch-doctor-actions">
              {item.action && item.id !== "system" && <button type="button" className={item.status === "error" ? "primary" : "pill"} onClick={() => onAction(item.id)}>{item.action}</button>}
              {item.status === "error" && hasCopy && <DiagnosticActions prompt={report!.assistant_prompt!} />}
            </div>
          </div>
        </article>)}
      </>}
    </div>
    {hasCopy && <footer className="batch-doctor-footer"><p className="batch-doctor-privacy"><ShieldCheck aria-hidden="true" />{tr("排查信息只包含运行状态，不包含聊天内容、笔记或登录凭据。")}</p></footer>}
  </ModalDialog>;
}
