import { tr } from "../i18n/index.ts";

export type ExecutionPermissionMode = "standard" | "full_access";

export function permissionLabel(mode: ExecutionPermissionMode) {
  return mode === "full_access" ? tr("全部权限") : tr("标准权限");
}

export function permissionDescription(mode: ExecutionPermissionMode) {
  return mode === "full_access"
    ? tr("可以直接在这台电脑上运行命令，确认更少。请只在你信任的环境中使用。")
    : tr("只在允许的范围内操作，敏感操作会先问你。");
}
