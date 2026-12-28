import { SettingsSection } from "./settings-section";
import { useState, useSyncExternalStore } from "react";
import { getLanguages, subscribeLanguage, tr, type Language, type LanguageSettings } from "../i18n/index.ts";
import "./language-picker.css";

export function LanguagePicker({ save }: { save: (patch: Partial<LanguageSettings>) => Promise<void> }) {
  const settings = useSyncExternalStore(subscribeLanguage, getLanguages);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);

  async function choose(key: keyof LanguageSettings, value: Language) {
    if (saving || settings[key] === value) return;
    setSaving(true);
    setFailed(false);
    try { await save({ [key]: value }); }
    catch { setFailed(true); }
    finally { setSaving(false); }
  }

  const form = <section className="language-picker card" aria-label={tr("语言")}>
    {(["ui_locale", "reply_language"] as const).map(key => <fieldset key={key} disabled={saving}>
      <legend>{key === "ui_locale" ? tr("界面语言") : tr("回复语言")}</legend>
      <div>{(["auto", "zh-CN", "en"] as const).map(value =>
        <button type="button" key={value} aria-pressed={settings[key] === value} onClick={() => void choose(key, value)}>
          {value === "auto" ? <><span lang="zh-CN">自动</span> / <span lang="en">Auto</span></>
            : <span lang={value}>{value === "en" ? "English" : "简体中文"}</span>}
        </button>)}</div>
      <small>{key === "ui_locale" ? tr("自动跟随设备语言") : tr("自动跟随你发消息时使用的语言")}</small>
    </fieldset>)}
    {failed && <span role="alert">{tr("没能保存，请再试一次")}</span>}
  </section>;
  const language = (value: Language) => value === "auto" ? tr("自动") : value === "en" ? "English" : "简体中文";
  return <SettingsSection id="languages" label={tr("语言")}
    value={`${language(settings.ui_locale)} / ${language(settings.reply_language)}`}>
    {form}
  </SettingsSection>;
}
