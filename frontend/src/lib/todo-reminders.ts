import { tr } from "../i18n/index.ts";
export function todoReminderLabel(dueAt: string) {
  // The timestamp is already in the server's local time.
  return tr("提醒 {0} {1}", dueAt.slice(5, 10), dueAt.slice(11, 16));
}
