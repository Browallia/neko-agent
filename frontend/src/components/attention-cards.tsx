import { tr } from "../i18n/index.ts";
import { ArrowRight, Bell } from "lucide-react";
import { attentionLink } from "../lib/decision-ui";
import type { AttentionCard } from "../lib/chat-types";
import { Markdown } from "./markdown";

export function AttentionCards({ cards, timestamp }: { cards: AttentionCard[]; timestamp?: string }) {
  return <div className="attention-cards">
    {cards.map((card, index) => {
      const link = attentionLink(card.deep_link);
      return (
        <section className="attention-card" key={index}>
          <header>
            <Bell size={16} aria-hidden />
            <span>{card.source_label || tr("插件提醒")}</span>
            {timestamp && <time>{timestamp}</time>}
          </header>
          <strong className="attention-title"><Markdown text={card.title} compact="label" /></strong>
          {card.summary && <p><Markdown text={card.summary} compact="links" /></p>}
          {card.receipts.length > 0 && <details>
            <summary>{tr("查看回执（{0}）", card.receipts.length)}</summary>
            {card.receipts.map((text, i) => <p key={i}>{text}</p>)}
          </details>}
          {(link || card.status_label) && <footer>
            {card.status_label && <span>{card.status_label}</span>}
            {link && <a href={link.href}>{link.label} <ArrowRight size={16} aria-hidden /></a>}
          </footer>}
        </section>
      );
    })}
  </div>;
}
