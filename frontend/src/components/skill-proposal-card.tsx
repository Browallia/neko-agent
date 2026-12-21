import { useId, useState } from "react";
import { Check, Sparkles } from "lucide-react";
import type { ProposalResolution, SkillProposalPreview } from "../lib/dream-types";
import { Markdown } from "./markdown";
import { formatSkillExecutor } from "./skills";
import "../styles/skill-proposal-card.css";

export function SkillProposalCard({
  skill, text, id, resolving, onResolve, locate,
}: {
  skill?: SkillProposalPreview;
  text: string;
  id?: string;
  resolving?: ProposalResolution | null;
  onResolve?: (action: "accept" | "dismiss") => void;
  locate?: (messageId: number) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const stepsId = useId();
  const steps = (skill?.steps ?? []).filter((step) => typeof step === "string" && step.trim());
  const action = resolving?.id === id ? resolving?.action : undefined;
  const sources = skill?.evidence_sources ?? skill?.evidence_ids?.map((id) => ({ id, day: undefined }));

  return (
    <article className="skill-briefing-card">
      <div className="skill-briefing-head">
        <span className="skill-briefing-kicker"><Sparkles aria-hidden="true" /> Skill 建议</span>
        {skill?.executor && <span className="skill-briefing-executor">
          执行器 · {formatSkillExecutor(skill.executor)}
        </span>}
      </div>
      {(skill?.title || skill?.slug) && <div className="skill-briefing-title">{skill.title || skill.slug}</div>}
      {skill?.trigger && <div className="skill-briefing-trigger">
        <span className="skill-briefing-label">触发条件</span><span>{skill.trigger}</span>
      </div>}
      {skill?.when_not_to_use && <div className="skill-briefing-trigger">
        <span className="skill-briefing-label">不适用</span><span>{skill.when_not_to_use}</span>
      </div>}
      {steps.length > 0 ? (
        <div className="skill-briefing-steps">
          <ol id={stepsId}>
            {(expanded ? steps : steps.slice(0, 3)).map((step, index) => <li key={index}>{step}</li>)}
          </ol>
          {steps.length > 3 && <button type="button" className="skill-steps-toggle"
            aria-expanded={expanded} aria-controls={stepsId} onClick={() => setExpanded(!expanded)}>
            {expanded ? "收起步骤" : `展开全部 ${steps.length} 步`}
          </button>}
        </div>
      ) : text && <p className="skill-briefing-fallback">{text}</p>}
      {skill?.content_preview && <details className="skill-preview">
        <summary>查看将保存的 Markdown</summary>
        <Markdown text={skill.content_preview} />
      </details>}
      {(skill?.evidence_summary || !!sources?.length) && <div className="skill-evidence">
        <span className="skill-briefing-label">证据来源</span>
        {skill?.evidence_summary && <span>{skill.evidence_summary}</span>}
        {!!sources?.length && <ul>{sources.map((source) => {
          const label = [source.day, `对话 #${source.id}`].filter(Boolean).join(" · ");
          return <li key={source.id}>{locate
            ? <button type="button" className="skill-steps-toggle" onClick={() => locate(source.id)}>{label}</button>
            : label}</li>;
        })}</ul>}
      </div>}
      {onResolve && id && <div className="row skill-briefing-actions">
        <button type="button" className="pill skill-adopt-btn" disabled={Boolean(resolving)} onClick={() => onResolve("accept")}>
          <Check aria-hidden="true" /> {action === "accept" ? "采纳中…" : "采纳"}
        </button>
        <button type="button" className="pill skill-dismiss-btn" disabled={Boolean(resolving)} onClick={() => onResolve("dismiss")}>
          {action === "dismiss" || action === "ignore" ? "处理中…" : "先不用"}
        </button>
      </div>}
    </article>
  );
}
