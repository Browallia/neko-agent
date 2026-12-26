import { getLocale, type Locale } from "./index.ts";

// These two strings are persisted as editable data, not just displayed as UI.
// Both must be recognizable even when the English catalog was never requested.
const watchInstructions: Record<Locale, string> = {
  "zh-CN": "只在有重要变化时提醒我，并告诉我发生了什么。",
  en: "Only alert me to important changes and tell me what changed.",
};

export function watchInstruction(saved?: string) {
  return saved === undefined || Object.values(watchInstructions).includes(saved)
    ? watchInstructions[getLocale()] : saved;
}
