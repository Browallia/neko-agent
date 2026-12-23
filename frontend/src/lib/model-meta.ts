export type ProviderKey =
  | "auto"
  | "agy"
  | "codex"
  | "claude"
  | "dsh"
  | "deepseek"
  | "ollama"
  | "local";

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
