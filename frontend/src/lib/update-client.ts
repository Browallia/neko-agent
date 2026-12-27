export function buildDrift(loaded: string, observed?: string | null, info?: {
  build_drift?: boolean;
  restart_required?: boolean;
  disk_build_id?: string;
}): string {
  if (observed !== "reload" && (info?.build_drift || info?.restart_required) && loaded === info.disk_build_id) {
    return "";
  }
  return observed && observed !== loaded ? observed : "";
}

export function refreshProtected(draft: string, attachments: number, quoted: boolean, dialogOpen: boolean): boolean {
  return draft.length > 0 || attachments > 0 || quoted || dialogOpen;
}

export function requestBuildRefresh(protectedEdits: boolean, confirmDiscard: () => boolean, reload: () => void) {
  if (!protectedEdits || confirmDiscard()) reload();
}
