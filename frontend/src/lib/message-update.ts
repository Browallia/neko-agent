import type { LooseEnd } from "./batch-d";
import type { BriefingTopic, MorningBriefing, Turn } from "./chat-types";

type BriefingSection = MorningBriefing["sections"][number];

export function mergeTurn(previous: Turn | undefined, incoming: Turn, streamingId?: number) {
  if (!previous) return incoming;
  if (incoming.steer_status === "queued" && previous.steer_status !== "queued") return previous;
  if (incoming.steer_status === "running" &&
      (previous.steer_status === "merged" || previous.steer_status === "done")) return previous;
  if (incoming.callback_subtask_id &&
      (incoming.callback_revision ?? 0) < (previous.callback_revision ?? 0)) return previous;
  if (incoming.decision?.budget_pause && previous.decision?.budget_pause &&
      (incoming.decision.budget_pause.revision < previous.decision.budget_pause.revision ||
       (previous.decision.status === "resolved" && incoming.decision.status === "pending"))) return previous;
  if (previous.decision && incoming.decision &&
      (previous.decision.state_version ?? 1) > (incoming.decision.state_version ?? 1)) {
    incoming = { ...incoming, decision: previous.decision };
  }
  return incoming.id === streamingId
    ? {
        ...incoming, reply: previous.reply, decision: previous.decision,
        reply_media: previous.reply_media?.length
          ? [...new Map([...(previous.reply_media ?? []), ...(incoming.reply_media ?? [])]
            .map(item => [item.id, item])).values()].slice(0, 4)
          : incoming.reply_media,
      }
    : incoming;
}

export function mergeMessageUpdate(turns: Turn[], updated: Turn, streamingId?: number, insertLiveRecord = true) {
  const next = turns.map((turn) => {
    if (turn.id === updated.id) {
      return mergeTurn(turn, updated, streamingId);
    }
    const briefing = turn.morning_briefing;
    if (!briefing || updated.task_status === undefined) return turn;
    const todos = briefing.sections.find((section) => section.kind === "todos");
    const done = updated.task_status !== "todo";
    const archived = updated.task_status === null;
    if (!todos?.items.some((todo) =>
      todo.id === updated.id && (todo.done !== done || Boolean(todo.archived) !== archived)
    )) return turn;
    const sections = briefing.sections.map((section) => section === todos ? {
      ...todos,
      items: todos.items.map((todo) => todo.id === updated.id ? { ...todo, done, archived } : todo),
    } : section);
    return { ...turn, morning_briefing: { ...briefing, sections } };
  });
  const liveRecord = updated.callback_subtask_id || updated.attention_cards?.length || updated.decision || updated.delivery_event;
  if ((updated.morning_briefing || (insertLiveRecord && liveRecord)) && !turns.some((turn) => turn.id === updated.id)) {
    next.push(updated);
    next.sort((a, b) => a.id - b.id);
  }
  return next;
}

export function removeWikiFromBriefings(turns: Turn[], pageId: number): Turn[] {
  return turns.map((turn) => {
    const briefing = turn.morning_briefing;
    if (!briefing) return turn;
    let changed = false;
    const sections: BriefingSection[] = [];
    for (const section of briefing.sections) {
      if (section.kind !== "wiki") {
        sections.push(section);
        continue;
      }
      const nextItems = section.items.filter((item) => item.id !== pageId);
      if (nextItems.length === section.items.length) {
        sections.push(section);
        continue;
      }
      changed = true;
      if (nextItems.length || section.curation) {
        sections.push({ ...section, items: nextItems });
      }
    }
    return changed ? { ...turn, morning_briefing: { ...briefing, sections } } : turn;
  });
}

export function removeProposalFromBriefings(turns: Turn[], proposalId: string): Turn[] {
  return turns.map((turn) => {
    const briefing = turn.morning_briefing;
    if (!briefing) return turn;
    const sections = briefing.sections.map((section) => {
      if (section.kind !== "proposals" || !section.items?.some((item) => item.id === proposalId)) return section;
      const items = section.items.filter((item) => item.id !== proposalId);
      return { ...section, count: items.length, items };
    });
    return sections.some((section, index) => section !== briefing.sections[index])
      ? { ...turn, morning_briefing: { ...briefing, sections } }
      : turn;
  });
}

export function clearWikiCurationFromBriefings(turns: Turn[], sha?: string | null): Turn[] {
  return turns.map((turn) => {
    const briefing = turn.morning_briefing;
    if (!briefing) return turn;
    let changed = false;
    const sections: BriefingSection[] = [];
    for (const section of briefing.sections) {
      if (section.kind !== "wiki" || !section.curation) {
        sections.push(section);
        continue;
      }
      if (sha && section.curation.rollback_sha && section.curation.rollback_sha !== sha) {
        sections.push(section);
        continue;
      }
      changed = true;
      if (section.items.length) {
        const { curation: _removed, ...rest } = section;
        sections.push(rest);
      }
    }
    return changed ? { ...turn, morning_briefing: { ...briefing, sections } } : turn;
  });
}

export function updateTopicsInBriefings(
  turns: Turn[], topicId: number, update: (topic: BriefingTopic) => BriefingTopic,
): Turn[] {
  return turns.map((turn) => {
    const briefing = turn.morning_briefing;
    if (!briefing) return turn;
    const sections = briefing.sections.map((section) => section.kind === "topics" ? {
      ...section,
      items: section.items.map((topic) => topic.topic_id === topicId ? update(topic) : topic),
    } : section);
    return { ...turn, morning_briefing: { ...briefing, sections } };
  });
}

export function updateLooseEndInBriefings(turns: Turn[], item: LooseEnd): Turn[] {
  return turns.map(turn => {
    const briefing = turn.morning_briefing;
    if (!briefing?.sections.some(section => section.kind === "loose_ends" && section.items.some(row => row.id === item.id))) return turn;
    const sections = briefing.sections.map(section => section.kind === "loose_ends" ? {
      ...section, items: section.items.map(row => row.id === item.id ? item : row),
    } : section);
    return { ...turn, morning_briefing: { ...briefing, sections } };
  });
}
