import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type FocusEvent } from "react";
import { Lock, Shield, ShieldCheck } from "lucide-react";
import { tr } from "../i18n/index.ts";
import { permissionDescription, permissionLabel, type ExecutionPermissionMode } from "../lib/execution-permissions";
import type { ComposerPermissions } from "../hooks/use-composer-permissions";
import "./permission-quick-trigger.css";

const modes = ["standard", "full_access"] as const;

function PermissionIcon({ mode }: { mode: ExecutionPermissionMode }) {
  return <span className="composer-perm-icon" aria-hidden="true">
    {mode === "full_access" ? <Shield /> : <ShieldCheck />}
  </span>;
}

// Keep the trigger a direct toolbar child and anchor the panel to the composer.
export function usePermissionPicker(permissions: ComposerPermissions | undefined, voiceBusy: boolean,
  mentionOpen: boolean, closeMention: () => void) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const request = useRef(false);
  const [expanded, setExpanded] = useState(false);
  const [saving, setSaving] = useState(false);
  const [denied, setDenied] = useState(false);
  const [failed, setFailed] = useState(false);
  const available = !!permissions;
  const open = available && expanded && !voiceBusy && !mentionOpen;
  const readOnly = permissions?.readOnly || denied;

  const dismiss = useCallback(() => {
    if (panel.current?.contains(document.activeElement)) trigger.current?.focus({ preventScroll: true });
    setExpanded(false);
  }, []);

  function onBlur({ relatedTarget }: FocusEvent<HTMLElement>) {
    // A click that does not move focus can blur with no target. Let the click
    // or the outside pointer handler decide whether to dismiss in that case.
    if (relatedTarget && !panel.current?.contains(relatedTarget) && !trigger.current?.contains(relatedTarget)) {
      setExpanded(false);
    }
  }

  useLayoutEffect(() => {
    if (voiceBusy || mentionOpen || !available) setExpanded(false);
  }, [voiceBusy, mentionOpen, available]);
  useLayoutEffect(() => {
    if (open) panel.current?.focus({ preventScroll: true });
  }, [open]);
  useEffect(() => {
    if (!open) return;
    function onOutside(event: PointerEvent) {
      const target = event.target as Node;
      if (!trigger.current?.contains(target) && !panel.current?.contains(target)) setExpanded(false);
    }
    function onEscape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopPropagation();
      dismiss();
    }
    document.addEventListener("pointerdown", onOutside, true);
    document.addEventListener("keydown", onEscape, true);
    return () => {
      document.removeEventListener("pointerdown", onOutside, true);
      document.removeEventListener("keydown", onEscape, true);
    };
  }, [open, dismiss]);

  if (!permissions) return {};
  const { mode, busy, followsNetworkDefault, save } = permissions;
  const title = tr("主会话与子任务权限");
  const label = tr("执行权限：{0}", permissionLabel(mode));

  async function choose(next: ExecutionPermissionMode) {
    if (readOnly || request.current || busy) return;
    if (next === mode) { dismiss(); return; }
    request.current = true;
    setSaving(true);
    setFailed(false);
    // Keep focus in the panel as its options become disabled during the save.
    panel.current?.focus({ preventScroll: true });
    try {
      await save(next);
      dismiss();
    } catch (error) {
      if ((error as { status?: number } | null)?.status === 403) setDenied(true);
      else setFailed(true);
    } finally {
      request.current = false;
      setSaving(false);
    }
  }

  return {
    trigger: <button type="button" ref={trigger} className="composer-perm-trigger" data-mode={mode}
      aria-label={label} title={label} aria-haspopup="dialog" aria-expanded={open} aria-controls={open ? id : undefined}
      disabled={voiceBusy} onBlur={open ? onBlur : undefined} onClick={() => {
        if (open) { dismiss(); return; }
        closeMention();
        setFailed(false);
        setExpanded(true);
      }}><PermissionIcon mode={mode} /></button>,
    popover: open && <div className="composer-perm-popover" ref={panel} id={id} role="dialog" tabIndex={-1}
      aria-labelledby={`${id}-title`} aria-describedby={`${id}-note`}
      onBlur={onBlur}>
      <h2 id={`${id}-title`}>{title}</h2>
      <div className="composer-perm-options">
        {modes.map(option => <button type="button" key={option} className="composer-perm-option"
          data-mode={option} aria-pressed={option === mode} disabled={readOnly || busy || saving}
          onClick={() => void choose(option)}>
          <PermissionIcon mode={option} />
          <span className="composer-perm-copy">
            <strong>{permissionLabel(option)}</strong>
            <span>{permissionDescription(option)}</span>
          </span>
          {option === mode && <span className="composer-perm-current">{tr("当前")}</span>}
        </button>)}
      </div>
      <p id={`${id}-note`}>{tr("仅对主会话的下一条消息和新子任务生效。联网选项可在设置中调整。")}</p>
      {followsNetworkDefault && <p>{tr("未单独设置内网访问时，全部权限也会允许访问内网。")}</p>}
      {readOnly && <p className="composer-perm-lock" role="status"><Lock aria-hidden="true" />
        {tr("这台设备只能查看权限。要切换，请到运行 Neko 的电脑上操作。")}</p>}
      {!readOnly && saving && <p role="status">{tr("正在保存权限…")}</p>}
      {!readOnly && failed && <p className="composer-perm-error" role="alert">{tr("没能保存权限，请稍后再试。")}</p>}
    </div>,
  };
}
