import { act } from "react";
import { expect, test, vi } from "vitest";
import { EventReviewSettings } from "../../src/components/event-review-settings";
import { setLanguages } from "../../src/i18n/index.ts";
import { button, click, edit, mount } from "./dom";

const url = "settings/event-review";
const initial = { revision: "first", repos: [] };
const response = (value: unknown) => new Response(JSON.stringify(value));

async function open(root: ParentNode) {
  await act(async () => {
    const section = root.querySelector("details")!;
    section.open = true;
    section.dispatchEvent(new Event("toggle"));
  });
}

function submit(root: ParentNode) {
  return act(async () => { root.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
}

test("loads on open and lets a host add, edit and delete opt-in repositories", async () => {
  const api = vi.fn(async (_path: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      const { repos } = JSON.parse(String(init.body));
      return response({ revision: "saved", repos });
    }
    return response(initial);
  });
  const { el } = mount(<EventReviewSettings api={api} />);
  expect(api).not.toHaveBeenCalled();
  await open(el);
  click(button(el, "添加仓库"));
  const checkbox = el.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
  const delivery = el.querySelector<HTMLSelectElement>("select")!;
  expect(checkbox.checked).toBe(false);
  expect(el.querySelectorAll('input[type="checkbox"]')).toHaveLength(1);
  expect(delivery.value).toBe("silent");
  edit(el.querySelector("input")!, "gitlab:git.example.org:org/team/repo");
  click(checkbox);
  const fullAccess = el.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')[1];
  expect(fullAccess.checked).toBe(false);
  expect(el.querySelector(`#${fullAccess.getAttribute("aria-describedby")}`)?.textContent).toContain("第一阶段仍严格隔离");
  act(() => {
    delivery.value = "summary";
    delivery.dispatchEvent(new Event("change", { bubbles: true }));
  });
  edit(el.querySelector("textarea")!, "eng/red-lines,eng/standards\neng/red-lines");
  await submit(el);
  expect(api.mock.calls[1][0]).toBe(url);
  expect(JSON.parse(String(api.mock.calls[1][1]?.body))).toEqual({ revision: "first", repos: [{
    repo: "gitlab:git.example.org:org/team/repo", two_stage_review: true, stage2_full_access: false, delivery: "summary", path: "",
    wiki_pages: ["eng/red-lines", "eng/standards"],
  }] });
  expect(el.textContent).toContain("1 个仓库已启用");
  expect(el.textContent).toContain("评审设置已保存。");
  click(button(el, "移除仓库"));
  await submit(el);
  expect(JSON.parse(String(api.mock.calls[2][1]?.body))).toEqual({ revision: "saved", repos: [] });
});

test("saves Full Access explicitly and clears it when two-stage review is switched off", async () => {
  const api = vi.fn(async (_path: string, init?: RequestInit) =>
    response(init?.method === "PUT" ? JSON.parse(String(init.body)) : initial));
  await setLanguages({ ui_locale: "en", reply_language: "en" }, false);
  try {
    const { el } = mount(<EventReviewSettings api={api} />);
    await open(el);
    click(button(el, "Add repository"));
    edit(el.querySelector("input")!, "org/widget");
    const switches = () => el.querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
    click(switches()[0]);
    expect(el.textContent).toContain("Allow Full Access in Stage 2");
    expect(el.textContent).toContain("The host still does not automatically post PR comments.");
    click(switches()[1]);
    await submit(el);
    expect(JSON.parse(String(api.mock.calls[1][1]?.body)).repos[0].stage2_full_access).toBe(true);
    expect(switches()[1].checked).toBe(true);
    click(switches()[0]);
    expect(switches()).toHaveLength(1);
    await submit(el);
    expect(JSON.parse(String(api.mock.calls[2][1]?.body)).repos[0]).toMatchObject({
      two_stage_review: false, stage2_full_access: false,
    });
    click(switches()[0]);
    expect(switches()[1].checked).toBe(false);
  } finally {
    await setLanguages({ ui_locale: "zh-CN", reply_language: "zh-CN" }, false);
  }
});

test("a stale save keeps the draft visible and cannot overwrite the newer configuration", async () => {
  const api = vi.fn(async (_path: string, init?: RequestInit) => {
    if (init?.method === "PUT") throw { detail: "event_review_conflict" };
    return response(initial);
  });
  const { el } = mount(<EventReviewSettings api={api} />);
  await open(el);
  click(button(el, "添加仓库"));
  edit(el.querySelector("input")!, "org/widget");
  await submit(el);
  expect(el.querySelector('[role="alert"]')?.textContent).toContain("配置已在别处更新");
  expect(el.querySelector("input")?.value).toBe("org/widget");
  expect((button(el, "保存评审设置") as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { button(el, "放弃修改并重新读取")!.click(); });
  expect(el.textContent).toContain("尚未配置评审仓库。");
});

test("paired-device denial does not show the editor and uses English when selected", async () => {
  await setLanguages({ ui_locale: "en", reply_language: "en" }, false);
  try {
    const api = vi.fn(async () => { throw { detail: "event_review_host_only" }; });
    const { el } = mount(<EventReviewSettings api={api} />);
    await open(el);
    expect(el.textContent).toContain("External event reviews (safety & privacy)");
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("Use host access");
    expect(el.querySelector('button[type="submit"]')).toBeNull();
  } finally {
    await setLanguages({ ui_locale: "zh-CN", reply_language: "zh-CN" }, false);
  }
});
