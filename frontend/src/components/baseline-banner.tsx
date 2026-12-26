import { tr } from "../i18n/index.ts";
import { ShieldAlert, ShieldCheck } from "lucide-react";
import { useState } from "react";

export function BaselineBanner({ name, disable, restore, exit }: {
  name?: string;
  disable?: () => Promise<void>;
  restore: () => void;
  exit: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function disableTheme() {
    if (!disable) return;
    setBusy(true);
    setMessage("");
    try {
      await disable();
      restore();
      exit();
    } catch (err) {
      setMessage(err instanceof Error ? err.message : tr("停用主题失败"));
    } finally {
      setBusy(false);
    }
  }
  return <section className="baseline-banner" data-neko-protected="baseline-banner" aria-label={tr("外观恢复模式")}>
    <div className="baseline-layout">
      <div className="baseline-copy">
        <ShieldAlert aria-hidden="true" />
        <div>
          <strong className="baseline-title-desktop">{tr("已临时恢复默认外观")}</strong>
          <strong className="baseline-title-mobile">{tr("已临时恢复默认外观")}</strong>
          <p>{message || (name
            ? tr("已暂时跳过主题「{0}」，以免界面异常。你可以停用此主题，或退出恢复模式。", name)
            : tr("已暂时跳过自定义主题，当前使用默认外观「潮汐青」。"))}</p>
        </div>
      </div>
      <div className="baseline-actions">
        <button type="button" className="primary" disabled={!disable || busy} onClick={() => void disableTheme()}>
          <ShieldCheck size={16} aria-hidden="true" />{tr("停用此主题并退出恢复模式")}
        </button>
        <button type="button" className="pill" disabled={busy} onClick={() => { restore(); setMessage(tr("已恢复默认潮汐青")); }}>{tr("切回默认外观「潮汐青」")}</button>
        <button type="button" className="pill" disabled={busy} onClick={exit}>{tr("退出恢复模式")}</button>
      </div>
    </div>
  </section>;
}
