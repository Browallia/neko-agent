import { useRef, useState, act, type RefObject } from "react";
import { expect, test, vi } from "vitest";
import { useComposerPermissions, type ComposerPermissions } from "../../src/hooks/use-composer-permissions";
import { ChatComposer } from "../../src/components/chat-composer";
import { MentionLabels } from "../../src/components/reference-labels";
import { clearAgentToken, saveAgentToken } from "../../src/lib/agent-token";
import { mentionAt, type AppApi, type MentionRef } from "../../src/lib/batch-a";
import { postChat } from "../../src/lib/chat-input";
import type { ChatSubmission, Quote } from "../../src/lib/chat-types";
import { button, click, edit, key, mount, tick } from "./dom";

const topic: MentionRef = { kind: "topic", id: "7", label: "装修计划", space_slug: "home" };
const note: MentionRef = { kind: "wiki", id: "7", label: "水电笔记" };
const suggest = async () => Response.json({ items: [topic, note] });

function Composer({ api, send = () => {}, initial = [], failedChat = [], draftText = "", voiceConfigured = false, permissions }: {
  api: AppApi; send?: () => void; initial?: MentionRef[]; failedChat?: ChatSubmission[]; draftText?: string; voiceConfigured?: boolean; permissions?: ComposerPermissions;
}) {
  const input = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState(draftText);
  const [mentions, setMentions] = useState(initial);
  const [quote, setQuote] = useState<Quote>();
  const [files, setFiles] = useState<File[]>([]);
  const [failed, setFailed] = useState(failedChat);
  return <ChatComposer permissions={permissions} api={api} mentions={mentions} onMentions={setMentions} voiceConfigured={voiceConfigured} onVoiceConnection={() => {}}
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
  const { el } = mount(<Composer api={api} send={send} draftText="已有草稿" permissions={{ mode: "standard", save: vi.fn() }} />);
  const field = el.querySelector("textarea")!;
  act(() => field.setSelectionRange(field.value.length, field.value.length));
  expect(button(el, "语音速记")?.nextElementSibling).toBe(button(el, "执行权限：标准权限"));
  click(button(el, "执行权限：标准权限"));
  click(button(el, "语音速记"));
  expect(el.querySelector(".composer-perm-popover")).toBeNull();
  expect(button(el, "执行权限：标准权限")?.disabled).toBe(true);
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

function PermissionComposer({ api, notify, authGeneration, intranetAccess }: {
  api: AppApi; notify: (notice: { message: string }) => void; authGeneration?: RefObject<number>; intranetAccess?: string;
}) {
  const [stats, setStats] = useState<{ settings: { execution_permission_mode: string; intranet_access?: string } } | undefined>({
    settings: { execution_permission_mode: "standard", intranet_access: intranetAccess },
  });
  const generation = useRef(0);
  const permissions = useComposerPermissions(api, stats?.settings, setStats, authGeneration ?? generation, notify, false);
  return <Composer api={api} permissions={permissions} />;
}

function option(el: HTMLElement, mode: string) {
  return el.querySelector<HTMLButtonElement>(`.composer-perm-option[data-mode="${mode}"]`)!;
}

test("permission picker opens without saving, dismisses by keyboard or pointer and is exclusive with mentions", () => {
  const api = vi.fn<AppApi>().mockImplementation(suggest);
  const save = vi.fn();
  const { el } = mount(<Composer api={api} permissions={{ mode: "standard", save }} />);
  const trigger = button(el, "执行权限：标准权限")!;
  click(button(el, "随手引用"));
  expect(el.querySelector(".batch-mention-popover")).not.toBeNull();
  click(trigger);
  expect(el.querySelector(".batch-mention-popover")).toBeNull();
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  expect(document.activeElement).toBe(el.querySelector(".composer-perm-popover"));
  key(document.activeElement!, "Escape");
  expect(document.activeElement).toBe(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  click(trigger);
  click(button(el, "随手引用"));
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  click(trigger);
  const field = el.querySelector("textarea")!;
  field.addEventListener("pointerdown", event => event.stopPropagation(), { once: true });
  act(() => field.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  click(trigger);
  expect(option(el, "standard").getAttribute("aria-pressed")).toBe("true");
  click(option(el, "standard"));
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(save).not.toHaveBeenCalled();
});

test.each(["trigger", "option"])("permission picker keeps a %s click after focusout without a target", async target => {
  const save = vi.fn().mockResolvedValue(undefined);
  const { el } = mount(<Composer api={vi.fn()} permissions={{ mode: "standard", save }} />);
  const trigger = button(el, "执行权限：标准权限")!;
  click(trigger);
  const panel = el.querySelector(".composer-perm-popover")!;
  const clicked = target === "trigger" ? trigger : option(el, "full_access");
  expect(document.activeElement).toBe(panel);
  // A WebKit button click can blur the panel without focusing the button before click.
  act(() => clicked.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })));
  act(() => panel.dispatchEvent(new FocusEvent("focusout", { bubbles: true, relatedTarget: null })));
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  await act(async () => clicked.click());
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  if (target === "option") expect(save).toHaveBeenCalledExactlyOnceWith("full_access");
  else expect(save).not.toHaveBeenCalled();
});

