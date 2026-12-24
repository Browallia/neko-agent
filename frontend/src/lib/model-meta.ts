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
    name: "智能自动",
    tagline: "按路由规则自动选择模型",
    color: "var(--accent-primary)",
    soft: "var(--accent-soft)",
    track: "var(--accent-ring)",
  },
  agy: {
    key: "agy",
    name: "AGY",
    tagline: "本机 CLI · 深度推理与工具调用",
    color: "var(--brand-agy)",
    soft: "var(--brand-agy-soft)",
    track: "var(--brand-agy-track)",
    multiModel: true,
  },
  codex: {
    key: "codex",
    name: "Codex",
    tagline: "本机 CLI · 代码与工程分析",
    color: "var(--brand-codex)",
    soft: "var(--brand-codex-soft)",
    track: "var(--brand-codex-track)",
    multiModel: true,
  },
  claude: {
    key: "claude",
    name: "Claude",
    tagline: "本机 CLI · 对话与工具调用",
    color: "var(--brand-claude)",
    soft: "var(--brand-claude-soft)",
    track: "var(--brand-claude-track)",
    multiModel: true,
  },
  dsh: {
    key: "dsh",
    name: "DeepSeek DSH",
    tagline: "本机 CLI · DeepSeek Harness",
    color: "var(--brand-deepseek)",
    soft: "var(--brand-deepseek-soft)",
    track: "var(--brand-deepseek-track)",
    multiModel: true,
  },
  deepseek: {
    key: "deepseek",
    name: "DeepSeek",
    tagline: "云端 API · 流畅对话与工具调用",
    color: "var(--brand-deepseek)",
    soft: "var(--brand-deepseek-soft)",
    track: "var(--brand-deepseek-track)",
    multiModel: true,
  },
  ollama: {
    key: "ollama",
    name: "Ollama",
    tagline: "本机私有模型推理",
    color: "var(--brand-ollama)",
    soft: "var(--brand-ollama-soft)",
    track: "var(--brand-ollama-track)",
  },
  local: {
    key: "local",
    name: "本地规则",
    tagline: "离线零消耗记事",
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
    tier: "标准",
    tierTone: "medium",
    description: "云端通用对话与完整工具调用",
  },
  "deepseek-reasoner": {
    title: "DeepSeek Reasoner",
    tier: "推理",
    tierTone: "high",
    description: "深度推理 · 复杂分析与多步问题求解",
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
      ? { channel: "外部 API", channelTone: "api" as const }
      : {};
  return { ...display, ...channel, raw: raw || "default" };
}

function describeModel(provider: string, raw: string): ModelDisplay {
  if (!raw || raw === "default") {
    const pName =
      PROVIDER_META[provider as ProviderKey]?.name || provider.toUpperCase();
    return {
      title: "CLI 默认模型",
      tier: "默认",
      tierTone: "default",
      description: `跟随本机 ${pName} CLI 默认配置`,
      raw: "default",
    };
  }
  if (provider === "codex" && ["deepseek-chat", "deepseek-reasoner"].includes(raw)) {
    const reasoner = raw === "deepseek-reasoner";
    return {
      title: reasoner ? "DeepSeek Reasoner" : "DeepSeek Chat",
      tier: reasoner ? "推理" : "标准",
      tierTone: reasoner ? "high" : "medium",
      description: "通过 Codex CLI 运行 · 使用 DeepSeek API 余额",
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
    xhigh: ["XHigh", "xhigh", "深度推理档位"],
    high: ["High", "high", "高推理档位"],
    medium: ["Medium", "medium", "均衡推理档位"],
    low: ["Low", "low", "快速响应档位"],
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
    tagline: d?.tagline || "自定义执行器", color: /^#[0-9a-f]{6}$/i.test(d?.badge_color || "") ? d!.badge_color! : PROVIDER_META.auto.color };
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
  return ["agy", "codex", "claude", "dsh", "deepseek", "ollama",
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
  const keys = new Set(["agy", "codex", "claude", "dsh", "codex_provider", ...Object.keys(routes),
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
    .replace("weekly", "7 天")
    .replace("168h", "7 天")
    .replace("5h", "5 小时");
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
  const exact = new Date(time).toLocaleString("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  }) + " 重置";
  const minutes = Math.ceil((time - now) / 60000);
  const hours = Math.floor(minutes / 60);
  const remaining = minutes <= 0 ? "已到重置时间" : hours >= 24
    ? `${Math.floor(hours / 24)} 天 ${hours % 24} 小时后重置`
    : `${hours ? hours + " 小时 " : ""}${minutes % 60} 分钟后重置`;
  return { exact, remaining };
}
