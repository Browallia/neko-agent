import { tr } from "../i18n/index.ts";
import { useId, useState } from "react";
import { Check, CheckCircle2, ChevronDown, MessageSquareText, PenLine } from "lucide-react";
import type { DecisionAnswer, DecisionQuestion } from "./decision-card";

export type ChecklistDraft = { ids: string[]; note: string };

export function checklistAnswer(q: DecisionQuestion, draft: ChecklistDraft): DecisionAnswer {
  const option_ids = q.options.filter(option => draft.ids.includes(option.id)).map(option => option.id);
  const custom_text = draft.note.trim();
  const mode = option_ids.length === 0 && custom_text ? "custom" : "option";
  return {
    question_id: q.id,
    mode,
    option_id: null,
    option_ids,
    label: mode === "custom" ? tr("已补充说明") : tr("已选 {0} 项", option_ids.length),
    custom_text,
  };
}

export function checklistReplyText(questions: DecisionQuestion[], answers: DecisionAnswer[]): string {
  function render(labelLimit?: number) {
    const lines = answers.map((answer, index) => {
      const q = questions[index];
      const labels = answer.option_ids?.map(id => q.options.find(option => option.id === id)!.label);
      const shown = labels?.slice(0, labelLimit ?? labels.length);
      let text = answer.label;
      if (shown?.length) text += tr("：") + shown.join(tr("、"));
      if (labels && shown && labels.length > shown.length) text += tr("等 {0} 项", labels.length);
      if (answer.custom_text) {
        text = labels?.length ? text + tr("\n补充说明：") + answer.custom_text : answer.custom_text;
      }
      return questions.length > 1 ? "- " + q.prompt + tr("：") + text : text;
    });
    return (questions.length > 1 ? tr("确认以下选择：\n") : "") + lines.join("\n");
  }

  const limit = 1400;
  const fullText = render();
  if (Array.from(fullText).length <= limit) return fullText;
  const shorter = Array.from(render(3));
  return shorter.length <= limit ? shorter.join("") : shorter.slice(0, limit - 1).join("") + "…";
}

