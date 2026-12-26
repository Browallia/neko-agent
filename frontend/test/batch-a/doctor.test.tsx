import { expect, test, vi } from "vitest";
import { DoctorPanel } from "../../src/components/doctor-panel";
import type { AppApi } from "../../src/lib/batch-a";
import { button, click, mount, tick } from "./dom";

const human = [
  { id: "system", title: "本机服务与资料库", status: "ok", message: "服务运行稳定。" },
  { id: "network", title: "手机扫码与访问", status: "warn", message: "手机可以在同一网络访问。", action: "打开设备与连接" },
  { id: "models", title: "对话账号与模型", status: "error", message: "请重新登录。", action: "去账号设置" },
];
const tech = "SQLite=ready / HOST=[hidden]";

test("only human text appears by default; host copies the exact redacted payload, with details folded", async () => {
  vi.useFakeTimers();
  const write = vi.fn().mockResolvedValue(undefined);
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(write);
  const api = vi.fn<AppApi>().mockImplementation(async () => Response.json({ human, assistant_prompt: tech }));
  const onAction = vi.fn();
  const { el } = mount(<DoctorPanel api={api} onDismiss={() => {}} onAction={onAction} />);
  await tick();
  expect(el.querySelector(".batch-doctor-card h3")?.textContent).toBe("对话账号与模型");
  expect(el.querySelector(".batch-doctor-summary")?.textContent).toContain("1 项需处理");
  expect(el.querySelector(".batch-doctor-summary")?.textContent).toContain("1 项可优化");
  expect(el.querySelector(".batch-doctor-summary")?.textContent).toContain("1 项正常");
  expect(el.querySelector("details")?.open).toBe(false);
  expect(el.querySelector(".batch-doctor-body")?.innerHTML.replace(/<pre[\s\S]*?<\/pre>/, "")).not.toMatch(/SQLite|FTS|HTTP|502|provider_id|loopback/);
  click(button(el, "复制脱敏诊断给编程助手排查"));
  await tick();
  expect(write).toHaveBeenCalledWith(tech);
  click(button(el, "去账号设置"));
  expect(onAction).toHaveBeenCalledWith("models");
  click(button(el, "重新检查"));
  await tick();
  expect(api.mock.calls.map(([path, options]) => [path, options?.method, options?.body])).toEqual([
    ["system/doctor", "POST", '{"force":false}'], ["system/doctor", "POST", '{"force":true}'],
  ]);
});

test("paired devices do not receive a copy action or technical details", async () => {
  vi.useFakeTimers();
  const api = vi.fn<AppApi>().mockResolvedValue(Response.json({ human, tech: [{ reason: tech }] }));
  const { el } = mount(<DoctorPanel api={api} onDismiss={() => {}} onAction={() => {}} />);
  await tick();
  expect(el.querySelector(".batch-diagnostic-copy, .batch-diagnostic-details")).toBeNull();
  expect(el.textContent).not.toContain(tech);
});
