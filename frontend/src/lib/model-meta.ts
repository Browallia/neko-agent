import { tr, getLocale } from "../i18n/index.ts";
export type ProviderKey = string;

export type ProviderMeta = {
  key: ProviderKey;
  name: string;
  tagline: string;
  color: string;
  soft: string;
  track: string;
  multiModel?: boolean;
};

export const PROVIDER_ORDER: ProviderKey[] = [
  "auto",
  "copilot",
  "agy",
  "codex",
  "claude",
  "dsh",
  "deepseek",
  "ollama",
  "local",
];

export const PROVIDER_META: Record<ProviderKey, ProviderMeta> = {
  auto: {
    key: "auto",
    get name() { return tr("智能自动"); },
    get tagline() { return tr("按你的偏好自动选择模型"); },
    color: "var(--accent-primary)",
    soft: "var(--accent-soft)",
    track: "var(--accent-ring)",
  },
  agy: {
    key: "agy",
    name: "AGY",
    get tagline() { return tr("本机运行 · 适合复杂分析"); },
    color: "var(--brand-agy)",
    soft: "var(--brand-agy-soft)",
    track: "var(--brand-agy-track)",
    multiModel: true,
  },
  codex: {
    key: "codex",
    name: "Codex",
    get tagline() { return tr("本机运行 · 适合写代码和分析项目"); },
    color: "var(--brand-codex)",
    soft: "var(--brand-codex-soft)",
    track: "var(--brand-codex-track)",
    multiModel: true,
  },
  claude: {
    key: "claude",
    name: "Claude",
    get tagline() { return tr("本机运行 · 适合对话和处理任务"); },
    color: "var(--brand-claude)",
    soft: "var(--brand-claude-soft)",
    track: "var(--brand-claude-track)",
    multiModel: true,
  },
  copilot: {
    key: "copilot",
    name: "GitHub Copilot",
    get tagline() { return tr("本机运行 · 原生 Copilot ACP 协议与实时纠偏"); },
    color: "var(--brand-copilot)",
    soft: "var(--brand-copilot-soft)",
    track: "var(--brand-copilot-track)",
    multiModel: true,
  },
  dsh: {
    key: "dsh",
    name: "DeepSeek DSH",
    get tagline() { return tr("在本机使用 DeepSeek 处理任务"); },
    color: "var(--brand-deepseek)",
    soft: "var(--brand-deepseek-soft)",
    track: "var(--brand-deepseek-track)",
    multiModel: true,
  },
  deepseek: {
    key: "deepseek",
    name: "DeepSeek",
    get tagline() { return tr("云端服务 · 适合对话和处理任务"); },
    color: "var(--brand-deepseek)",
    soft: "var(--brand-deepseek-soft)",
    track: "var(--brand-deepseek-track)",
    multiModel: true,
  },
  ollama: {
    key: "ollama",
    name: "Ollama",
    get tagline() { return tr("本机私有模型推理"); },
    color: "var(--brand-ollama)",
    soft: "var(--brand-ollama-soft)",
    track: "var(--brand-ollama-track)",
  },
  local: {
    key: "local",
    get name() { return tr("本地规则"); },
    get tagline() { return tr("离线零消耗记事"); },
    color: "var(--brand-local)",
    soft: "var(--brand-local-soft)",
    track: "var(--border-subtle)",
  },
};

export type ModelDisplay = {
  channel?: string;
  channelTone?: "provider" | "api" | "native" | "deepseek";
  title: string;
  tier?: string;
  tierTone?: "xhigh" | "high" | "medium" | "low" | "fast" | "default";
  description: string;
  raw: string;
};

const KNOWN_MODELS: Record<string, Omit<ModelDisplay, "raw">> = {
  "deepseek-chat": {
    title: "DeepSeek Chat",
    get tier() { return tr("标准"); },
    tierTone: "medium",
    get description() { return tr("云端通用对话与完整工具调用"); },
  },
  "deepseek-reasoner": {
    title: "DeepSeek Reasoner",
    get tier() { return tr("推理"); },
    tierTone: "high",
    get description() { return tr("深度推理 · 复杂分析与多步问题求解"); },
  },
};