export function DecisionChecklist({ question, draft, setDraft, locked, allowNote }: {
  question: DecisionQuestion;
  draft: ChecklistDraft;
  setDraft: (draft: ChecklistDraft) => void;
  locked: boolean;
  allowNote: boolean;
}) {
  const prefix = useId();
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [foldedGroups, setFoldedGroups] = useState<Set<string>>(() => new Set());
  const [showAll, setShowAll] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const { options } = question;
  const limit = question.max_select ?? options.length;
  const count = draft.ids.length;
  const recommended = options.filter(option => option.recommended);
  const grouped = options.some(option => option.group);
  const groups = new Map<string, typeof options>();
  for (const option of options) {
    const name = option.group || "";
    const existing = groups.get(name);
    if (existing) existing.push(option);
    else groups.set(name, [option]);
  }
  const setIds = (ids: string[]) => setDraft({ ...draft, ids });

  return <div className="dc-checklist" role="group" aria-label={question.prompt}>
    <div className="dc-check-tools">
      {recommended.length > 0 && <button type="button" disabled={locked || recommended.length > limit}
        className="dc-action-btn" onClick={() => setIds(recommended.map(option => option.id))}>{tr("只选推荐")}</button>}
      <button type="button" disabled={locked || options.length > limit}
        className="dc-action-btn" onClick={() => setIds(options.map(option => option.id))}>{tr("全选")}</button>
      <button type="button" disabled={locked || count === 0}
        className="dc-action-btn" onClick={() => setIds([])}>{tr("清空")}</button>
    </div>
    {Array.from(groups).map(([name, items], index) => {
      const groupId = prefix + "-group-" + index;
      const folded = foldedGroups.has(name);
      const limited = !grouped && items.length > 8 && !showAll;
      return <div key={name} className={grouped ? "dc-check-group" : undefined}>
        {grouped && <button type="button" className="dc-check-group-toggle" aria-expanded={!folded}
          aria-controls={groupId} onClick={() => setFoldedGroups(previous => {
            const next = new Set(previous);
            if (next.has(name)) next.delete(name);
            else next.add(name);
            return next;
          })}>
          {name || tr("其他选项")}
          <span className="dc-check-count">{items.filter(option => draft.ids.includes(option.id)).length}/{items.length}</span>
          <ChevronDown aria-hidden="true" />
        </button>}
        <div className="dc-check-items" id={groupId} hidden={folded}>
          {(limited ? items.slice(0, 6) : items).map(option => {
            const selected = draft.ids.includes(option.id);
            const detail = option.description || option.detail_meta;
            const inline = (option.detail_display ?? question.detail_display) === "inline";
            const open = expanded[option.id] === true;
            const detailId = prefix + "-detail-" + option.id;
            return <div className={"dc-check-item" + (selected ? " chosen" : "")} key={option.id}>
              <div className="dc-check-main">
                <button type="button" role="checkbox" aria-checked={selected} className="dc-check-select"
                  disabled={locked || (!selected && count >= limit)}
                  onClick={() => setIds(selected ? draft.ids.filter(id => id !== option.id) : [...draft.ids, option.id])}>
                  <span className="dc-checkbox" aria-hidden="true">{selected && <Check />}</span>
                  <span className="dc-check-label">{option.label}</span>
                  {option.recommended && <span className="dc-rec-badge">{tr("推荐")}</span>}
                </button>
                {detail && !inline && <button type="button" className="dc-check-detail-toggle"
                  aria-label={(open ? tr("收起详情：") : tr("展开详情：")) + option.label}
                  aria-expanded={open} aria-controls={detailId}
                  onClick={() => setExpanded(previous => ({ ...previous, [option.id]: !open }))}>
                  <span>{open ? tr("收起") : tr("详情")}</span><ChevronDown aria-hidden="true" />
                </button>}
              </div>
              {detail && <div id={detailId} className="dc-check-detail" hidden={!inline && !open}>
                {option.description && <div>{option.description}</div>}
                {option.detail_meta && <div className="dc-check-meta">{option.detail_meta}</div>}
              </div>}
            </div>;
          })}
        </div>
        {!grouped && items.length > 8 && <button type="button" className="dc-action-btn"
          aria-expanded={showAll} aria-controls={groupId} onClick={() => setShowAll(value => !value)}>
          {showAll ? tr("收起其余选项") : tr("展开其余 {0} 项", items.length - 6)}
        </button>}
      </div>;
    })}
    {allowNote && <div className="dc-check-remark">
      <button type="button" className="dc-action-btn" disabled={locked} aria-expanded={noteOpen}
        aria-controls={noteOpen ? prefix + "-note" : undefined} onClick={() => setNoteOpen(value => !value)}>
        <PenLine aria-hidden="true" />{noteOpen ? tr("收起补充说明") : draft.note.trim() ? tr("查看补充说明") : tr("添加补充说明")}
      </button>
      {noteOpen && <div className="dc-custom-box compact">
        <textarea id={prefix + "-note"} aria-label={tr("补充说明")} placeholder={tr("还有什么想补充？")}
          rows={2} maxLength={1200} disabled={locked} value={draft.note}
          onChange={event => setDraft({ ...draft, note: event.target.value })} />
      </div>}
    </div>}
  </div>;
}

export function ChecklistReceipt({ question, answer }: { question: DecisionQuestion; answer?: DecisionAnswer }) {
  if (answer?.mode === "delegate") return null;
  const selected = question.options.filter(option => answer?.option_ids?.includes(option.id));
  const remaining = question.options.length - selected.length;
  return <>
    {selected.length > 0 && <ul className="dc-check-receipt-list">
      {selected.map(option => <li key={option.id}>
        <CheckCircle2 aria-hidden="true" /><span>{option.label}</span>
        {option.recommended && <span className="dc-rec-badge">{tr("推荐")}</span>}
      </li>)}
    </ul>}
    {answer?.custom_text && <div className="dc-resolved-note">
      <MessageSquareText aria-hidden="true" /><span><b>{tr("补充说明：")}</b>{answer.custom_text}</span>
    </div>}
    {remaining > 0 && <div className="dc-check-remaining">{tr("其余")} {remaining} {tr("项未选择")}</div>}
  </>;
}
