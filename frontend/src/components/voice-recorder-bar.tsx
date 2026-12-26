import { AudioLines, Check, ShieldCheck, Undo2, X } from "lucide-react";
import type { VoiceState } from "../hooks/use-voice-input";

export function VoiceRecorderBar({ state, onCancel, onStop, onUndo, onConnection }: {
  state: VoiceState;
  onCancel: () => void;
  onStop: () => void;
  onUndo?: () => void;
  onConnection?: () => void;
}) {
  if (state.phase === "idle") return null;
  if (state.phase === "filled" || state.phase === "notice") return <div className="batch-voice-note" data-phase={state.phase}>
    {state.phase === "filled" && <ShieldCheck aria-hidden="true" />}
    <span role="status">{state.message || "已填入输入框，检查一下再发送。"}</span>
    {onUndo && state.phase === "filled" && <button type="button" className="pill" onClick={onUndo}><Undo2 aria-hidden="true" />撤销</button>}
    {onConnection && state.phase === "notice" && !window.isSecureContext && <button type="button" onClick={onConnection}>连接方式</button>}
    <button type="button" onClick={onCancel} aria-label="关闭语音提示"><X aria-hidden="true" /></button>
  </div>;
  const recording = state.phase === "recording";
  const seconds = state.seconds ?? 0;
  return <div className="batch-voice-bar">
    <div className="batch-voice-head">
      <span className="batch-voice-dot" aria-hidden="true" />
      <strong role="status">{recording ? "正在聆听，请直接说话…" : state.phase === "starting" ? "正在打开麦克风…" : "正在转成文字…"}</strong>
      {recording && <AudioLines aria-hidden="true" />}
      {recording && <time>{seconds >= 50 ? `还可说 ${60 - seconds} 秒` : `00:${String(seconds).padStart(2, "0")}`}</time>}
    </div>
    {recording && <p className="batch-voice-preview">{state.preview || "开始说话吧。"}</p>}
    <div className="batch-voice-foot">
      <small>只填入输入框，不会自动发送</small>
      <button type="button" className="pill" onClick={onCancel}>取消</button>
      {recording && <button type="button" className="primary" onClick={onStop}><Check aria-hidden="true" />填入</button>}
    </div>
  </div>;
}
