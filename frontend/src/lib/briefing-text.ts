import type { BriefingAction, BriefingOvernight, WatchDigestSection } from "./chat-types";

export function briefingTitle(value: string): string {
  return value
    .replace(/^(?:\s*[\[【](?:需确认|待确认|任务失败|任务完成|任务停滞|待审批|needs review|task failed|task completed|task stalled|approval required)[\]】]\s*)+/i, "")
    .replace(/(?:\s*[（(][^()（）]*(?:gpt|claude|gemini|codex|deepseek|qwen|sonnet|opus|haiku|dsh)[^()（）]*[）)])+(?=\s*$)/i, "")
    .replace(/(^|[^a-z0-9_])#\d+(?![a-z0-9_])/gi, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

export function briefingSummary(value: string): string {
  return value
    .replace(/^\s*\d{4}-\d{2}-\d{2}(?:\s+|[：:]\s*)/, "")
    .replace(/\s*[（(][a-z0-9/_-]+[,，]\s*[0-9a-f]{7,40}[）)]/gi, "")
    .replace(/(^|[^a-z0-9_])#\d+(?![a-z0-9_])/gi, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

export function briefingDigest(section?: WatchDigestSection) {
  if (section?.schema_version === 2) {
    return {
      actionable: section.actionable.filter(item => item.live_status !== "resolved"),
      resolved: section.actionable.filter(item => item.live_status === "resolved"),
      watches: section.watches,
      overnight: section.overnight,
      overflowCount: section.overflow_count,
    };
  }

  const items = section?.items ?? [];
  const actionable: BriefingAction[] = [];
  const overnight: BriefingOvernight = {
    completed_count: 0, recovered_count: 0, dismissed_stale_count: 0, items: [], overflow_count: 0,
  };
  for (const item of items) {
    const id = Number(item.source_id);
    switch (item.source_kind) {
      case "custom_watch": break;
      case "subtask":
        actionable.push({ ...item, item_kind: "subtask_failed", target: { kind: "subtask", subtask_id: id } });
        break;
      case "approval":
        actionable.push({ ...item, item_kind: "approval", target: { kind: "approval", approval_id: item.source_id ?? "" } });
        break;
      case "decision":
        actionable.push({ ...item, item_kind: "decision", target: { kind: "message", message_id: id } });
        break;
      default:
        overnight.items.push(item);
        overnight.completed_count += Number(item.source_kind === "local_trigger");
    }
  }
  return { actionable, resolved: [], watches: items.filter(item => item.source_kind === "custom_watch"),
    overnight, overflowCount: section?.overflow_count ?? 0 };
}
