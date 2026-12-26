import { tr } from "../../i18n/index.ts";
export type WikiRoute =
  | { kind: "home" }
  | { kind: "page"; id: number; edit?: boolean; asOf?: string }
  | { kind: "graph"; space?: string; focus?: number };

function pageId(value: string | null): number | undefined {
  if (!value || !/^\d+$/.test(value)) return;
  const id = Number(value);
  if (Number.isSafeInteger(id) && id > 0) return id;
}

export function parseWikiHash(hash: string): WikiRoute | undefined {
  const [path, query = ""] = hash.split("?", 2);
  const params = new URLSearchParams(query);
  if (path === "#wiki") return { kind: "home" };
  if (path === "#wiki/graph") {
    return { kind: "graph", space: params.get("space") || undefined, focus: pageId(params.get("focus")) };
  }
  const match = /^#wiki\/page\/(\d+)$/.exec(path);
  const id = pageId(match?.[1] ?? null);
  if (id) {
    const asOf = params.get("version");
    if (asOf && asOf.length <= 64) return { kind: "page", id, asOf };
    return { kind: "page", id, edit: params.get("edit") === "1" };
  }
  if (path.startsWith("#wiki/")) return { kind: "home" };
}

export function wikiHash(route: WikiRoute): string {
  if (route.kind === "home") return "#wiki";
  if (route.kind === "page") {
    const query = route.asOf ? `?version=${encodeURIComponent(route.asOf)}` : route.edit ? "?edit=1" : "";
    return `#wiki/page/${route.id}${query}`;
  }
  const query = new URLSearchParams();
  if (route.space) query.set("space", route.space);
  if (route.focus) query.set("focus", String(route.focus));
  return "#wiki/graph" + (query.size ? "?" + query : "");
}

export function allowWikiNavigation(hash: string, current: string, dirty: boolean, saving: boolean,
  confirm: (message: string) => boolean) {
  return hash === current || (!saving && (!dirty || confirm(tr("有未保存的 Wiki 修订。放弃修改并离开？"))));
}
