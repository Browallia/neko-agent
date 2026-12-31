import type { BriefingMemoryConflict } from "./memory-conflicts";
import type { DreamStats, DreamTopicLink } from "./dream-types";

export type BriefingCardLike = {
  kind: "dreaming" | "proposal" | "skill" | "echo" | "lint" | "rhythm";
  proposal_kind?: string;
  text: string;
  skills?: BriefingCardLike[];
  day?: string;
  headline?: string;
  top_topics?: DreamTopicLink[];
  stats?: DreamStats;
  memory_conflicts?: BriefingMemoryConflict[];
};

export function isCompactBriefingCard(card: BriefingCardLike): boolean {
  return card.kind === "rhythm" || card.kind === "echo" || card.kind === "lint";
}
