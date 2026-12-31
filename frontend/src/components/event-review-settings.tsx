import { useEffect, useRef, useState, type FormEvent } from "react";
import { SettingsSection } from "./settings-section";
import { tr } from "../i18n/index.ts";
import type { AppApi } from "../lib/batch-a";
import "./event-review-settings.css";

const endpoint = "settings/event-review";
type Repository = {
  repo: string;
  two_stage_review: boolean;
  stage2_full_access: boolean;
  delivery: "silent" | "summary";
  path: string;
  wiki_pages: string[];
};
type Snapshot = { revision: string; repos: Repository[] };
type Draft = Omit<Repository, "wiki_pages"> & { id: number; wiki: string };

function toDraft({ wiki_pages, ...row }: Repository, id: number): Draft {
  return { ...row, stage2_full_access: row.two_stage_review && row.stage2_full_access === true, wiki: wiki_pages.join("\n"), id };
}

function errorCode(error: unknown) {
  const detail = (error as { detail?: unknown })?.detail;
  return typeof detail === "object" && detail ? (detail as { code?: unknown }).code : detail;
}

function errorText(detail: unknown) {
  switch (detail) {
    case "event_review_host_only": return tr("请使用宿主访问权限查看或修改评审设置。");
    case "event_review_repo": return tr("仓库名称无效，请填写 owner/repo 或 forge:host:owner/repo。");
    case "event_review_duplicate": return tr("列表中有重复的仓库。");
    case "event_review_full_access_requires_two_stage": return tr("请先启用两段式评审，再允许第二阶段使用完整权限。");
    case "event_review_path": return tr("本机路径必须指向受支持的 Git 仓库，不能指向受保护目录。");
    case "event_review_wiki": return tr("Wiki 白名单无效。每项使用「空间/页面」格式，最多 24 项。");
    case "event_review_conflict": return tr("配置已在别处更新，请重新读取后再保存。");
    case "event_review_config": return tr("无法安全读取或保存宿主配置，请检查 config.toml。");
    default: return tr("请求失败，请检查服务并重试");
  }
}

