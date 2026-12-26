import { useEffect, useRef, useState } from "react";
import { Hourglass, Info } from "lucide-react";
import { remainingChatWait, type ChatCoalescing, type CoalesceWindow } from "../lib/batch-d";
import "./chat-coalescing.css";

export function ChatCoalescingBar({ wait, replying, flush }: {
  wait?: ChatCoalescing | null; replying: boolean; flush: () => Promise<void>;
}) {
  const [now, setNow] = useState(Date.now);
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  useEffect(() => {
    if (!wait?.ids.length || !wait.flush_at_ms) return;
    setNow(Date.now());
    const timer = window.setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= wait.flush_at_ms!) window.clearInterval(timer);
    }, 125);
    return () => window.clearInterval(timer);
  }, [wait]);
  const seconds = remainingChatWait(wait, Math.max(now, Date.now()));
  if (!seconds && !replying) return null;
  return <div className={"chat-wait" + (!seconds ? " chat-wait-active" : "")}>
    {seconds > 0 ? <>
      <span className="chat-wait-copy" role="status"><Hourglass aria-hidden="true" /><span>
        等你补充中… <strong aria-hidden="true">{seconds} 秒后</strong><span className="chat-wait-sr">稍后</span>一起回
      </span></span>
      <button type="button" disabled={busy} onClick={async () => {
        if (pending.current) return;
        pending.current = true;
        setBusy(true);
        try { await flush(); } finally { pending.current = false; setBusy(false); }
      }}>现在就回</button>
    </> : <span className="chat-wait-copy" role="status">正在回答，这时发的话也会一起看</span>}
  </div>;
}

const choices = [[0, "关闭", "发完立刻回"], [2500, "2.5 秒", "推荐"], [4000, "4 秒", "从容补充"]] as const;

export function ChatCoalescingSettings({ value, busy, save }: {
  value: CoalesceWindow; busy: boolean; save: (value: CoalesceWindow) => Promise<boolean>;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);
  const pending = useRef(false);
  const lastEnabled = useRef<2500 | 4000>(2500);
  if (value) lastEnabled.current = value;

  async function choose(ms: CoalesceWindow) {
    if (pending.current || value === ms) return;
    pending.current = true;
    setSaving(true);
    setError(false);
    try { setError(!await save(ms)); } catch { setError(true); }
    finally { pending.current = false; setSaving(false); }
  }

  return <section className="card chat-wait-settings" aria-label="连发短消息合并">
    <header>
      <div><strong>连发短消息合并</strong>
        <p>连发几句短话时稍等一下，再一起回。不必赶在一句话里写完。</p></div>
      <button type="button" className="chat-wait-switch" role="switch" aria-label="连发消息时稍等一下"
        aria-checked={value !== 0} disabled={busy || saving} onClick={() => void choose(value ? 0 : lastEnabled.current)}>
        <span aria-hidden="true" />
      </button>
    </header>
    <fieldset disabled={busy || saving}>
      <legend>等待时长</legend>
      <div className="chat-wait-options">{choices.map(([ms, title, hint]) => <button key={ms} type="button"
        aria-pressed={value === ms} onClick={() => void choose(ms)}><strong>{title}</strong><small>{hint}</small></button>)}</div>
    </fieldset>
    <p className="chat-wait-footnote"><Info aria-hidden="true" />长段落、引用旧消息，或点「现在就回」，都不用等。</p>
    {error && <p role="alert">没能保存，请再试一次</p>}
    {saving && <span className="chat-wait-sr" role="status">正在保存</span>}
  </section>;
}
