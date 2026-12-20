export function buildDrift(loaded: string, observed?: string | null): string {
  return observed && observed !== loaded ? observed : "";
}

export function refreshProtected(draft: string, attachments: number, quoted: boolean, dialogOpen: boolean): boolean {
  return draft.length > 0 || attachments > 0 || quoted || dialogOpen;
}

export function requestBuildRefresh(protectedEdits: boolean, confirmDiscard: () => boolean, reload: () => void) {
  if (!protectedEdits || confirmDiscard()) reload();
}
