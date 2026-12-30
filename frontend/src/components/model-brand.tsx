import type { ReactNode } from "react";
import { Feather, Wand2 } from "lucide-react";
import type { ProviderKey } from "../lib/model-meta";

// Local SVGs from @lobehub/icons-static-svg 1.107.0 (see assets/brands/LICENSE).
import antigravity from "../assets/brands/antigravity-color.svg";
import claude from "../assets/brands/claude-color.svg";
import copilot from "../assets/brands/copilot.svg";
import deepseek from "../assets/brands/deepseek-color.svg";
import gemini from "../assets/brands/gemini-color.svg";
import ollama from "../assets/brands/ollama.svg";
import openai from "../assets/brands/openai.svg";
import qwen from "../assets/brands/qwen-color.svg";

const providerLogos = new Map(Object.entries({
  agy: antigravity, gemini, qwen, openai, codex: openai, claude, anthropic: claude, copilot, deepseek, dsh: deepseek, ollama,
}));

function familyLogo(name: string) {
  if (/gemini/i.test(name)) return gemini;
  if (/claude|anthropic/i.test(name)) return claude;
  if (/deepseek/i.test(name)) return deepseek;
  if (/qwen/i.test(name)) return qwen;
  if (/gpt|openai|(?:^|[^a-z0-9])o[134](?=$|[^a-z0-9])/i.test(name)) return openai;
  if (/ollama/i.test(name)) return ollama;
  if (/^codex(?:$|[-.:_])/i.test(name)) return openai;
}

export function modelLogo(provider: ProviderKey, model?: string | null) {
  // A concrete model takes precedence over branding in its route namespace.
  const parts = (model || "").trim().split("/").reverse();
  for (const part of parts) {
    const logo = familyLogo(part);
    if (logo) return logo;
  }
  return providerLogos.get(provider.toLowerCase());
}

type BrandProps = { provider: string; model?: string | null };

export function BrandImage({ provider, model, className, fallback = null }:
  BrandProps & { className?: string; fallback?: ReactNode }) {
  const logo = modelLogo(provider, model);
  if (!logo) return fallback;
  return <img src={logo} alt="" className={className} data-provider={provider}
    data-mono-brand={logo === openai || logo === ollama || logo === copilot ? "" : undefined} />;
}

export function ModelBrand({ provider, model }: BrandProps) {
  const Icon = provider === "local" ? Feather : Wand2;
  return <span className="mp-brand" aria-hidden="true">
    <BrandImage provider={provider} model={model} fallback={<Icon />} />
  </span>;
}
