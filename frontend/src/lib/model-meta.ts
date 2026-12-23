export type ProviderKey =
  | "auto"
  | "agy"
  | "codex"
  | "claude"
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
  "gemini-4-neon-xhigh": {
    title: "Gemini 4 Neon",
    tier: "XHigh",
    tierTone: "xhigh",
    description: "最高推理深度 · 复杂架构与深度分析",
  },
  "gemini-4-neon-high": {
    title: "Gemini 4 Neon",
    tier: "High",
    tierTone: "high",
    description: "强推理档位 · 复杂问答与多步工具调用",
  },
  "gemini-4-neon-medium": {
    title: "Gemini 4 Neon",
    tier: "Medium",
    tierTone: "medium",
    description: "均衡主力档位 · 速度与质量兼顾",
  },
  "gemini-4-neon-low": {
    title: "Gemini 4 Neon",
    tier: "Low",
    tierTone: "low",
    description: "轻量低延迟 · 日常对话与随手记录",
  },
  "gemini-4-carbon-medium": {
    title: "Gemini 4 Carbon",
    tier: "Medium",
    tierTone: "fast",
    description: "轻快高效 · 轻量任务与快速整理",
  },
  "claude-sonnet-5-5-medium": {
    title: "Claude Sonnet 5.5",
    tier: "Medium",
    tierTone: "medium",
    description: "自然细腻的中文表达与代码写作",
  },
  "gpt-6.3-astra": {
    title: "GPT-6.3 Astra",
    tier: "旗舰",
    tierTone: "high",
    description: "旗舰编码与工程分析模型",
  },
  "gpt-6.2-sol": {
    title: "GPT-6.2 Sol",
    tier: "高速",
    tierTone: "fast",
    description: "轻盈敏捷的日常推理响应",
  },
  "gpt-6.2-astra": {
    title: "GPT-6.2 Astra",
    tier: "稳定",
    tierTone: "medium",
    description: "稳定可靠的通用代码与分析",
  },
  "deepseek-flash": {
    title: "DeepSeek Flash",
    tier: "极速",
    tierTone: "fast",
    description: "关闭思考链 · 极低延迟流畅对话",
  },
  "deepseek-chat": {
    title: "DeepSeek Chat",
    tier: "标准",
    tierTone: "medium",
    description: "云端通用对话与完整工具调用",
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
  if (provider === "codex" && ["deepseek-flash", "deepseek-v4-pro"].includes(raw)) {
    const flash = raw === "deepseek-flash";
    return {
      title: flash ? "DeepSeek Flash" : "DeepSeek V4 Pro",
      tier: flash ? "极速" : "专业",
      tierTone: flash ? "fast" : "medium",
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