test.each(["option", "trigger"])("permission picker stays open for internal focus but closes when focus leaves the %s", from => {
  const { el } = mount(<Composer api={vi.fn()} permissions={{ mode: "standard", save: vi.fn() }} />);
  const trigger = button(el, "执行权限：标准权限")!;
  click(trigger);
  for (const control of [option(el, "standard"), option(el, "full_access"), trigger, option(el, "standard")]) {
    act(() => control.focus());
    expect(document.activeElement).toBe(control);
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
  }
  if (from === "trigger") act(() => trigger.focus());
  const field = el.querySelector("textarea")!;
  act(() => field.focus());
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(field);
});

test("permission picker handles Escape from the trigger or body, but not while composing", () => {
  const { el } = mount(<Composer api={vi.fn()} permissions={{ mode: "standard", save: vi.fn() }} />);
  const trigger = button(el, "执行权限：标准权限")!;
  click(trigger);
  act(() => trigger.focus());
  key(trigger, "Escape", { isComposing: true });
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  key(trigger, "Escape");
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(trigger);
  click(trigger);
  act(() => el.querySelector<HTMLElement>(".composer-perm-popover")!.blur());
  expect(document.activeElement).toBe(document.body);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  key(document.body, "Escape");
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
});

test("permission change sends just the selected mode and updates the shield only after saving", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>();
  let finish!: (response: Response) => void;
  api.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const notify = vi.fn();
  const { el } = mount(<PermissionComposer api={api} notify={notify} />);
  click(button(el, "执行权限：标准权限"));
  expect(api).not.toHaveBeenCalled();
  click(option(el, "full_access"));
  expect(option(el, "full_access").disabled).toBe(true);
  click(option(el, "full_access"));
  expect(api).toHaveBeenCalledTimes(1);
  const [path, request] = api.mock.calls[0];
  expect(path).toBe("settings");
  expect(request?.method).toBe("PUT");
  expect(JSON.parse(request?.body as string)).toEqual({ execution_permission_mode: "full_access" });
  expect(button(el, "执行权限：标准权限")?.querySelector(".lucide-shield-check")).toBeTruthy();
  await act(async () => finish(Response.json({ execution_permission_mode: "full_access" })));
  const trigger = button(el, "执行权限：全部权限")!;
  expect(trigger.querySelector(".lucide-shield")).not.toBeNull();
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(trigger);
  expect(notify).toHaveBeenCalledExactlyOnceWith({ message: "已切换为全部权限，从下一条消息和新任务起生效。" });
});

test("permission picker rejects an unconfirmed setting and becomes read-only on 403", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>().mockResolvedValueOnce(Response.json({ execution_permission_mode: "standard" }))
    .mockRejectedValueOnce(Object.assign(new Error("internal diagnostic"), { status: 403 }));
  const notify = vi.fn();
  const { el } = mount(<PermissionComposer api={api} notify={notify} />);
  const trigger = button(el, "执行权限：标准权限")!;
  click(trigger);
  click(option(el, "full_access"));
  await tick();
  expect(el.querySelector('[role="alert"]')?.textContent).toBe("没能保存权限，请稍后再试。");
  expect(option(el, "standard").getAttribute("aria-pressed")).toBe("true");
  expect(option(el, "full_access").disabled).toBe(false);
  expect(notify).not.toHaveBeenCalled();
  click(option(el, "full_access"));
  await tick();
  expect(el.textContent).toContain("这台设备只能查看权限");
  expect(el.textContent).not.toContain("internal diagnostic");
  expect(option(el, "standard").getAttribute("aria-pressed")).toBe("true");
  expect(option(el, "full_access").disabled).toBe(true);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  expect(notify).not.toHaveBeenCalled();
});

test("permission change ignores a response from a previous auth generation", async () => {
  const api = vi.fn<AppApi>();
  let finish!: (response: Response) => void;
  api.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const authGeneration = { current: 0 };
  const notify = vi.fn();
  const { el } = mount(<PermissionComposer api={api} notify={notify} authGeneration={authGeneration} />);
  click(button(el, "执行权限：标准权限"));
  click(option(el, "full_access"));
  expect(api).toHaveBeenCalledTimes(1);
  authGeneration.current++;
  await act(async () => finish(Response.json({ execution_permission_mode: "full_access" })));
  expect(button(el, "执行权限：标准权限")).toBeDefined();
  expect(notify).not.toHaveBeenCalled();
});

test.each([undefined, "off"])("paired permission picker is read-only with intranet_access=%s", intranetAccess => {
  saveAgentToken("neko_dev_" + "A".repeat(43));
  try {
    const api = vi.fn<AppApi>();
    const { el } = mount(<PermissionComposer api={api} notify={vi.fn()} intranetAccess={intranetAccess} />);
    click(button(el, "执行权限：标准权限"));
    expect(el.querySelector('[role="status"]')?.textContent).toContain("这台设备只能查看权限");
    expect(el.textContent?.includes("未单独设置内网访问时")).toBe(intranetAccess === undefined);
    expect(option(el, "standard").disabled).toBe(true);
    expect(option(el, "full_access").disabled).toBe(true);
    click(option(el, "full_access"));
    expect(api).not.toHaveBeenCalled();
  } finally {
    clearAgentToken();
  }
});
