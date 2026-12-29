import { SettingsSection, enabledText } from "./settings-section";
import { tr } from "../i18n/index.ts";
import { useRef, useState, type FormEvent } from "react";
import { ChevronDown, MessageCircle, Moon, ShieldCheck, SlidersHorizontal, Sunrise } from "lucide-react";
import { DELIVERY_PRESETS, deliveryPatch, deliveryValues, type DeliveryPatch, type DeliveryPreferences } from "../lib/delivery-preferences";
import "./watch-delivery.css";

export function DeliveryGateSettings({ settings, morningEnabled, busy, save }: {
  settings: DeliveryPreferences;
  morningEnabled: boolean;
  busy: boolean;
  save: (patch: DeliveryPatch) => Promise<void>;
}) {
  const [changes, setChanges] = useState<DeliveryPreferences>({});
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ error?: string; text?: string }>({});
  const inFlight = useRef(false);
  const saved = deliveryValues(settings);
  const values = { ...saved, ...changes };
  const edit = (patch: DeliveryPreferences) => {
    setChanges(current => ({ ...current, ...patch }));
    setFeedback({});
  };
  const enabled = values.delivery_gate_enabled === "true";
  const quiet = values.delivery_quiet_enabled === "true";
  const overnight = values.delivery_quiet_start > values.delivery_quiet_end;
  const dirty = (Object.keys(changes) as (keyof DeliveryPreferences)[]).some(key =>
    (key !== "delivery_daily_limit" || values.delivery_daily_preset === "custom") && values[key] !== saved[key]);
  const locked = busy || saving;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (locked || inFlight.current) return;
    let patch: DeliveryPatch;
    try {
      patch = deliveryPatch(settings, changes);
    } catch (error) {
      setFeedback({ error: (error as Error).message });
      return;
    }
    if (!Object.keys(patch).length) return;
    inFlight.current = true;
    setSaving(true);
    setFeedback({});
    try {
      await save(patch);
      setChanges({});
      setFeedback({ text: tr("推送防刷屏设置已保存。") });
    } catch {
      setFeedback({ error: tr("没能保存设置，改动已保留，可以再试一次。") });
    } finally {
      inFlight.current = false;
      setSaving(false);
    }
  }

  const form = <form id="delivery-settings" className="card delivery-settings" noValidate onSubmit={event => void submit(event)}>
    <div className="watch-item-heading">
      <h3 className="watch-heading"><ShieldCheck aria-hidden="true" />{tr("推送防刷屏")}</h3>
      <input className="delivery-switch" role="switch" type="checkbox" aria-label={tr("开启推送防刷屏")}
        checked={enabled} disabled={locked} onChange={event => edit({ delivery_gate_enabled: String(event.target.checked) })} />
    </div>
    <p>{tr("少让手机响铃，不漏重要变化。需要你拍板的安全确认不受这些限制。")}</p>
    {!enabled && <p role="status">{tr("关闭后，下面的全局规则不会拦截手机推送；每项盯梢自己选的提醒方式仍然有效。")}</p>}
    <fieldset className="watch-fields" disabled={locked}>
      <fieldset className="delivery-rule" disabled={!enabled}>
        <div className="watch-item-heading">
          <b className="watch-heading"><Moon aria-hidden="true" />{tr("免打扰时段")}</b>
          <input className="delivery-switch" role="switch" type="checkbox" aria-label={tr("使用免打扰时段")}
            checked={quiet} onChange={event => edit({ delivery_quiet_enabled: String(event.target.checked) })} />
        </div>
        {quiet && <div className="watch-time-pair">
          <label>{tr("开始")}<input type="time" value={values.delivery_quiet_start}
            onChange={event => edit({ delivery_quiet_start: event.target.value })} /></label>
          <label>{overnight ? tr("次日结束") : tr("结束")}<input type="time" value={values.delivery_quiet_end}
            onChange={event => edit({ delivery_quiet_end: event.target.value })} /></label>
        </div>}
        <p>{tr("以 Neko 所在设备的时间为准。免打扰时段内，不急的消息不会让手机响。")}</p>
      </fieldset>
      <fieldset className="delivery-rule watch-choices" disabled={!enabled}>
        <legend>{tr("每天最多推送几条？")}</legend>
        <div className="delivery-presets">
          {DELIVERY_PRESETS.map(({ value, label, limit }) => <label className="watch-choice watch-choice-row" key={value}>
            <input type="radio" name="delivery-preset" checked={values.delivery_daily_preset === value} onChange={() => {
              const previous = DELIVERY_PRESETS.find(item => item.value === values.delivery_daily_preset)?.limit;
              edit({ delivery_daily_preset: value, ...(value === "custom" && changes.delivery_daily_limit == null && previous != null
                ? { delivery_daily_limit: String(previous) } : {}) });
            }} />
            <span><b>{label}</b>{limit != null && <small>{tr("每天 {0} 条", limit)}</small>}</span>
          </label>)}
        </div>
        {values.delivery_daily_preset === "custom" && <label>{tr("每天最多推送（条）")}<input type="number" min={1} max={100}
          value={values.delivery_daily_limit} onChange={event => edit({ delivery_daily_limit: event.target.value })} /></label>}
        <p>{tr("每天零点重新计数。特别紧急的提醒还有额外名额。")}</p>
      </fieldset>
      <div className="delivery-rule delivery-explainer">
        <b>{tr("延后的消息去哪儿？")}</b>
        <p><Sunrise aria-hidden="true" /><span>{tr("免打扰或达到每日上限后，能延后的提醒会攒进下一份每日早报。同一件事多次变化，会合在一起说。")}</span></p>
        <p><MessageCircle aria-hidden="true" /><span>{tr("不适合放进早报的消息会安静留在聊天里。你也可以为单项盯梢直接选「留在聊天」或「攒进早报」。")}</span></p>
        {!morningEnabled && <p>{tr("还没开启每日早报的话，请在「定时任务 → 早报与定时整理」里开启，才能自动收到汇总。")}</p>}
      </div>
      <details className="watch-disclosure">
        <summary><SlidersHorizontal aria-hidden="true" />{tr("更多规则")} <ChevronDown aria-hidden="true" /></summary>
        <fieldset className="watch-field-group watch-fields" disabled={!enabled}>
          <label className="watch-check"><input type="checkbox" checked={Number(values.delivery_dedup_hours) > 0}
            onChange={event => edit({ delivery_dedup_hours: event.target.checked ? (Number(saved.delivery_dedup_hours) > 0 ? saved.delivery_dedup_hours : "24") : "0" })} />
            {Number(values.delivery_dedup_hours) || Number(saved.delivery_dedup_hours) || 24} {tr("小时内，相同提醒不重复推送")}</label>
          <label className="watch-check"><input type="checkbox" checked={values.delivery_suppress_when_web_active === "true"}
            onChange={event => edit({ delivery_suppress_when_web_active: String(event.target.checked) })} />{tr("在网页聊天时，普通提醒不再让手机响")}</label>
          <label>{tr("为紧急提醒额外留几条")}<input type="number" min={0} max={20} value={values.delivery_urgent_reserve}
            onChange={event => edit({ delivery_urgent_reserve: event.target.value })} /></label>
          <p>{tr("这些规则先于推送插件判断；插件自己的免打扰规则仍可能生效。")}</p>
        </fieldset>
      </details>
    </fieldset>
    <div className="watch-actions">
      <button type="submit" className="primary" disabled={locked || !dirty}>{saving ? tr("保存中…") : tr("保存推送设置")}</button>
      {dirty && <button type="button" disabled={locked} onClick={() => { setChanges({}); setFeedback({}); }}>{tr("撤销改动")}</button>}
    </div>
    {feedback.error && <p className="watch-error" role="alert">{feedback.error}</p>}
    {feedback.text && <p role="status">{feedback.text}</p>}
  </form>;
  return <SettingsSection id="delivery-settings" label={tr("推送防刷屏")} value={enabledText(saved.delivery_gate_enabled === "true")}>
    {form}
  </SettingsSection>;
}
