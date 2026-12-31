export type ConflictScope = "behavior" | "profile";
export type OpenMemoryConflicts = (day: string) => void;
export type BriefingMemoryConflict = {
  kind: ConflictScope;
  day: string;
  count: number;
  summary: string;
};
export type DreamConflictPair = {
  kind: ConflictScope;
  pair_hash: [string, string];
  a_text: string;
  b_text: string;
};
