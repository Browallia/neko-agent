import { expect, test, vi } from "vitest";
import { Connection, DshConnection, useConnections, type AccountAPI } from "../../src/components/connections";
import { button, click, mount, tick } from "./dom";

test.each(["copilot", "dsh"])("%s Check again forces one probe; mount and polls use the cache", async service => {
  vi.useFakeTimers();
  const refresh = vi.fn(async () => {});
  const api = vi.fn<AccountAPI>().mockImplementation(async path => Response.json({
    agy: { status: "ready" }, codex: { status: "ready" }, deepseek: { status: "ready" },
    copilot: { status: "logged_out", probing: path.endsWith("?refresh=1") },
  }));
  function Panel() {
    const accounts = useConnections(api, refresh, true);
    return service === "copilot"
      ? <Connection accounts={accounts} service="copilot" />
      : <DshConnection accounts={accounts} />;
  }
  const { el } = mount(<Panel />);
  await tick();
  expect(api).toHaveBeenCalledExactlyOnceWith("providers/auth");
  click(button(el, "重新检测"));
  await tick();
  expect(api).toHaveBeenLastCalledWith("providers/auth?refresh=1");
  expect(refresh).toHaveBeenCalledTimes(1);
  await tick(4000);
  expect(refresh).toHaveBeenCalledTimes(2);
  await tick(4000);
  expect(api.mock.calls.map(([path]) => path)).toEqual(["providers/auth", "providers/auth?refresh=1", "providers/auth"]);
});