export function EventReviewSettings({ api }: { api: AppApi }) {
  const [opened, setOpened] = useState(false);
  const [reload, setReload] = useState(0);
  const [saved, setSaved] = useState<Snapshot>();
  const [draft, setDraft] = useState<Draft[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const [confirmed, setConfirmed] = useState(false);
  const nextId = useRef(0);

  useEffect(() => {
    if (!opened) return;
    const controller = new AbortController();
    setSaved(undefined);
    setError(undefined);
    setConfirmed(false);
    void (async () => {
      try {
        const data: Snapshot = await (await api(endpoint, { signal: controller.signal })).json();
        if (controller.signal.aborted) return;
        setSaved(data);
        setDraft(data.repos.map(row => toDraft(row, ++nextId.current)));
      } catch (e) {
        if (!controller.signal.aborted) setError(errorCode(e) ?? "request_failed");
      }
    })();
    return () => controller.abort();
  }, [api, opened, reload]);

  function edit(id: number, patch: Partial<Draft>) {
    setConfirmed(false);
    setDraft(current => current.map(row => row.id === id ? { ...row, ...patch } : row));
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!saved || busy || error === "event_review_conflict") return;
    setBusy(true);
    setError(undefined);
    setConfirmed(false);
    try {
      const repos: Repository[] = draft.map(({ id: _id, wiki, ...row }) => ({
        ...row, repo: row.repo.trim(), path: row.path.trim(),
        wiki_pages: [...new Set(wiki.split(/[,，\r\n]+/).map(page => page.trim()).filter(Boolean))],
      }));
      const data: Snapshot = await (await api(endpoint, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ revision: saved.revision, repos }),
      })).json();
      setSaved(data);
      setDraft(data.repos.map((row, index) => toDraft(row, draft[index].id)));
      setConfirmed(true);
    } catch (e) {
      setError(errorCode(e) ?? "request_failed");
    } finally {
      setBusy(false);
    }
  }

  return <SettingsSection id="event-review" label={tr("外部事件评审（安全与隐私）")}
    value={saved ? tr("{0} 个仓库已启用", saved.repos.filter(row => row.two_stage_review).length) : tr("按需读取")}
    onOpen={() => setOpened(true)}>
    <form className="card web-search-settings" onSubmit={event => void save(event)}>
      <p>{tr("两段式评审默认关闭，只用于明确启用且来源可信的仓库。复审可参考主聊与项目经验，默认只读且禁用联网工具，不会自动发布 PR 评论。复审上下文仍会发送给所选模型服务商。")}</p>
      <p>{tr("请先在「访问权限与联网」中选择可信评审来源。")}</p>
      {error != null && <p role="alert">{errorText(error)}</p>}
      {!saved ? (error ? <div className="web-search-actions">
        <button type="button" onClick={() => setReload(value => value + 1)}>{tr("重试")}</button>
      </div> : <p role="status">{tr("正在读取评审设置…")}</p>) : <>
        {draft.length === 0 && <p>{tr("尚未配置评审仓库。")}</p>}
        {draft.map(row => <fieldset className="web-search-settings event-review-repo" aria-label={row.repo || tr("评审仓库")} disabled={busy} key={row.id}>
          <label><span>{tr("评审仓库")}</span><input value={row.repo} required maxLength={512} placeholder="owner/repo"
            onChange={event => edit(row.id, { repo: event.target.value, stage2_full_access: false })} /></label>
          <label><span>{tr("启用两段式评审")}</span><input type="checkbox" checked={row.two_stage_review}
            onChange={event => edit(row.id, { two_stage_review: event.target.checked, stage2_full_access: false })} /></label>
          {row.two_stage_review && <>
            <label><span>{tr("第二阶段允许完整权限（Full Access）")}</span>
              <input type="checkbox" checked={row.stage2_full_access} aria-describedby={`event-review-full-access-${row.id}`}
                onChange={event => edit(row.id, { stage2_full_access: event.target.checked })} /></label>
            <p id={`event-review-full-access-${row.id}`}>{tr("第一阶段仍严格隔离，只有通过安检才会复审。开启此项且宿主处于完整权限模式时，复审将获得与手动触发相同的完整本地权限，可读写本机文件、运行命令和联网。仅建议用于完全信任且愿意自担风险的仓库。宿主仍不会自动发布 PR 评论。")}</p>
          </>}
          <label><span>{tr("复审回执")}</span><select value={row.delivery}
            onChange={event => edit(row.id, { delivery: event.target.value === "summary" ? "summary" : "silent" })}>
            <option value="silent">{tr("静默留痕")}</option>
            <option value="summary">{tr("本地私密摘要")}</option>
          </select></label>
          <label><span>{tr("本机 Git 仓库路径（可选）")}</span><input value={row.path} maxLength={4096}
            onChange={event => edit(row.id, { path: event.target.value })} /></label>
          <label><span>{tr("非私密 Wiki 白名单（逗号或换行分隔）")}</span><textarea value={row.wiki} rows={2}
            maxLength={6000} onChange={event => edit(row.id, { wiki: event.target.value })} /></label>
          <div className="web-search-actions"><button type="button" onClick={() => {
            setConfirmed(false);
            setDraft(current => current.filter(other => other.id !== row.id));
          }}>{tr("移除仓库")}</button></div>
        </fieldset>)}
        <div className="web-search-actions">
          <button type="button" disabled={busy || draft.length >= 100} onClick={() => {
            setConfirmed(false);
            const id = ++nextId.current;
            setDraft(current => [...current, { id, repo: "", two_stage_review: false, stage2_full_access: false,
              delivery: "silent", path: "", wiki: "" }]);
          }}>{tr("添加仓库")}</button>
          <button type="submit" className="primary" disabled={busy || error === "event_review_conflict"}>{tr("保存评审设置")}</button>
          {error === "event_review_conflict" && <button type="button" onClick={() => setReload(value => value + 1)}>
            {tr("放弃修改并重新读取")}
          </button>}
        </div>
        {confirmed && <p role="status">{tr("评审设置已保存。")}</p>}
      </>}
    </form>
  </SettingsSection>;
}
