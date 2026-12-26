import { tr } from "../i18n/index.ts";
import { useId, useState } from "react";

type Props = {
  initialTime: string;
  label: string;
  action: string;
  save: (time: string) => Promise<boolean>;
  disabled?: boolean;
  creating?: boolean;
};

const scheduleTime = /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/;

export function ScheduleTimeEditor({ initialTime, label, action, save, disabled, creating }: Props) {
  const id = useId();
  const [draft, setDraft] = useState<string>();
  const [saving, setSaving] = useState(false);
  const time = draft ?? initialTime;
  const canSave = scheduleTime.test(time) && (creating || time !== initialTime);

  return (
    <form className="schedule-time-editor" onSubmit={async (event) => {
      event.preventDefault();
      if (!canSave || saving || disabled) return;
      setSaving(true);
      try {
        if (await save(time)) setDraft(undefined);
      } finally {
        setSaving(false);
      }
    }}>
      <label htmlFor={id}>{label}</label>
      <input id={id} type="time" name="at" required value={time} disabled={disabled || saving}
        onChange={(event) => setDraft(event.target.value)} />
      <button type="submit" className={creating ? "primary" : "pill"} disabled={disabled || saving || !canSave}>
        {saving ? tr("保存中…") : action}
      </button>
    </form>
  );
}
