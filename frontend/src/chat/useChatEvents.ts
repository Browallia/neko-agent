import { useRef, useState } from "react";
import type { AppEvent } from "../hooks/use-events";
import type { ChatCursor } from "./ChatStore";

// Keep the reconnect journal and live cursor scoped to the mounted chat.
export function useChatEvents() {
  const [liveChat, setLiveChat] = useState<ChatCursor>({ seq: 0, status: "" });
  const liveChatRef = useRef(liveChat);
  const chatRefresh = useRef<AbortController | null>(null);
  const chatJournal = useRef<AppEvent[] | null>(null);
  const settledChatIds = useRef(new Set<number>());
  return { liveChat, setLiveChat, liveChatRef, chatRefresh, chatJournal, settledChatIds };
}
