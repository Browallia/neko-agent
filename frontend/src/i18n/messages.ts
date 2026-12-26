// Chinese source text doubles as the key. Type-only imports keep the catalog out of the runtime bundle.
export type Message =
  | typeof import("./zh/spaces.ts").default[number]
  | typeof import("./zh/common.ts").default[number]
  | typeof import("./zh/chat.ts").default[number]
  | typeof import("./zh/tasks.ts").default[number]
  | typeof import("./zh/settings.ts").default[number]
  | typeof import("./zh/schedules.ts").default[number]
  | typeof import("./zh/memory.ts").default[number]
  | typeof import("./zh/decisions.ts").default[number]
  | typeof import("./zh/plugins.ts").default[number]
  | typeof import("./zh/appearance.ts").default[number]
  | typeof import("./zh/wiki.ts").default[number];
