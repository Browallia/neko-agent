export type TopicSource = { space: string } | { message?: number };

export function topicHash(id: number, source: TopicSource = {}) {
  const params = new URLSearchParams();
  if ("space" in source) params.set("space", source.space);
  else if (source.message) params.set("message", String(source.message));
  return `#topic/${id}${params.size ? `?${params}` : ""}`;
}

export function parseTopicHash(hash: string): { id: number; source: TopicSource } | undefined {
  const match = /^#topic\/([1-9]\d*)(?:\?(.*))?$/.exec(hash);
  if (!match || !Number.isSafeInteger(Number(match[1]))) return;
  const params = new URLSearchParams(match[2]);
  const space = params.get("space");
  const message = Number(params.get("message"));
  return {
    id: Number(match[1]),
    source: space ? { space } : { message: Number.isSafeInteger(message) && message > 0 ? message : undefined },
  };
}

export function isTopicRefreshEvent(type: string, detail = false) {
  return type === "topics" || type === "sync" || (detail && ["subtasks", "dreaming"].includes(type));
}
