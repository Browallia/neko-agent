import { useRef, useState, type Dispatch, type RefObject, type SetStateAction } from "react";
import { readAgentToken, isPairedDeviceToken } from "../lib/agent-token";
import type { AppApi } from "../lib/batch-a";
import { permissionLabel, type ExecutionPermissionMode } from "../lib/execution-permissions";
import { tr } from "../i18n/index.ts";

type PermissionSettings = { execution_permission_mode?: string; intranet_access?: string };

export type ComposerPermissions = {
  mode: ExecutionPermissionMode;
  readOnly?: boolean;
  followsNetworkDefault?: boolean;
  busy?: boolean;
  save: (mode: ExecutionPermissionMode) => Promise<void>;
};

export function useComposerPermissions<T extends { settings?: PermissionSettings }>(
  api: AppApi,
  settings: PermissionSettings | undefined,
  setStats: Dispatch<SetStateAction<T | undefined>>,
  authGeneration: RefObject<number>,
  notify: (toast: { message: string }) => void,
  busy: boolean,
): ComposerPermissions | undefined {
  const pending = useRef(false);
  const [saving, setSaving] = useState(false);
  if (!settings) return;
  const mode = settings.execution_permission_mode === "full_access" ? "full_access" : "standard";
  const readOnly = isPairedDeviceToken(readAgentToken());
  return {
    mode, readOnly, followsNetworkDefault: !settings.intranet_access, busy: busy || saving,
    async save(next) {
      const generation = authGeneration.current;
      if (busy || readOnly || pending.current || next === mode) return;
      pending.current = true;
      setSaving(true);
      try {
        const response = await api("settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ execution_permission_mode: next }),
        });
        const saved: PermissionSettings = await response.json();
        if (generation !== authGeneration.current) return;
        if (saved?.execution_permission_mode !== next) throw new Error("Permission change not confirmed");
        // Merge only the acknowledged field; other settings may have updated meanwhile.
        setStats(current => generation === authGeneration.current && current?.settings
          ? { ...current, settings: { ...current.settings, execution_permission_mode: next } } : current);
        notify({ message: tr("已切换为{0}，从下一条消息和新任务起生效。", permissionLabel(next)) });
      } finally {
        pending.current = false;
        setSaving(false);
      }
    },
  };
}
