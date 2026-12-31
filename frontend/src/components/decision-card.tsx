import { tr } from "../i18n/index.ts";
import { useEffect, useRef, useState } from "react";
import {
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ListChecks,
  Loader2,
  MessageSquareText,
  PenLine,
  Send,
  Sparkles,
  X,
} from "lucide-react";
import {
  attentionLink,
  CIRCUIT_BREAK_TAKEOVER_LABEL,
  CONTINUATION_TAKEOVER_LABEL,
  decisionDismissMode,
  type DismissMode,
} from "../lib/decision-ui";
import type { BlockerKind } from "../lib/chat-types";
import type { DecisionGuard } from "../lib/pending-inbox";
import { ChecklistReceipt, DecisionChecklist, checklistAnswer, checklistReplyText, type ChecklistDraft } from "./decision-checklist";

export type DecisionOption = {
  action_id?: string;
  id: string;
  label: string;
  description?: string;
  recommended?: boolean;
  action?: DismissMode;
  default_selected?: boolean;
  group?: string;
  detail_display?: "collapsed" | "inline";
  detail_meta?: string;
};

export type DecisionQuestion = {
  id: string;
  prompt: string;
  options: DecisionOption[];
  selection_mode?: "single" | "multiple";
  min_select?: number;
  max_select?: number | null;
  submit_label?: string;
  detail_display?: "collapsed" | "inline";
};

export type DecisionAnswer = {
  question_id: string;
  mode: "option" | "custom" | "delegate";
  option_id?: string | null;
  option_ids?: string[];
  label: string;
  custom_text?: string;
};

export type DecisionResolution = {
  mode: "option" | "custom" | "delegate" | DismissMode;
  answers: (DecisionAnswer & { labels?: string[] })[];
  summary?: string;
  resolved_at?: string;
  reply_message_id?: number | null;
};

export type DecisionData = {
  proposal_id?: string;
  plan_id?: string | number;
  resource_key?: string;
  base_ref?: string;
  supersedes?: string;
  idempotency_key?: string;
  intent?: string;
  budget_pause?: { revision: number };
  attention_source?: { plugin_id: string; deep_link?: string };
  version?: number;
  card_id?: string;
  state_version?: number;
  preference_conflict?: string;
  preference_confirm?: boolean;
  preference_write?: { tool: string; action: string; content: string; replacement?: string };
  title: string;
  allow_custom?: boolean;
  allow_delegate?: boolean;
  delegate_label?: string;
  status: "pending" | "resolved" | "superseded";
  questions: DecisionQuestion[];
  resolution?: DecisionResolution | null;
  circuit_break?: {
    plan_id: number;
    root_message_id: number;
    blocker_kind: BlockerKind | null;
    streak: number;
  };
};

export type DecisionReplyPayload<Id extends number | string = number> = Partial<DecisionGuard> & {
  message_id: Id;
  revision?: number;
  mode: "option" | "custom" | "delegate";
  answers: DecisionAnswer[];
};

const PENDING_FENCE_RE = /```(?:decision|options)\b[\s\S]*$/i;

export function cleanStreamingDecisionText(text: string): {
  display: string;
  hasPendingBlock: boolean;
} {
  if (!text || !text.includes("```")) {
    return { display: text, hasPendingBlock: false };
  }
  const match = PENDING_FENCE_RE.exec(text);
  if (!match) {
    return { display: text, hasPendingBlock: false };
  }
  return {
    display: text.slice(0, match.index).trimEnd(),
    hasPendingBlock: true,
  };
}

type DraftAnswer =
  | { mode: "option"; option_id: string; label: string }
  | { mode: "custom"; custom_text: string }
  | { mode: "close"; option_id: string };


