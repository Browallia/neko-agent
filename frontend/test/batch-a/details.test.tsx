import { expect, test, vi } from "vitest";
import { SearchDetailDialog } from "../../src/components/search-detail-dialog";
import { VoiceSettings } from "../../src/components/voice-settings";
import type { AppApi } from "../../src/lib/batch-a";
import { button, click, edit, mount, tick } from "./dom";

test("archived detail loads the full turn, uses a read-only preview and restores only on intent", async () => {
  vi.useFakeTimers();
  const turn = { id: 10, content: "我的完整原话", reply: "完整答复 <b>原样显示</b>", domain: "life", filed: 1, created_at: "2026-12-26T14:20:00+08:00" };
  const api = vi.fn<AppApi>().mockResolvedValue(Response.json(turn));
  const onQuote = vi.fn();
  const onRestore = vi.fn().mockResolvedValue(false);
  const { el } = mount(<SearchDetailDialog item={{ kind: "message", label: "短摘要", id: "10" }} api={api}
    spaceName={() => "生活"} onDismiss={() => {}} onQuote={onQuote} onRestore={onRestore} />);
  await tick();
  expect(api.mock.calls[0][0]).toBe("messages/10");
  expect(el.textContent).toContain(turn.reply);
  expect(el.textContent).toContain("生活");
  expect(el.querySelector("b, textarea")).toBeNull();
  click(button(el, "引用到聊天"));
  expect(onQuote).toHaveBeenCalledWith(turn);
  expect(onRestore).not.toHaveBeenCalled();
  click(button(el, "取消归档回主聊"));
  await tick();
  expect(onRestore).toHaveBeenCalledWith(turn);
  expect(el.querySelector('[role="alert"]')?.textContent).toContain("没能移回主会话");
});

test("voice settings send an explicit, minimal patch and surface host permission plainly", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("isSecureContext", true);
  const api = vi.fn<AppApi>().mockResolvedValueOnce(Response.json({ stt_configured: true }))
    .mockRejectedValueOnce(Object.assign(new Error("private diagnostic"), { status: 403 }));
  const onChange = vi.fn();
  const { el, render } = mount(<VoiceSettings api={api} configured={false} onChange={onChange} />);
  expect(el.querySelector("details")?.open).toBe(false);
  el.querySelector("details")!.open = true;
  edit(el.querySelector('input[type="url"]')!, "https://voice.example.test/v1");
  click(button(el, "保存"));
  await tick();
  expect(api.mock.calls[0][0]).toBe("settings");
  expect(JSON.parse(api.mock.calls[0][1]?.body as string)).toEqual({ stt_base_url: "https://voice.example.test/v1" });
  expect(onChange).toHaveBeenCalledExactlyOnceWith(true);
  expect(el.querySelector("input")?.value).toBe("");
  render(<VoiceSettings api={api} configured onChange={onChange} />);
  click(button(el, "关闭转写服务"));
  await tick();
  expect(JSON.parse(api.mock.calls[1][1]?.body as string)).toEqual({ stt_base_url: "" });
  expect(el.textContent).toContain("请在主机上修改语音设置");
  expect(el.textContent).not.toContain("private diagnostic");
});
