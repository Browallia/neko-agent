export function todoReminderLabel(dueAt: string) {
  // The timestamp is already in the server's local time.
  return `提醒 ${dueAt.slice(5, 10)} ${dueAt.slice(11, 16)}`;
}
