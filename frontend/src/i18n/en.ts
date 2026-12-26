import spaces from "./en/spaces.ts";
import common from "./en/common.ts";
import chat from "./en/chat.ts";
import tasks from "./en/tasks.ts";
import settings from "./en/settings.ts";
import schedules from "./en/schedules.ts";
import memory from "./en/memory.ts";
import decisions from "./en/decisions.ts";
import plugins from "./en/plugins.ts";
import appearance from "./en/appearance.ts";
import wiki from "./en/wiki.ts";

export default {
  ...spaces,
  ...common,
  ...chat,
  ...tasks,
  ...settings,
  ...schedules,
  ...memory,
  ...decisions,
  ...plugins,
  ...appearance,
  ...wiki,
};