export type ChannelInfo = {
  channel: string;
  kind: NonNullable<ModelDisplay["channelTone"]>;
  base_model?: string;
};
export type CodexChannels = Record<string, ChannelInfo>;

export function formatModelDisplay(
  provider: string,
  modelId: string | null | undefined,
  channelInfo?: ChannelInfo,
): ModelDisplay {
  const raw = (modelId || "").trim();
  const slug = channelInfo?.base_model?.trim() || raw.replace(/^api-[a-f0-9]{6,32}--(.+)$/, "$1");
  const display = describeModel(provider, slug);
  const channel = channelInfo?.channel
    ? { channel: channelInfo.channel, channelTone: channelInfo.kind }
    : /^api-[a-f0-9]+--/.test(raw)
      ? { channel: tr("外部 API"), channelTone: "api" as const }
      : {};
  return { ...display, ...channel, raw: raw || "default" };
}

function describeModel(provider: string, raw: string): ModelDisplay {
  if (provider === "copilot" && raw === "auto") {
    return {
      title: tr("Copilot 自动路由"),
      tier: tr("自动"),
      tierTone: "default",
      description: tr("由 GitHub Copilot 根据任务自动挑选最合适的模型"),
      raw: "auto",
    };
  }
  if (!raw || raw === "default") {
    const pName =
      PROVIDER_META[provider as ProviderKey]?.name || provider.toUpperCase();
    return {
      title: tr("本机默认模型"),
      tier: tr("默认"),
      tierTone: "default",
      description: tr("使用本机为 {0} 设置的默认模型", pName),
      raw: "default",
    };
  }
  if (provider === "codex" && ["deepseek-chat", "deepseek-reasoner"].includes(raw)) {
    const reasoner = raw === "deepseek-reasoner";
    return {
      title: reasoner ? "DeepSeek Reasoner" : "DeepSeek Chat",
      tier: reasoner ? tr("推理") : tr("标准"),
      tierTone: reasoner ? "high" : "medium",
      description: tr("通过本机 Codex 运行 · 使用 DeepSeek 的服务余额"),
      raw,
    };
  }
  const known = KNOWN_MODELS[raw];
  if (known) {
    return { ...known, raw };
  }
  // Graceful automatic parsing for unknown or future model slugs
  const tierMatch = raw.match(/-(xhigh|high|medium|low)$/i);
  const tierRaw = tierMatch?.[1]?.toLowerCase();
  const baseSlug = tierMatch ? raw.slice(0, -tierMatch[0].length) : raw;
  const title = baseSlug
    .split(/[-_]+/)
    .map((part) => {
      if (/^gpt$/i.test(part)) return "GPT";
      if (/^\d/.test(part)) return part;
      return part.charAt(0).toUpperCase() + part.slice(1);
    })
    .join(" ")
    .replace(/^GPT (?=[0-9])/, "GPT-")
    .replace(/^(Claude \w+ \d+) (\d+)(?= |$)/, "$1.$2");
  const tierMap: Record<string, [string, ModelDisplay["tierTone"], string]> = {
    xhigh: ["XHigh", "xhigh", tr("适合深入分析")],
    high: ["High", "high", tr("适合复杂分析")],
    medium: ["Medium", "medium", tr("兼顾速度与分析深度")],
    low: ["Low", "low", tr("适合快速问答")],
  };
  const parsedTier = tierRaw ? tierMap[tierRaw] : undefined;
  return {
    title,
    tier: parsedTier?.[0],
    tierTone: parsedTier?.[1],
    description: parsedTier?.[2] || raw,
    raw,
  };
}

export type DynamicProviders = Record<string, {
  display_name: string;
  tagline: string;
  badge_color?: string;
  models: string[];
  health: { available: boolean };
  capabilities: { supports_main_chat: boolean; supports_subtasks: boolean };
}>;