export function DecisionCard<Id extends number | string>({
  turnId,
  decision,
  disabled = false,
  submitting = false,
  readOnly = false,
  inbox = false,
  onSubmit,
  onDismiss,
}: {
  turnId: Id;
  decision: DecisionData;
  disabled?: boolean;
  submitting?: boolean;
  readOnly?: boolean;
  inbox?: boolean;
  onSubmit?: (text: string, reply: DecisionReplyPayload<Id>) => void;
  onDismiss?: (mode: DismissMode) => void;
}) {
  const link = attentionLink(decision.attention_source?.deep_link);
  const questions = decision.questions || [];
  const isMulti = questions.length > 1;
  const hasChecklist = questions.some(q => q.selection_mode === "multiple");
  const resolutionMode = decision.resolution?.mode;
  const closed = decision.status === "superseded" || (decision.status === "resolved" && (resolutionMode === "dismiss" || resolutionMode === "cancel"));
  const resolved = decision.status === "resolved" && !closed;
  const summary = decision.resolution?.summary;
  const closedLabel = decision.status === "superseded" ? tr("已被新的选择取代") : summary === CONTINUATION_TAKEOVER_LABEL || summary === CIRCUIT_BREAK_TAKEOVER_LABEL
    ? tr(summary)
    : resolutionMode === "cancel" ? tr("已取消确认") : tr("已关闭确认");
  const canInteract = !readOnly && !closed;
  const locked = resolved || disabled || submitting || !canInteract || !onSubmit;
  const dismissLocked = resolved || disabled || submitting || !canInteract || (!closed && !onDismiss);
  const allowCustom = decision.allow_custom !== false;
  const allowDelegate = decision.allow_delegate !== false;
  const delegateLabel = !decision.delegate_label || decision.delegate_label === "交给助手自主决策"
    ? tr("交给助手自主决策") : decision.delegate_label;

  // Selecting a row only edits the local draft. Closing is never an answer.
  const [drafts, setDrafts] = useState<Record<string, DraftAnswer>>({});
  const [customOpen, setCustomOpen] = useState<Record<string, boolean>>({});
  const [closedExpanded, setClosedExpanded] = useState(false);
  const [resolvedExpanded, setResolvedExpanded] = useState(false);
  const singleCustomRef = useRef<HTMLTextAreaElement>(null);

  const [checklistDrafts, setChecklistDrafts] = useState<Record<string, ChecklistDraft>>(() =>
    Object.fromEntries(questions.filter(q => q.selection_mode === "multiple").map(q => [
      q.id,
      { ids: q.options.filter(option => option.default_selected).map(option => option.id), note: "" },
    ])),
  );
  const checklistDraft = (id: string) => checklistDrafts[id] ?? { ids: [], note: "" };

  const singleQ = questions[0];
  const directPreferenceChoice = decision.preference_confirm === true && !isMulti && !hasChecklist;
  const singleCustomVisible = !isMulti && !hasChecklist && singleQ && Boolean(customOpen[singleQ.id]);

  useEffect(() => {
    if (singleCustomVisible && (!closed || closedExpanded)) {
      requestAnimationFrame(() => singleCustomRef.current?.focus());
    }
  }, [singleCustomVisible, closed, closedExpanded]);

  if (!questions.length) return null;

  if (closed && !closedExpanded) {
    return (
      <div className="dc-closed" id={readOnly ? undefined : `decision-${turnId}`}>
        <X aria-hidden="true" />
        <span>{closedLabel}</span>
        <button type="button" className="dc-action-btn" aria-expanded={false}
          onClick={() => setClosedExpanded(true)}>
          {tr("展开查看")}
          <ChevronDown aria-hidden="true" />
        </button>
      </div>
    );
  }

  function dismiss(mode: DismissMode) {
    if (dismissLocked) return;
    setDrafts(prev => Object.fromEntries(Object.entries(prev).filter(([, draft]) =>
      draft.mode !== "close" && (isMulti || draft.mode !== "option"),
    )));
    if (closed) {
      setClosedExpanded(false);
    } else {
      onDismiss?.(mode);
    }
  }

  const resolvedMap = new Map<string, DecisionAnswer>();
  for (const ans of decision.resolution?.answers || []) {
    resolvedMap.set(ans.question_id, ans);
  }

  const answeredCount = isMulti || hasChecklist ? questions.filter((q) => {
    if (q.selection_mode === "multiple") {
      const count = checklistDraft(q.id).ids.length;
      return count >= (q.min_select ?? 1) && count <= (q.max_select ?? q.options.length);
    }
    const d = drafts[q.id];
    if (!d) return false;
    return d.mode === "option" ? Boolean(d.option_id) : d.mode === "custom" && Boolean(d.custom_text.trim());
  }).length : 0;
  const allAnswered = answeredCount === questions.length;

  function optionLabel(opt: DecisionOption) {
    if (directPreferenceChoice) {
      if (opt.id === "remember") return tr("确认写入（推荐）");
      if (opt.id === "once") return tr("仅本次生效");
      if (opt.id === "keep") return tr("暂不写入");
    }
    return opt.label;
  }

  function submitSingleOption(q: DecisionQuestion, opt: DecisionOption) {
    if (locked || !onSubmit) return;
    setCustomOpen({});
    const payload: DecisionReplyPayload<Id> = {
      message_id: turnId,
      ...(decision.budget_pause ? { revision: decision.budget_pause.revision } : {}),
      mode: "option",
      answers: [
        {
          question_id: q.id,
          mode: "option",
          option_id: opt.id,
          label: opt.label,
          custom_text: "",
        },
      ],
    };
    onSubmit(tr("选择：{0}", optionLabel(opt)), payload);
  }

  function submitSingleCustom(q: DecisionQuestion) {
    if (locked || !onSubmit) return;
    const d = drafts[q.id];
    const customText = d?.mode === "custom" ? d.custom_text.trim() : "";
    if (!customText) return;
    const payload: DecisionReplyPayload<Id> = {
      message_id: turnId,
      mode: "custom",
      answers: [
        {
          question_id: q.id,
          mode: "custom",
          option_id: null,
          label: tr("自定义回复"),
          custom_text: customText,
        },
      ],
    };
    onSubmit(customText, payload);
  }

  function submitDelegate() {
    if (locked || !onSubmit || !allowDelegate) return;
    const payload: DecisionReplyPayload<Id> = {
      message_id: turnId,
      mode: "delegate",
      answers: questions.map((q) => ({
        question_id: q.id,
        mode: "delegate",
        option_id: null,
        label: delegateLabel,
        custom_text: "",
      })),
    };
    onSubmit(tr("交给助手自主决策，请按你的最佳判断直接处理并继续。"), payload);
  }

  function submitMulti() {
    if (locked || !onSubmit || !allAnswered) return;
    const answers: DecisionAnswer[] = [];
    const lines: string[] = [];
    let allCustom = true;

    for (const q of questions) {
      if (q.selection_mode === "multiple") {
        const answer = checklistAnswer(q, checklistDraft(q.id));
        answers.push(answer);
        allCustom &&= answer.mode === "custom";
        continue;
      }
      const d = drafts[q.id];
      if (!d || d.mode === "close") return;
      if (d.mode === "option") {
        allCustom = false;
        answers.push({
          question_id: q.id,
          mode: "option",
          option_id: d.option_id,
          label: d.label,
          custom_text: "",
        });
        lines.push(`- ${q.prompt}${tr("：")}${d.label}`);
      } else {
        const text = d.custom_text.trim();
        if (!text) return;
        answers.push({
          question_id: q.id,
          mode: "custom",
          option_id: null,
          label: tr("自定义回复"),
          custom_text: text,
        });
        lines.push(`- ${q.prompt}${tr("：")}${text}`);
      }
    }

    const payload: DecisionReplyPayload<Id> = {
      message_id: turnId,
      mode: allCustom ? "custom" : "option",
      answers,
    };
    const text = hasChecklist ? checklistReplyText(questions, answers) : tr("确认以下选择：\n{0}", lines.join("\n"));
    onSubmit(text, payload);
  }

  function selectOption(q: DecisionQuestion, opt: DecisionOption, dismissMode?: DismissMode) {
    if (dismissMode ? dismissLocked : locked) return;
    if (directPreferenceChoice && !dismissMode) {
      submitSingleOption(q, opt);
      return;
    }
    setCustomOpen((prev) => ({ ...prev, [q.id]: false }));
    setDrafts((prev) => ({
      ...prev,
      [q.id]: dismissMode
        ? { mode: "close", option_id: opt.id }
        : { mode: "option", option_id: opt.id, label: opt.label },
    }));
  }

  function toggleCustom(qid: string) {
    if (locked) return;
    setCustomOpen((prev) => {
      const nextOpen = !prev[qid];
      if (nextOpen) {
        setDrafts((dPrev) => {
          const cur = dPrev[qid];
          if (cur?.mode === "custom") return dPrev;
          return { ...dPrev, [qid]: { mode: "custom", custom_text: "" } };
        });
      } else {
        setDrafts((dPrev) => {
          if (dPrev[qid]?.mode !== "custom") return dPrev;
          const copy = { ...dPrev };
          delete copy[qid];
          return copy;
        });
      }
      return { ...prev, [qid]: nextOpen };
    });
  }

  const isDelegated =
    resolved && decision.resolution?.mode === "delegate";

  const statusPill = submitting ? (
    <span className="dc-status pending">
      <Loader2 className="spin" />
      {tr("提交中…")}
    </span>
  ) : resolved ? (
    <span className="dc-status resolved">
      {isDelegated ? <Sparkles /> : <Check />}
      {isDelegated ? tr("已交由助手决策") : tr("已确认")}
    </span>
  ) : closed ? (
    <span className="dc-status">{closedLabel}</span>
  ) : isMulti && answeredCount > 0 ? (
    <span className="dc-status pending">
      {tr("已选")} {answeredCount}/{questions.length}
    </span>
  ) : (
    <span className="dc-status pending">{tr("待确认")}</span>
  );

  const legacyChoiceText = isDelegated ? summary || delegateLabel : decision.resolution?.answers?.map(answer =>
    answer.mode === "custom" ? answer.custom_text?.trim() || answer.label : answer.label,
  ).filter(Boolean).join(" · ") || summary || tr("已确认");

  const checklistAnswers = decision.resolution?.answers?.filter(answer => answer.option_ids) || [];
  const resolvedCount = checklistAnswers.reduce((sum, answer) => sum + (answer.option_ids?.length ?? 0), 0);
  const hasNote = checklistAnswers.some(answer => answer.custom_text);
  const choiceText = checklistAnswers.length
    ? (resolvedCount || !hasNote ? tr("已选 {0} 项{1}", resolvedCount, hasNote ? tr(" · 含补充说明") : "") : tr("已补充说明"))
    : legacyChoiceText;
  const selectedCount = hasChecklist && !isMulti ? checklistDraft(singleQ.id).ids.length : 0;
  const minimum = singleQ.min_select ?? 1;
  const maximum = singleQ.max_select ?? singleQ.options.length;

  const receipt = resolved && <button type="button" className={"dc-receipt" + (hasChecklist ? " dc-check-receipt" : "")}
    id={readOnly ? undefined : `decision-${turnId}`} aria-expanded={resolvedExpanded}
    aria-label={tr("已确认：{0}，{1}详情", choiceText, resolvedExpanded ? tr("收起") : tr("展开"))}
    onClick={() => setResolvedExpanded(value => !value)}>
    <Check aria-hidden="true" /><span>{choiceText}</span><ChevronDown aria-hidden="true" />
  </button>;
  return <>
    {receipt}
    {(!resolved || resolvedExpanded) && <section
      id={readOnly || resolved || inbox ? undefined : `decision-${turnId}`}
      className={
        "dc-card" +
        (!isMulti ? " dc-single" : "") +
        (hasChecklist ? " dc-has-checklist" : "") +
        (resolved ? " resolved" : " pending") +
        (submitting ? " submitting" : "")
      }
      aria-label={decision.preference_confirm ? tr("确认写入长期偏好") : decision.title || tr("确认选项卡")}
    >
      <div className="dc-head">
        <div className="dc-head-title">
          <ListChecks aria-hidden="true" />
          <span className={decision.preference_write ? "dc-exact-preference" : undefined}>
            {directPreferenceChoice ? `${tr("确认写入长期偏好")}\n${singleQ.prompt}`
              : (!isMulti && singleQ.prompt) || decision.title || tr("请确认")}
          </span>
        </div>
        {(!inbox || submitting || isMulti) && statusPill}
        {closed && (
          <button type="button" className="dc-action-btn" aria-expanded={true}
            onClick={() => setClosedExpanded(false)}>
            {tr("收起")}
            <ChevronUp aria-hidden="true" />
          </button>
        )}
      </div>

      {link && <a className="dc-inline-link" href={link.href}>{link.label}</a>}
      <div className="dc-body">
        {questions.map((q, qIdx) => {
          const resolvedAns = resolvedMap.get(q.id);
          const draftAns = drafts[q.id];
          const isQuestionCustomOpen = Boolean(customOpen[q.id]);

          if (q.selection_mode === "multiple") return <div key={q.id} className="dc-question">
            {isMulti && <div className="dc-prompt">
              <span className="dc-q-index">{qIdx + 1}</span><span>{q.prompt}</span>
            </div>}
            {resolved ? <ChecklistReceipt question={q} answer={resolvedAns} /> : <>
              <DecisionChecklist question={q} draft={checklistDraft(q.id)}
                setDraft={draft => setChecklistDrafts(previous => ({ ...previous, [q.id]: draft }))}
                locked={locked} allowNote={canInteract && allowCustom} />
              {isMulti && <span className="dc-check-progress" aria-live="polite">
                {tr("已选 {0} / {1} 项", checklistDraft(q.id).ids.length, q.options.length)}
                {(q.min_select ?? 1) > 0 && tr(" · 至少选 {0} 项", q.min_select ?? 1)}
                {q.max_select != null && tr(" · 最多选 {0} 项", q.max_select)}
              </span>}
            </>}
          </div>;

          return (
            <div key={q.id} className="dc-question">
              {isMulti && (
                <div className="dc-prompt">
                  <span className="dc-q-index">{qIdx + 1}</span>
                  <span>{q.prompt}</span>
                </div>
              )}

              <div
                className="dc-options"
                role={directPreferenceChoice ? "group" : "radiogroup"}
                aria-label={q.prompt}
              >
                {q.options.map((opt) => {
                  const dismissMode = decisionDismissMode(opt);
                  const isChosenResolved =
                    resolved &&
                    resolvedAns?.mode === "option" &&
                    resolvedAns.option_id === opt.id;
                  const isSelectedDraft =
                    !resolved &&
                    draftAns?.mode === (dismissMode ? "close" : "option") &&
                    draftAns.option_id === opt.id;
                  const isHighlighted = isChosenResolved || isSelectedDraft;
                  const isDimmed = resolved && !isChosenResolved;
                  const showConfirm = !directPreferenceChoice && canInteract && isSelectedDraft && (!isMulti || Boolean(dismissMode));

                  return (
                    <div key={opt.id} className="dc-option-row">
                      <button
                        type="button"
                        role={directPreferenceChoice ? undefined : "radio"}
                        aria-checked={directPreferenceChoice ? undefined : isHighlighted}
                        disabled={dismissMode ? dismissLocked : locked}
                        className={
                          "dc-option" +
                          (opt.recommended && !resolved ? " recommended" : "") +
                          (isHighlighted ? " chosen" : "") +
                          (isDimmed ? " dimmed" : "")
                        }
                        onClick={() => selectOption(q, opt, dismissMode)}
                      >
                        <span className="dc-radio" aria-hidden="true">
                          {isChosenResolved ? (
                            <CheckCircle2 />
                          ) : isSelectedDraft ? (
                            <Check />
                          ) : null}
                        </span>
                        <span className="dc-option-body">
                          <span className="dc-option-top">
                            <span className="dc-option-label">{optionLabel(opt)}</span>
                            {opt.recommended && (
                              <span className="dc-rec-badge">{tr("推荐")}</span>
                            )}
                          </span>
                          {opt.description && (
                            <span className="dc-option-desc">
                              {opt.description}
                            </span>
                          )}
                        </span>
                      </button>
                      {showConfirm && (
                        <button
                          type="button"
                          className="dc-inline-confirm"
                          aria-label={tr("{0}：{1}", dismissMode ? tr("确认关闭") : tr("确认选择"), opt.label)}
                          disabled={dismissMode ? dismissLocked : locked}
                          onClick={(event) => {
                            // A double click on the row can land on the newly shown button.
                            if (event.detail > 1) return;
                            if (dismissMode) dismiss(dismissMode);
                            else submitSingleOption(q, opt);
                          }}
                        >
                          <Check aria-hidden="true" />
                          {tr("确认")}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>

              {/* Resolved custom text display for this question */}
              {resolved && resolvedAns?.mode === "custom" && resolvedAns.custom_text && (
                <div className="dc-resolved-note">
                  <MessageSquareText aria-hidden="true" />
                  <span>
                    <b>{tr("自定义回复：")}</b>
                    {resolvedAns.custom_text}
                  </span>
                </div>
              )}

              {/* Multi-question per-item custom reply toggle & inline input */}
              {!resolved && canInteract && isMulti && allowCustom && (
                <div className="dc-q-custom">
                  {!isQuestionCustomOpen ? (
                    <button
                      type="button"
                      className="dc-inline-link"
                      disabled={locked}
                      onClick={() => toggleCustom(q.id)}
                    >
                      <PenLine />
                      {tr("自定义这项回复")}
                    </button>
                  ) : (
                    <div className="dc-custom-box compact">
                      <textarea
                        rows={2}
                        maxLength={1200}
                        disabled={locked}
                        placeholder={tr("针对「{0}」输入自定义说明…", q.prompt.slice(0, 24))}
                        value={
                          draftAns?.mode === "custom" ? draftAns.custom_text : ""
                        }
                        onChange={(e) =>
                          setDrafts((prev) => ({
                            ...prev,
                            [q.id]: {
                              mode: "custom",
                              custom_text: e.target.value,
                            },
                          }))
                        }
                      />
                      <div className="dc-custom-actions">
                        <button
                          type="button"
                          className="dc-ghost-btn"
                          disabled={locked}
                          onClick={() => toggleCustom(q.id)}
                        >
                          {tr("取消自定义")}
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          );
        })}

        {/* Single-question inline custom reply input */}
        {!resolved && canInteract && !isMulti && singleQ && singleCustomVisible && (
          <div className="dc-custom-box">
            <textarea
              ref={singleCustomRef}
              rows={2}
              maxLength={1200}
              disabled={locked}
              placeholder={tr("输入你的补充说明或自定义方案…")}
              value={
                drafts[singleQ.id]?.mode === "custom"
                  ? (drafts[singleQ.id] as { mode: "custom"; custom_text: string })
                      .custom_text
                  : ""
              }
              onChange={(e) =>
                setDrafts((prev) => ({
                  ...prev,
                  [singleQ.id]: {
                    mode: "custom",
                    custom_text: e.target.value,
                  },
                }))
              }
              onKeyDown={(e) => {
                if (
                  e.key === "Enter" &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault();
                  submitSingleCustom(singleQ);
                }
              }}
            />
            <div className="dc-custom-actions">
              <button
                type="button"
                className="dc-ghost-btn"
                disabled={locked}
                onClick={() => toggleCustom(singleQ.id)}
              >
                {tr("取消")}
              </button>
              <button
                type="button"
                className="primary dc-send-btn"
                disabled={
                  locked ||
                  !(
                    drafts[singleQ.id]?.mode === "custom" &&
                    (
                      drafts[singleQ.id] as {
                        mode: "custom";
                        custom_text: string;
                      }
                    ).custom_text.trim()
                  )
                }
                onClick={() => submitSingleCustom(singleQ)}
              >
                <Send />
                {tr("发送回复")}
              </button>
            </div>
          </div>
        )}

        {/* Delegated resolution summary */}
        {isDelegated && (
          <div className="dc-resolved-note delegate">
            <Sparkles aria-hidden="true" />
            <span>{tr("已交给助手按最佳判断自主决策并继续执行")}</span>
          </div>
        )}
      </div>

      {!resolved && canInteract && (allowCustom || allowDelegate || isMulti || hasChecklist || (!closed && onDismiss)) && (
        <div className="dc-footer">
          {hasChecklist && !isMulti && <span className="dc-check-progress" aria-live="polite">
            {tr("已选 {0} / {1} 项", selectedCount, singleQ.options.length)}
            {minimum > 0 && tr(" · 至少选 {0} 项", minimum)}
            {maximum < singleQ.options.length && tr(" · 最多选 {0} 项", maximum)}
          </span>}
          <div className="dc-footer-secondary">
            {!isMulti && !hasChecklist && allowCustom && singleQ && (
              <button
                type="button"
                className={
                  "dc-action-btn" + (singleCustomVisible ? " active" : "")
                }
                disabled={locked}
                aria-expanded={singleCustomVisible}
                onClick={() => toggleCustom(singleQ.id)}
              >
                <PenLine />
                {tr("自定义回复")}
              </button>
            )}
            {allowDelegate && (
              <button
                type="button"
                className="dc-action-btn delegate"
                disabled={locked}
                onClick={submitDelegate}
              >
                <Sparkles />
                {delegateLabel}
              </button>
            )}
            {!closed && onDismiss && (
              <button type="button" className="dc-action-btn" disabled={dismissLocked}
                onClick={() => dismiss("cancel")}>
                <X />
                {tr("取消确认")}
              </button>
            )}
          </div>
          {(isMulti || hasChecklist) && (
            <button
              type="button"
              className="primary dc-submit-btn"
              disabled={locked || !allAnswered}
              onClick={submitMulti}
            >
              <Check />
              {hasChecklist && !isMulti
                ? tr("{0} ({1} 项)", singleQ.submit_label || tr("确认采纳"), selectedCount)
                : allAnswered
                ? tr("确认提交")
                : tr("确认提交 ({0}/{1})", answeredCount, questions.length)}
            </button>
          )}
        </div>
      )}
    </section>}
  </>;
}
