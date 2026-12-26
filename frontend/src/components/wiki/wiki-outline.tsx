import { tr } from "../../i18n/index.ts";
import type { TocItem } from "../../lib/wiki/wiki-markdown";

export function WikiOutline({ toc, active, jump }: { toc: TocItem[]; active: string; jump: (id: string) => void }) {
  const startLevel = toc.reduce((level, item) => Math.min(level, item.level), 6);
  return <nav aria-label={tr("专页大纲")}>
    {toc.length ? <ul className="wiki-toc">{toc.map((item) => <li key={item.id}>
      <button type="button" aria-current={active === item.id ? "location" : undefined}
        style={{ paddingInlineStart: 15 + (item.level - startLevel) * 10 }} onClick={() => jump(item.id)}>{item.text}</button>
    </li>)}</ul> : <p className="wiki-history-hint">{tr("这篇专页还没有分节标题。")}</p>}
  </nav>;
}
