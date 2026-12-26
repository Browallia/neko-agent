import { tr } from "../i18n/index.ts";
import { Archive, BookOpen, Hash, ListChecks, MessageCircle, Sparkles, X } from "lucide-react";
import { highlightParts, mentionKey, type MentionRef, type QuickItem } from "../lib/batch-a";

export const mentionLabels = { get topic() { return tr("话题"); }, get wiki() { return tr("笔记"); }, get skill() { return tr("技能"); } } as const;

export function ReferenceIcon({ kind, archived }: { kind: QuickItem["kind"]; archived?: boolean }) {
  const Icon = { topic: Hash, wiki: BookOpen, skill: Sparkles, subtask: ListChecks, message: archived ? Archive : MessageCircle }[kind];
  return <Icon aria-hidden="true" />;
}

export function Highlight({ text, ranges }: { text: string; ranges: [number, number][] }) {
  return <>{highlightParts(text, ranges).map((part, index) => part.match ? <mark key={index}>{part.text}</mark> : part.text)}</>;
}

export function MentionLabels({ items, onRemove, onOpen }: {
  items?: MentionRef[];
  onRemove?: (item: MentionRef) => void;
  onOpen?: (item: MentionRef) => void;
}) {
  if (!items?.length) return null;
  return <div className={`batch-refs ${onRemove ? "batch-draft-refs" : "batch-sent-refs"}`} role="group" aria-label={tr("引用的资料")}>
    {items.map(item => {
      const name = onRemove ? item.label : `${mentionLabels[item.kind]} · ${item.label}`;
      const label = <><ReferenceIcon kind={item.kind} /><span>{name}</span></>;
      return <div className="batch-ref" key={mentionKey(item)} data-kind={item.kind} title={onRemove ? name : undefined}>
        {onOpen ? <button type="button" className="batch-ref-link" title={name} onClick={() => onOpen(item)}>{label}</button> : label}
        {onRemove && <button type="button" className="batch-ref-remove" aria-label={tr("移除引用：{0}", item.label)} onClick={() => onRemove(item)}><X aria-hidden="true" /></button>}
      </div>;
    })}
  </div>;
}
