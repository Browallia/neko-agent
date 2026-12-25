import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ArrowUpRight, Check, ChevronDown, Lock, Moon } from "lucide-react";
import {
  COLLAPSE_MS, RECEIPT_MS, canCollapseReceipt, isOlder, receiptText, sortInbox,
  type DecisionUpdate, type PendingItem,
} from "../lib/pending-inbox";
import { ApprovalCard } from "./approval-card";
import { DecisionCard, type DecisionReplyPayload } from "./decision-card";
import type { ApprovalDecisionScope } from "../lib/approval-types";
import type { DismissMode } from "../lib/decision-ui";
import { DialogClose, ModalDialog, SheetHandle, dismissDialog } from "./modal-dialog";
import "./pending-inbox.css";

type ApprovalPayload = { decision: ApprovalDecisionScope; reason: string };

type Props = {
  items: PendingItem[];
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

function InboxRow({ item, live, receipt, clientId, onRemove, children }: {
  item: PendingItem;
  live: boolean;
  receipt?: DecisionUpdate;
  clientId: string;
  onRemove: (uid: string) => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const height = useRef(0);
  const [held, setHeld] = useState(false);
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

  useEffect(() => {
    const remote = receipt?.client_id !== clientId;
    const hovered = Boolean(remote && ref.current?.matches(":hover") && matchMedia("(hover: hover)").matches);
    if (!live && !collapsing && canCollapseReceipt(elapsed, held, hovered)) setCollapsing(true);
  }, [live, elapsed, held, collapsing, receipt?.client_id, clientId]);

  useEffect(() => {
    if (!collapsing || live) return;
    const timer = window.setTimeout(() => onRemove(item.item_uid), COLLAPSE_MS);
    return () => window.clearTimeout(timer);
  }, [collapsing, live, item.item_uid, onRemove]);

  useEffect(() => {
    if (!held) return;
    const release = () => setHeld(false);
    window.addEventListener("pointerup", release);
    window.addEventListener("pointercancel", release);
    window.addEventListener("blur", release);
    return () => {
      window.removeEventListener("pointerup", release);
      window.removeEventListener("pointercancel", release);
      window.removeEventListener("blur", release);
    };
  }, [held]);

  const title = item.kind === "approval" ? item.approval.action_summary
    : item.decision.questions[0]?.prompt || item.decision.title;
  return (
    <div ref={ref} className={`decision-inbox-row${!live ? " settled" : ""}${collapsing && !live ? " collapsing" : ""}`}
      style={!live ? { height: collapsing ? 0 : height.current || undefined } : undefined}
      onPointerDownCapture={() => { if (!collapsing) setHeld(true); }}
      onPointerLeave={() => { if (!live && elapsed && !held) setCollapsing(true); }}>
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

function DecisionRowActions({ item, onSubmit, onDismiss }: {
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
      setError(cause instanceof Error ? cause.message : "提交失败，请重试");
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }
  return <>
    <DecisionCard key={item.state_version} inbox turnId={item.message_id}
      decision={item.decision} submitting={submitting}
      onSubmit={(text, reply) => void send(() => onSubmit(item, text, reply))}
      onDismiss={mode => void send(() => onDismiss(item, mode))} />
    {error && <p className="decision-inbox-error" role="alert">{error}</p>}
  </>;
}

export function PendingInboxDrawer(props: Props) {
  const { items, receipts, proposalCount, clientId, onClose } = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const [rows, setRows] = useState(() => sortInbox(items));
  const [olderOpen, setOlderOpen] = useState(false);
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

  function locate(item: PendingItem, task?: boolean) {
    dismissDialog(dialog.current);
    props.onLocate(item, task);
  }

  function renderRow(row: PendingItem) {
    const current = live.get(row.item_uid);
    const item = current ?? row;
    const approval = item.kind === "approval" ? item.approval : undefined;
    const card = item.kind === "decision" ? item.decision : undefined;
    const plugin = card?.attention_source;
    const label = plugin ? (props.pluginNames[plugin.plugin_id] ? `${props.pluginNames[plugin.plugin_id]} · 插件` : "插件提醒")
      : card?.preference_conflict ? "偏好冲突" : card?.circuit_break ? "继续处理前确认" : "需要你选择";
    return (
      <InboxRow key={row.item_uid} item={item} live={Boolean(current)} receipt={receipts[row.item_uid]}
        clientId={clientId} onRemove={remove}>
        <article className={`decision-inbox-card${approval ? " high-risk" : ""}`}>
          <div className="decision-inbox-meta">
            {card && <strong className={card.attention_source ? "plugin" : ""}>{label}</strong>}
            {!card?.attention_source && <span>{item.subtask_id ? `子任务 #${item.subtask_id}` : "主会话"}</span>}
            <div className="decision-inbox-links">
              {!!(item.message_id || (approval && item.subtask_id)) &&
                <button type="button" onClick={() => locate(item, !item.message_id)}>
                  定位原文 <ArrowUpRight size={13} aria-hidden="true" />
                </button>}
              {approval && item.subtask_id && !!item.message_id && <button type="button" onClick={() => locate(item, true)}>看子任务 <ArrowUpRight size={13} aria-hidden="true" /></button>}
            </div>
          </div>
          {item.kind === "approval"
            ? <ApprovalCard item={item.approval} compact inbox onResolve={(_, payload) => props.onApproval(item, payload)} />
            : <DecisionRowActions item={item} onSubmit={props.onSubmit} onDismiss={props.onDismissDecision} />}
        </article>
      </InboxRow>
    );
  }

  const older = rows.filter(row => isOlder(row) && (olderOpen || live.has(row.item_uid)));
  const recent = rows.filter(row => !isOlder(row));
  return (
    <ModalDialog ref={dialog} className="decision-inbox" data-neko-protected="approval-card"
      sheet aria-label="待我拍板" onDismiss={onClose}>
      <header className="decision-inbox-head" data-sheet-header>
        <SheetHandle />
        <div>
          <h2>待我拍板 {items.length > 0 && <span>{items.length} 项待确认</span>}</h2>
          <p>需要你决定的事，可以直接在这里处理</p>
        </div>
        <span className="decision-inbox-swipe-hint">下滑可关闭</span>
        <DialogClose />
      </header>
      <div className="decision-inbox-body" ref={scroller}>
        {recent.map(renderRow)}
        {!!older.length && <div className="decision-inbox-older">
          <button type="button" aria-expanded={olderOpen} onClick={() => setOlderOpen(open => !open)}>
            较早未处理 · {older.length} 项 <ChevronDown size={15} />
          </button>
          {olderOpen && <>
            {older.map(renderRow)}
            <button type="button" onClick={() => setOlderOpen(false)}>全部收起</button>
          </>}
        </div>}
        {!rows.length && !items.length && <p className="decision-inbox-complete" role="status">
          <Check size={17} aria-hidden="true" /> 全部拍板完成
        </p>}
      </div>
      {!!incoming.length && <button type="button" className="decision-inbox-new" onClick={() => {
        setRows(previous => previous.some(row => !live.has(row.item_uid))
          ? [...previous, ...sortInbox(incoming)] : sortInbox(items));
        scroller.current?.scrollTo({ top: 0 });
      }}>有 {incoming.length} 项新待拍板 · 查看</button>}
      {proposalCount > 0 && <button className="decision-inbox-night" type="button" onClick={() => {
        dismissDialog(dialog.current);
        props.onProposals();
      }}>
        <span><Moon size={15} aria-hidden="true" /> 另有 {proposalCount} 条夜间整理建议</span>
        <strong>去查看 <ArrowUpRight size={14} aria-hidden="true" /></strong>
      </button>}
    </ModalDialog>
  );
}
