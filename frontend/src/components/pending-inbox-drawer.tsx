import { tr } from "../i18n/index.ts";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ArrowUpRight, Check, ChevronDown, Lock, Moon } from "lucide-react";
import {
  COLLAPSE_MS, RECEIPT_MS, canCollapseReceipt, highRiskApproval, isOlder, receiptText, sortInbox,
  type DecisionUpdate, type PendingItem,
} from "../lib/pending-inbox";
import { ApprovalCard } from "./approval-card";
import { DecisionCard, type DecisionReplyPayload } from "./decision-card";
import { approvalSource, type ApprovalDecisionScope } from "../lib/approval-types";
import type { DismissMode } from "../lib/decision-ui";
import { DialogClose, ModalDialog, SheetHandle, dismissDialog } from "./modal-dialog";
import "./pending-inbox.css";

type ApprovalPayload = { decision: ApprovalDecisionScope; reason: string };

type Props = {
  submitting?: Record<number, { phase: string }>;
  items: PendingItem[];
  focusApprovalId?: string;
  receipts: Record<string, DecisionUpdate>;
  proposalCount: number;
  clientId: string;
  pluginNames: Record<string, string>;
  onClose: () => void;
  onLocate: (item: PendingItem, task?: boolean) => void;
  onProposals: () => void;
  onSubmit: (item: PendingItem, text: string, reply: DecisionReplyPayload) => Promise<void>;
  onDismissDecision: (item: PendingItem, mode: DismissMode) => Promise<void>;
  onApproval: (item: PendingItem, payload: ApprovalPayload) => Promise<void>;
};

