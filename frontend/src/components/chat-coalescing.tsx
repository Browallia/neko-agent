import { useRef, useState } from "react";
import { Info } from "lucide-react";
import type { CoalesceWindow } from "../lib/batch-d";
import "./chat-coalescing.css";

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
    <p className="chat-wait-footnote"><Info aria-hidden="true" />长段落或引用旧消息不用等，发完立刻回。</p>
    {error && <p role="alert">没能保存，请再试一次</p>}
    {saving && <span className="chat-wait-sr" role="status">正在保存</span>}
  </section>;
}