export function resolveProviderMeta(key: string, dynamic?: DynamicProviders): ProviderMeta {
  if (Object.prototype.hasOwnProperty.call(PROVIDER_META, key)) return PROVIDER_META[key];
  const d = dynamic?.[key];
  return { ...PROVIDER_META.auto, key, multiModel: true, name: d?.display_name || key,
    tagline: d?.tagline || tr("自定义执行器"), color: /^#[0-9a-f]{6}$/i.test(d?.badge_color || "") ? d!.badge_color! : PROVIDER_META.auto.color };
}

export function providerOrder(dynamic?: DynamicProviders): string[] {
  return [...PROVIDER_ORDER, ...Object.keys(dynamic || {}).filter(k => dynamic![k].capabilities.supports_main_chat)];
}

export function mainPluginModels(dynamic?: DynamicProviders, notices?: Record<string, string>) {
  return Object.fromEntries(Object.entries(dynamic || {}).map(([key, p]) => [key,
    p.capabilities.supports_main_chat && p.health.available && !notices?.[key] ? p.models : [],
  ]));
}

export function subtaskProviders(dynamic?: DynamicProviders) {
  return ["agy", "codex", "claude", "copilot", "dsh", "deepseek", "ollama",
    ...Object.keys(dynamic || {}).filter(key => dynamic![key].capabilities.supports_subtasks)];
}

export function dispatchPattern(dynamic?: DynamicProviders) {
  const ids = ["auto", ...subtaskProviders(dynamic)].filter(key => /^[a-z][a-z0-9_-]*$/.test(key));
  return new RegExp(`^/(?:dispatch|派发)\\s+(${ids.sort((a, b) => b.length - a.length).join("|")})(?:\\s+|$)`, "i");
}

/** Cloud balances and local models remain in the details, not in the CLI count. */
export function quotaProviders(
  models: Record<string, string | null> = {},
  routes: Record<string, string[]> = {},
  quotas: Record<string, { source: string; rings?: unknown[]; kind?: "extra" }> = {},
  providers: DynamicProviders = {},
) {
  const keys = new Set(["agy", "codex", "claude", "copilot", "dsh", "codex_provider", ...Object.keys(routes),
    ...Object.keys(models), ...Object.keys(quotas), ...Object.keys(providers)]);
  return [...keys].filter(key => {
    if (["auto", "local", "ollama", "deepseek"].includes(key)) return false;
    const info = quotas[key];
    if (info?.kind === "extra") return Boolean(info.rings?.length);
    return Boolean(models[key] || routes[key]?.length || info?.rings?.length ||
      (info?.source && info.source !== "未配置") || providers[key]?.health.available);
  });
}

export function quotaOrbit(count: number, index: number) {
  const step = count <= 2 ? 4.5 : 7.5 / (count - 1);
  return { r: 12.5 - index * step, strokeWidth: Math.min(count < 3 ? 2.3 : 2.05, step * .66) };
}

export function formatBucketLabel(label: string) {
  return label
    .replace("Claude and GPT", "Claude / GPT")
    .replace("weekly", tr("7 天"))
    .replace("168h", tr("7 天"))
    .replace("5h", tr("5 小时"));
}

/** Quota percentages are remaining capacity, never spend or currency. */
export function quotaTone(percent?: number) {
  if (percent == null || !Number.isFinite(percent)) return "unknown";
  return percent <= 15 ? "danger" : percent <= 30 ? "warn" : "normal";
}

export function quotaReset(reset: string | undefined, now: number) {
  if (!reset) return;
  const time = Date.parse(reset);
  if (!Number.isFinite(time)) return;
  const exact = new Date(time).toLocaleString(getLocale(), {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  }) + tr(" 重置");
  const minutes = Math.ceil((time - now) / 60000);
  const hours = Math.floor(minutes / 60);
  const remaining = minutes <= 0 ? tr("已到重置时间") : hours >= 24
    ? tr("{0} 天 {1} 小时后重置", Math.floor(hours / 24), hours % 24)
    : tr("{0}{1} 分钟后重置", hours ? hours + tr(" 小时 ") : "", minutes % 60);
  return { exact, remaining };
}
