import { SettingsSection } from "./settings-section";
import { tr } from "../i18n/index.ts";
import { useState } from "react";
import type { AppApi } from "../lib/batch-a";

export function VoiceSettings({ api, configured, onChange }: { api: AppApi; configured: boolean; onChange: (configured: boolean) => void }) {
  const [address, setAddress] = useState("");
  const [model, setModel] = useState("");
  const [notice, setNotice] = useState("");
  const [working, setWorking] = useState(false);
  async function save(patch: { stt_base_url?: string; stt_model?: string }) {
    setWorking(true);
    setNotice("");
    try {
      const result: { stt_configured: boolean } = await (await api("settings", {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch),
      })).json();
      onChange(result.stt_configured);
      setAddress("");
      setModel("");
      setNotice(result.stt_configured ? tr("已保存语音设置。") : tr("已关闭额外的录音转文字服务。"));
    } catch (error) {
      const status = (error as { status?: number }).status;
      setNotice(status === 403 ? tr("请在主机上修改语音设置。") : status === 400 || status === 422
        ? tr("请检查转写服务地址和识别方式。") : tr("暂时没能保存，请重试。"));
    } finally { setWorking(false); }
  }
  const form = <div className="card batch-voice-settings">
    <p>{tr("浏览器不能听写时，可用你接入的语音服务把录音转成文字。只有主机可以更改。")}</p>
    {window.isSecureContext ? <form onSubmit={event => {
      event.preventDefault();
      if (address.trim() || model.trim()) void save({ stt_base_url: address.trim() || undefined, stt_model: model.trim() || undefined });
    }}>
      <label>{tr("转写服务地址")}<input type="url" maxLength={2048} value={address} onChange={e => setAddress(e.target.value)} placeholder={configured ? tr("留空保留当前地址") : tr("填写你的语音服务地址")} /></label>
      <label>{tr("识别方式（选填）")}<input type="text" maxLength={128} value={model} onChange={e => setModel(e.target.value)} placeholder={tr("留空时不修改")} /></label>
      <div className="batch-detail-actions">
        <button type="submit" className="primary" disabled={working || (!address.trim() && !model.trim())}>{tr("保存")}</button>
        {configured && <button type="button" className="pill" disabled={working} onClick={() => void save({ stt_base_url: "" })}>{tr("关闭转写服务")}</button>}
      </div>
    </form> : <p>{tr("请使用加密连接，或在主机上修改。")}</p>}
    {notice && <p role="status">{notice}</p>}
  </div>;
  return <SettingsSection id="voice" label={tr("语音速记")} value={configured ? tr("已接入转写服务") : tr("优先使用浏览器听写")}>
    {form}
  </SettingsSection>;
}
