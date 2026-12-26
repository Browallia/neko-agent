import { useRef, useState, act } from "react";
import { expect, test, vi } from "vitest";
import { ChatComposer } from "../../src/components/chat-composer";
import { MentionLabels } from "../../src/components/reference-labels";
import { mentionAt, type AppApi, type MentionRef } from "../../src/lib/batch-a";
import { postChat } from "../../src/lib/chat-input";
import type { ChatSubmission, Quote } from "../../src/lib/chat-types";
import { button, click, edit, key, mount, tick } from "./dom";

const topic: MentionRef = { kind: "topic", id: "7", label: "装修计划", space_slug: "home" };
const note: MentionRef = { kind: "wiki", id: "7", label: "水电笔记" };
const suggest = async () => Response.json({ items: [topic, note] });

function Composer({ api, send = () => {}, initial = [], failedChat = [], draftText = "", voiceConfigured = false }: {
  api: AppApi; send?: () => void; initial?: MentionRef[]; failedChat?: ChatSubmission[]; draftText?: string; voiceConfigured?: boolean;
}) {
  const input = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState(draftText);
  const [mentions, setMentions] = useState(initial);
  const [quote, setQuote] = useState<Quote>();
  const [files, setFiles] = useState<File[]>([]);
  const [failed, setFailed] = useState(failedChat);
  return <ChatComposer api={api} mentions={mentions} onMentions={setMentions} voiceConfigured={voiceConfigured} onVoiceConnection={() => {}}
    failedChat={failed} removeFailed={() => setFailed([])} input={input} quote={quote} quotePreview={quote?.quoted_text}
    draft={draft} files={files} disabled={false} chooseAttachments={() => {}} onQuote={setQuote} onFiles={setFiles} onDraft={setDraft} send={send} />;
}

test("detects references after whitespace and Chinese punctuation, but not emails", () => {
  expect(mentionAt("mo@site.com", 7)).toBeNull();
  expect(mentionAt("（@电路）", 4)).toEqual({ start: 1, end: 4, query: "电路" });
  expect(mentionAt("来看看 ＠笔记", 7)?.query).toBe("笔记");
  expect(mentionAt("hello @", 6)).toBeNull();
  expect(mentionAt("@code-review", 12)?.query).toBe("code-review");
});

test("composition delays suggestions, Enter selects instead of sending, and labels can be removed", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>().mockImplementation(suggest);
  const send = vi.fn();
  const { el } = mount(<Composer api={api} send={send} />);
  const field = el.querySelector("textarea")!;
  act(() => field.focus());
  act(() => field.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true })));
  edit(field, "看一下 @装");
  key(field, "Enter", { isComposing: true });
  await tick(180);
  expect(api).not.toHaveBeenCalled();
  act(() => field.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true })));
  await tick(180);
  expect(api.mock.calls[0][0]).toContain("mentions/suggest");
  key(field, "Enter");
  expect(send).not.toHaveBeenCalled();
  expect(field.value).toBe("看一下 ");
  expect(el.querySelector(".batch-draft-refs")?.textContent).toContain(topic.label);
  click(button(el, `移除引用：${topic.label}`));
  expect(el.querySelector(".batch-draft-refs")).toBeNull();
  edit(field, "@");
  edit(field, "");
  expect(el.querySelector(".batch-mention-popover")).toBeNull();
});

test("keeps drafts at five references; failed sends restore references, text and reply together", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>().mockImplementation(suggest);
  const initial = Array.from({ length: 5 }, (_, i) => ({ ...topic, id: String(i) }));
  const full = mount(<Composer api={api} initial={initial} />);
  edit(full.el.querySelector("textarea")!, "@");
  expect(full.el.textContent).toContain("最多引用 5 项");
  expect(full.el.querySelectorAll(".batch-ref")).toHaveLength(5);
  await tick(180);
  expect(api).not.toHaveBeenCalled();
  const failedChat = [{ text: "看这里", attachments: [], selected: "auto", mentions: [note], reference: {
    reply_to: 18, quoted_role: "assistant" as const, quoted_text: "这是旧回复",
  } }];
  const failed = mount(<Composer api={api} failedChat={failedChat} />);
  click(button(failed.el, "恢复到输入框"));
  expect(failed.el.querySelector("textarea")?.value).toBe("看这里");
  expect(failed.el.querySelector(".quote-preview")?.textContent).toContain("这是旧回复");
  expect(failed.el.querySelector(".batch-draft-refs")?.textContent).toBe(note.label);
  const open = vi.fn();
  const sent = mount(<MentionLabels items={[topic, note]} onOpen={open} />);
  expect(sent.el.querySelector(".batch-ref-remove")).toBeNull();
  click(button(sent.el, `笔记 · ${note.label}`));
  expect(open).toHaveBeenCalledWith(note);
});

test("both chat transports send only kind and id, keeping attachments and replies intact", async () => {
  const api = vi.fn<AppApi>().mockImplementation(async () => Response.json({ turn: { id: 88 } }));
  const value: ChatSubmission = { text: "比较这两项", selected: "auto", attachments: [], mentions: [topic, note],
    reference: { reply_to: 11, quoted_role: "user", quoted_text: "旧消息" } };
  for (const attachments of [[], [new File(["abc"], "notes.txt")]]) await postChat(api, { ...value, attachments });
  const [[sendPath, send], [uploadPath, upload]] = api.mock.calls;
  const pointers = [{ kind: "topic", id: "7" }, { kind: "wiki", id: "7" }];
  expect(sendPath).toBe("chat/send");
  expect(JSON.parse(send!.body as string)).toEqual({ mentions: pointers, provider: "auto", text: value.text, reply_to: 11, quoted_role: "user" });
  expect(uploadPath).toBe("chat/upload");
  const form = upload!.body as FormData;
  expect(JSON.parse(String(form.get("mentions")))).toEqual(pointers);
  expect(form.get("reply_to")).toBe("11");
  expect((form.get("file") as File).name).toBe("notes.txt");
});

test("native speech fills the existing composer and can undo without sending", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("isSecureContext", true);
  class Speech {
    static current: Speech;
    onresult?: (event: { results: { transcript: string }[][] }) => void;
    onend?: () => void;
    constructor() { Speech.current = this; }
    start() {}
    stop() { this.onend?.(); }
    abort() {}
  }
  vi.stubGlobal("SpeechRecognition", Speech);
  const api = vi.fn<AppApi>();
  const send = vi.fn();
  const { el } = mount(<Composer api={api} send={send} draftText="已有草稿" />);
  const field = el.querySelector("textarea")!;
  act(() => field.setSelectionRange(field.value.length, field.value.length));
  click(button(el, "语音速记"));
  expect(button(el, "发送")?.disabled).toBe(true);
  act(() => Speech.current.onresult?.({ results: [[{ transcript: "明天联系设计师" }]] }));
  expect(el.textContent).toContain("明天联系设计师");
  expect(field.value).toBe("已有草稿");
  click(button(el, "填入"));
  expect(field.value).toBe("已有草稿 明天联系设计师");
  expect(send).not.toHaveBeenCalled();
  expect(api).not.toHaveBeenCalled();
  click(button(el, "撤销"));
  expect(field.value).toBe("已有草稿");
});
