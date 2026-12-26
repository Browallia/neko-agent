import { tr } from "../i18n/index.ts";
import { ArrowUpRight, Bell } from "lucide-react";
import { attentionLink } from "../lib/decision-ui";
import type { AttentionCard } from "../lib/chat-types";

export function AttentionCards({ cards }: { cards: AttentionCard[] }) {
  return <div className="attention-cards">
    {cards.map((card, index) => {
      const link = attentionLink(card.deep_link);
      return (
        <section className="attention-card" key={index}>
          <header><Bell size={15} aria-hidden />{tr("插件提醒")}</header>
          <strong>{card.title}</strong>
          {card.summary && <p>{card.summary}</p>}
          {link && <a href={link.href}>{link.label} <ArrowUpRight size={15} aria-hidden /></a>}
          {card.receipts.length > 0 && <details>
            <summary>{tr("查看回执（{0}）", card.receipts.length)}</summary>
            {card.receipts.map((text, i) => <p key={i}>{text}</p>)}
          </details>}
        </section>
      );
    })}
  </div>;
}