function InboxRow({ item, live, receipt, clientId, held, hoverBlocked, onCollapse, onRemove, children }: {
  item: PendingItem;
  live: boolean;
  receipt?: DecisionUpdate;
  clientId: string;
  held: boolean;
  hoverBlocked: boolean;
  onCollapse: (uid: string, active: boolean) => void;
  onRemove: (uid: string) => void;
  children: ReactNode;
}) {
  const content = useRef<HTMLDivElement>(null);
  const height = useRef(0);
  const [elapsed, setElapsed] = useState(false);
  const [collapsing, setCollapsing] = useState(false);

  useLayoutEffect(() => {
    if (!live || !content.current) return;
    const el = content.current;
    const measure = () => { height.current = el.getBoundingClientRect().height; };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [live]);

  useEffect(() => {
    if (live) {
      setElapsed(false);
      setCollapsing(false);
      return;
    }
    const timer = window.setTimeout(() => setElapsed(true), RECEIPT_MS);
    return () => window.clearTimeout(timer);
  }, [live]);

  useLayoutEffect(() => {
    if (!live && !collapsing && canCollapseReceipt(elapsed, held, hoverBlocked)) setCollapsing(true);
  }, [live, elapsed, held, hoverBlocked, collapsing]);

  useLayoutEffect(() => {
    if (!collapsing || live) return;
    onCollapse(item.item_uid, true);
    const timer = window.setTimeout(() => onRemove(item.item_uid), COLLAPSE_MS);
    return () => {
      window.clearTimeout(timer);
      onCollapse(item.item_uid, false);
    };
  }, [collapsing, live, item.item_uid, onCollapse, onRemove]);

  const title = item.kind === "approval" ? item.approval.action_summary
    : item.decision.questions[0]?.prompt || item.decision.title;
  return (
    <div data-inbox-row={item.item_uid} className={`decision-inbox-row${!live ? " settled" : ""}${collapsing && !live ? " collapsing" : ""}`}
      style={!live ? { height: collapsing ? 0 : height.current || undefined } : undefined}>
      <div ref={content} className="decision-inbox-row-content" inert={!live}>
        {children}
      </div>
      {!live && <div className="decision-inbox-receipt" role="status">
        <strong className="decision-inbox-receipt-title">{title}</strong>
        <span><Lock size={14} aria-hidden="true" /> {receiptText(receipt, clientId)}
          {receipt?.resolution_summary && <> · {receipt.resolution_summary}</>}
        </span>
      </div>}
    </div>
  );
}

function DecisionRowActions({ item, onSubmit, onDismiss, busy }: {
  busy?: boolean;
  item: Extract<PendingItem, { kind: "decision" }>;
  onSubmit: Props["onSubmit"];
  onDismiss: Props["onDismissDecision"];
}) {
  const inFlight = useRef(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  async function send(action: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setSubmitting(true);
    setError("");
    try {
      await action();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : tr("提交失败，请重试"));
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }
  return <>
    <DecisionCard key={item.state_version} inbox turnId={item.message_id}
      decision={item.decision} submitting={submitting || busy}
      onSubmit={(text, reply) => void send(() => onSubmit(item, text, reply))}
      onDismiss={mode => void send(() => onDismiss(item, mode))} />
    {error && <p className="decision-inbox-error" role="alert">{error}</p>}
  </>;
}

export function PendingInboxDrawer(props: Props) {
  const { items, receipts, proposalCount, clientId, onClose, focusApprovalId } = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const [rows, setRows] = useState(() => sortInbox(items));
  const [olderOpen, setOlderOpen] = useState(Boolean(focusApprovalId));
  const [hoveredUid, setHoveredUid] = useState<string>();
  const [held, setHeld] = useState(false);
  const pressedPointers = useRef(new Set<number>());
  const [collapsingRows, setCollapsingRows] = useState(() => new Set<string>());
  const trackCollapse = useRef((uid: string, active: boolean) => setCollapsingRows(previous => {
    const next = new Set(previous);
    if (active) next.add(uid);
    else next.delete(uid);
    return next;
  })).current;
  const live = new Map(items.map(item => [item.item_uid, item]));
  const known = new Set(rows.map(row => row.item_uid));
  const incoming = items.filter(item => !known.has(item.item_uid));
  const remove = useRef((uid: string) => setRows(previous => previous.filter(row => row.item_uid !== uid))).current;

  useLayoutEffect(() => {
    // Retain presentation order for visible rows, including rows with a receipt.
    setRows(previous => previous.map(row => items.find(item => item.item_uid === row.item_uid) ?? row)
      .filter(row => items.some(item => item.item_uid === row.item_uid) || olderOpen || !isOlder(row)));
  }, [items, olderOpen]);

  useEffect(() => {
    if (rows.length || items.length) return;
    const timer = window.setTimeout(() => dismissDialog(dialog.current, true), 700);
    return () => window.clearTimeout(timer);
  }, [rows.length, items.length]);

  useEffect(() => {
    const pointers = pressedPointers.current;
    function release(event: PointerEvent) {
      if (pointers.delete(event.pointerId) && !pointers.size) setHeld(false);
    }
    function clearInteraction() {
      pointers.clear();
      setHeld(false);
      setHoveredUid(undefined);
    }
    window.addEventListener("pointerup", release, true);
    window.addEventListener("pointercancel", release, true);
    window.addEventListener("blur", clearInteraction);
    return () => {
      window.removeEventListener("pointerup", release, true);
      window.removeEventListener("pointercancel", release, true);
      window.removeEventListener("blur", clearInteraction);
    };
  }, []);

  const focusedUid = items.find(item => item.kind === "approval" && item.approval.id === focusApprovalId)?.item_uid;
  useEffect(() => {
    if (!focusedUid) return;
    const frame = requestAnimationFrame(() => {
      const row = Array.from(scroller.current?.querySelectorAll<HTMLElement>("[data-inbox-row]") ?? [])
        .find(element => element.dataset.inboxRow === focusedUid);
      const card = row?.querySelector<HTMLElement>(".decision-inbox-card");
      card?.focus({ preventScroll: true });
      card?.scrollIntoView({ block: "nearest" });
    });
    return () => cancelAnimationFrame(frame);
  }, [focusedUid]);

  const older = rows.filter(row => isOlder(row) && (olderOpen || live.has(row.item_uid)));
  const recent = rows.filter(row => !isOlder(row));
  const visibleRows = olderOpen ? [...recent, ...older] : recent;
  const hoveredIndex = visibleRows.findIndex(row => row.item_uid === hoveredUid && live.has(row.item_uid));

  function locate(item: PendingItem, task?: boolean) {
    dismissDialog(dialog.current);
    props.onLocate(item, task);
  }

  function renderRow(row: PendingItem, index: number) {
    const current = live.get(row.item_uid);
    const receipt = receipts[row.item_uid];
    const hoverBlocked = hoveredIndex > index ||
      (hoveredUid === row.item_uid && receipt?.client_id !== clientId);
    const item = current ?? row;
    const approval = item.kind === "approval" ? item.approval : undefined;
    const card = item.kind === "decision" ? item.decision : undefined;
    const plugin = card?.attention_source;
    const label = plugin ? (props.pluginNames[plugin.plugin_id] ? tr("{0} · 插件", props.pluginNames[plugin.plugin_id]) : tr("插件提醒"))
      : card?.preference_confirm ? tr("确认写入长期偏好")
      : card?.preference_conflict ? tr("偏好冲突") : card?.circuit_break ? tr("继续处理前确认") : tr("需要你选择");
    return (
      <InboxRow key={row.item_uid} item={item} live={Boolean(current)} receipt={receipt}
        clientId={clientId} held={held} hoverBlocked={hoverBlocked} onCollapse={trackCollapse} onRemove={remove}>
        <article tabIndex={item.item_uid === focusedUid ? -1 : undefined}
          className={`decision-inbox-card${highRiskApproval(item) ? " high-risk" : ""}`}>
          <div className="decision-inbox-meta">
            {card && <strong className={card.attention_source ? "plugin" : ""}>{label}</strong>}
            {!card?.attention_source && <span>{approval ? approvalSource(approval)
              : item.subtask_id ? tr("子任务 #{0}", item.subtask_id) : tr("主会话")}</span>}
            <div className="decision-inbox-links">
              {!!(item.message_id || (approval && item.subtask_id)) &&
                <button type="button" onClick={() => locate(item, !item.message_id)}>
                  {tr("定位原文")} <ArrowUpRight size={13} aria-hidden="true" />
                </button>}
              {approval && item.subtask_id && !!item.message_id && <button type="button" onClick={() => locate(item, true)}>{tr("看子任务")} <ArrowUpRight size={13} aria-hidden="true" /></button>}
            </div>
          </div>
          {item.kind === "approval"
            ? <ApprovalCard item={item.approval} compact inbox onResolve={(_, payload) => props.onApproval(item, payload)} />
            : <DecisionRowActions busy={props.submitting?.[item.message_id]?.phase === "accepting"} item={item} onSubmit={props.onSubmit} onDismiss={props.onDismissDecision} />}
        </article>
      </InboxRow>
    );
  }

  return (
    <ModalDialog ref={dialog} className="decision-inbox" data-neko-protected="approval-card"
      sheet aria-label={tr("待我拍板")} onDismiss={onClose}>
      <header className="decision-inbox-head" data-sheet-header>
        <SheetHandle />
        <div>
          <h2>{tr("待我拍板")} {items.length > 0 && <span>{items.length} {tr("项待确认")}</span>}</h2>
          <p>{tr("需要你决定的事，可以直接在这里处理")}</p>
        </div>
        <span className="decision-inbox-swipe-hint">{tr("下滑可关闭")}</span>
        <DialogClose />
      </header>
      <div className="decision-inbox-body" ref={scroller} inert={collapsingRows.size > 0}
        onPointerDownCapture={event => {
          pressedPointers.current.add(event.pointerId);
          setHeld(true);
        }}
        onPointerOver={event => {
          if (event.pointerType !== "mouse" && event.pointerType !== "pen") return;
          setHoveredUid((event.target as Element).closest<HTMLElement>("[data-inbox-row]")?.dataset.inboxRow);
        }}
        onPointerLeave={() => setHoveredUid(undefined)}>
        {recent.map(renderRow)}
        {!!older.length && <div className="decision-inbox-older">
          <button type="button" aria-expanded={olderOpen} onClick={() => setOlderOpen(open => !open)}>
            {tr("较早未处理 · {0} 项", older.length)} <ChevronDown size={15} />
          </button>
          {olderOpen && <>
            {older.map((row, index) => renderRow(row, recent.length + index))}
            <button type="button" onClick={() => setOlderOpen(false)}>{tr("全部收起")}</button>
          </>}
        </div>}
        {!rows.length && !items.length && <p className="decision-inbox-complete" role="status">
          <Check size={17} aria-hidden="true" /> {tr("全部拍板完成")}
        </p>}
      </div>
      {!!incoming.length && <button type="button" className="decision-inbox-new" onClick={() => {
        setRows(previous => previous.some(row => !live.has(row.item_uid))
          ? [...previous, ...sortInbox(incoming)] : sortInbox(items));
        scroller.current?.scrollTo({ top: 0 });
      }}>{tr("有")} {incoming.length} {tr("项新待拍板 · 查看")}</button>}
      {proposalCount > 0 && <button className="decision-inbox-night" type="button" onClick={() => {
        dismissDialog(dialog.current);
        props.onProposals();
      }}>
        <span><Moon size={15} aria-hidden="true" /> {tr("另有")} {proposalCount} {tr("条夜间整理建议")}</span>
        <strong>{tr("去查看")} <ArrowUpRight size={14} aria-hidden="true" /></strong>
      </button>}
    </ModalDialog>
  );
}
