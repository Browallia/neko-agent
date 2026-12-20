import type { DreamStats, DreamTopicLink } from "./dream-types";

export type BriefingCardLike = {
  kind: "dreaming" | "proposal" | "skill" | "echo" | "lint" | "rhythm";
  proposal_kind?: "skill" | "space";
  text: string;
  skills?: BriefingCardLike[];
  day?: string;
  headline?: string;
  top_topics?: DreamTopicLink[];
  stats?: DreamStats;
  conflicts_text?: string;
};

export function isCompactBriefingCard(card: BriefingCardLike): boolean {
  return card.kind === "rhythm" || card.kind === "echo" || card.kind === "lint";
}
