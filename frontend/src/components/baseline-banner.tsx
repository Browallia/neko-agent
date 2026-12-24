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
      setMessage(err instanceof Error ? err.message : "停用主题失败");
    } finally {
      setBusy(false);
    }
  }
  return <section className="baseline-banner" data-neko-protected="baseline-banner" aria-label="安全基线模式">
    <div className="baseline-layout">
      <div className="baseline-copy">
        <ShieldAlert aria-hidden="true" />
        <div>
          <strong className="baseline-title-desktop">已启用安全基线模式（内置默认界面）</strong>
          <strong className="baseline-title-mobile">安全基线模式已生效</strong> <code>?baseline-ui=1</code>
          <p>{message || (name
            ? `已跳过主题插件「${name}」的样式与资产，当前使用内置「潮汐青」默认外观。`
            : "已跳过自定义主题，当前使用内置「潮汐青」默认外观。")}</p>
        </div>
      </div>
      <div className="baseline-actions">
        <button type="button" className="primary" disabled={!disable || busy} onClick={() => void disableTheme()}>
          <ShieldCheck size={16} aria-hidden="true" />禁用异常主题并返回正常模式
        </button>
        <button type="button" className="pill" disabled={busy} onClick={() => { restore(); setMessage("已恢复默认潮汐青"); }}>仅恢复默认潮汐青</button>
        <button type="button" className="pill" disabled={busy} onClick={exit}>退出安全模式</button>
      </div>
    </div>
  </section>;
}
