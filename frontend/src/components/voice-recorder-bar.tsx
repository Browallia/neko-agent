import { tr } from "../i18n/index.ts";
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
    <span role="status">{state.message || tr("已填入输入框，检查一下再发送。")}</span>
    {onUndo && state.phase === "filled" && <button type="button" className="pill" onClick={onUndo}><Undo2 aria-hidden="true" />{tr("撤销")}</button>}
    {onConnection && state.phase === "notice" && !window.isSecureContext && <button type="button" onClick={onConnection}>{tr("连接方式")}</button>}
    <button type="button" onClick={onCancel} aria-label={tr("关闭语音提示")}><X aria-hidden="true" /></button>
  </div>;
  const recording = state.phase === "recording";
  const seconds = state.seconds ?? 0;
  return <div className="batch-voice-bar">
    <div className="batch-voice-head">
      <span className="batch-voice-dot" aria-hidden="true" />
      <strong role="status">{recording ? tr("正在聆听，请直接说话…") : state.phase === "starting" ? tr("正在打开麦克风…") : tr("正在转成文字…")}</strong>
      {recording && <AudioLines aria-hidden="true" />}
      {recording && <time>{seconds >= 50 ? tr("还可说 {0} 秒", 60 - seconds) : `00:${String(seconds).padStart(2, "0")}`}</time>}
    </div>
    {recording && <p className="batch-voice-preview">{state.preview || tr("开始说话吧。")}</p>}
    <div className="batch-voice-foot">
      <small>{tr("只填入输入框，不会自动发送")}</small>
      <button type="button" className="pill" onClick={onCancel}>{tr("取消")}</button>
      {recording && <button type="button" className="primary" onClick={onStop}><Check aria-hidden="true" />{tr("填入")}</button>}
    </div>
  </div>;
}
