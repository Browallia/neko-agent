import { tr } from "../../i18n/index.ts";
import { useRef, useState } from "react";
import type { Space } from "../library";
import { wikiRequest, type WikiApi, type WikiPage, type WikiCatalogPage } from "../../lib/wiki/wiki-types";
import { WikiDialog } from "./wiki-dialog";

export function WikiCreateDialog({ api, spaces, initial, onDismiss, onCreate, onPending, pages }: {
  api: WikiApi; spaces: Space[]; initial: { title: string; space: string };
  onDismiss: () => void; onCreate: (page: WikiPage) => void;
  onPending: (pending: boolean) => void; pages: WikiCatalogPage[];
}) {
  const busy = useRef(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const active = spaces.filter((space) => !space.archived);
  return <WikiDialog title={tr("新建专页")} onDismiss={onDismiss} busy={pending}>
    <form className="wiki-create-form" onSubmit={async (event) => {
      event.preventDefault();
      if (busy.current) return;
      const fields = new FormData(event.currentTarget);
      const title = String(fields.get("title") ?? "").trim();
      const conclusions = String(fields.get("content") ?? "").trim();
      if (!title || !conclusions) { setError(tr("请填写标题和初始正文。")); return; }
      const space = String(fields.get("space") || "");
      const slug = /^[\x00-\x7F]+$/.test(title) ? title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 64) : "";
      if (pages.some((page) => (!space || page.space_slug === space)
        && (page.title === title || (slug && page.slug === slug)))) {
        setError(tr("该空间已有同名专页，请从目录打开并编辑。"));
        return;
      }
      busy.current = true;
      onPending(true);
      setPending(true);
      setError("");
      try {
        const page = await wikiRequest<WikiPage>(api, "wiki/compile", "POST", {
          title, space_slug: space || undefined, content: conclusions, conclusions, summary: conclusions.replace(/\s+/g, " ").slice(0, 180),
        });
        onPending(false);
        onCreate(page);
      } catch (error) {
        setError((error as Error).message);
      } finally {
        onPending(false);
        busy.current = false;
        setPending(false);
      }
    }}>
      {error && <p role="alert">{error}</p>}
      <label>{tr("空间")}<select name="space" defaultValue={active.some((space) => space.slug === initial.space) ? initial.space : active[0]?.slug}>
        {active.map((space) => <option key={space.slug} value={space.slug}>{space.name}</option>)}
      </select></label>
      <label>{tr("标题")}<input name="title" maxLength={160} required defaultValue={initial.title} /></label>
      <label>{tr("初始正文")}<textarea name="content" rows={5} maxLength={100000} required /></label>
      <button className="primary" disabled={pending}>{pending ? tr("正在创建…") : tr("创建专页")}</button>
    </form>
  </WikiDialog>;
}
