import type { Message } from "./messages.ts";

export type Locale = "zh-CN" | "en";
export type Language = Locale | "auto";
export type LanguageSettings = { ui_locale: Language; reply_language: Language };
export const languageKey = "neko.ui_locale";
const replyKey = "neko.reply_language";
const listeners = new Set<() => void>();
let settings: LanguageSettings = { ui_locale: "zh-CN", reply_language: "zh-CN" };
let locale: Locale = "zh-CN";
let english: Record<Message, string> | undefined;
let revision = 0;

function deviceLanguages() {
  const browser = globalThis.navigator;
  return browser?.languages?.length ? browser.languages : browser?.language ? [browser.language] : [];
}

export function resolveLocale(value: Language, languages: readonly string[] = deviceLanguages()): Locale {
  if (value !== "auto") return value;
  for (const tag of languages) {
    if (/^en(?:[-_]|$)/i.test(tag)) return "en";
    if (/^zh(?:[-_]|$)/i.test(tag)) return "zh-CN";
  }
  return "zh-CN";
}

export const getLocale = () => locale;
export const getLanguages = () => settings;
export function subscribeLanguage(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function language(value: unknown): Language {
  return value === "en" || value === "auto" ? value : "zh-CN";
}

// Commit language, messages and document metadata together. A late import must
// never revert a newer choice (including a switch back to the current locale).
export async function setLanguages(next: LanguageSettings, persist = true) {
  const id = ++revision;
  const ui = language(next.ui_locale), reply = language(next.reply_language);
  const resolved = resolveLocale(ui);
  if (resolved === "en" && !english) english = (await import("./en.ts")).default;
  if (id !== revision) return;
  if (persist) {
    try {
      localStorage.setItem(languageKey, ui);
      localStorage.setItem(replyKey, reply);
    } catch { /* Private browsing: the server remains authoritative. */ }
  }
  if (typeof document !== "undefined") document.documentElement.lang = resolved;
  if (locale === resolved && settings.ui_locale === ui && settings.reply_language === reply) return;
  locale = resolved;
  settings = { ui_locale: ui, reply_language: reply };
  for (const listener of listeners) listener();
}

export function listenLanguages() {
  function sync() {
    let cached = settings;
    try {
      cached = { ui_locale: language(localStorage.getItem(languageKey)), reply_language: language(localStorage.getItem(replyKey)) };
    } catch { /* Storage unavailable. */ }
    return setLanguages(cached, false).catch(() => { document.documentElement.lang = locale; });
  }
  function storage(event: StorageEvent) {
    if (!event.key || event.key === languageKey || event.key === replyKey) void sync();
  }
  function system() {
    if (settings.ui_locale === "auto") void setLanguages(settings, false).catch(() => {});
  }
  window.addEventListener("storage", storage);
  window.addEventListener("languagechange", system);
  return { ready: sync(), dispose() {
    window.removeEventListener("storage", storage);
    window.removeEventListener("languagechange", system);
  } };
}

type Args<K> = K extends `${string}{2}${string}` ? [unknown, unknown, unknown]
  : K extends `${string}{1}${string}` ? [unknown, unknown] : K extends `${string}{0}${string}` ? [unknown] : [];

export function tr<K extends Message>(key: K, ...args: Args<K>): string {
  const text = locale === "en" ? english![key] : key;
  return args.length ? text.replace(/\{(\d+)\}/g, (_, index) => String(args[Number(index)])) : text;
}
