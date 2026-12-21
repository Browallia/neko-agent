import { useEffect, useRef, useState } from "react";
import { ChevronDown, Copy, Loader2, Puzzle, Trash2 } from "lucide-react";
import "../styles/skills.css";

export type SkillSummary = {
  slug: string;
  local_slug?: string;
  title: string;
  trigger: string;
  executor: string;
  updated_at: string;
  source?: "user" | "plugin";
  read_only?: boolean;
  source_plugin_id?: string | null;
  source_plugin_name?: string | null;
  priority?: number;
  enabled?: boolean;
  overridden_by_user?: boolean;
};

export type SkillDetail = SkillSummary & {
  content: string;
};

export type SkillPayload = {
  title: string;
  trigger: string;
  executor: string;
  content: string;
};

const EXECUTOR_LABELS: Record<string, string> = {
  main: "主对话",
  auto: "智能自动",
  agy: "AGY",
  codex: "Codex",
  claude: "Claude",
  deepseek: "DeepSeek",
  ollama: "Ollama",
  local: "本地规则",
};

const EXECUTOR_PRESETS = ["main", "agy", "codex", "deepseek", "ollama", "auto"];

export function formatSkillExecutor(executor?: string): string {
  const raw = (executor || "main").trim();
  if (!raw) return "主对话";
  return EXECUTOR_LABELS[raw.toLowerCase()] || raw;
}

function formatUpdated(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

type Draft = {
  title: string;
  trigger: string;
  executor: string;
  content: string;
};

export function SkillsManager({
  skills,
  loading = false,
  onLoadDetail,
  onSave,
  onDelete,
  onTogglePluginSkill,
  onClonePluginSkill,
}: {
  skills: SkillSummary[];
  loading?: boolean;
  onLoadDetail: (slug: string) => Promise<SkillDetail>;
  onSave: (slug: string, payload: SkillPayload) => Promise<SkillDetail>;
  onDelete: (slug: string, title: string) => Promise<void>;
  onTogglePluginSkill?: (slug: string, enabled: boolean) => Promise<SkillDetail>;
  onClonePluginSkill?: (slug: string) => Promise<SkillDetail>;
}) {
  const [expandedSlug, setExpandedSlug] = useState<string | null>(null);
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [loadingSlug, setLoadingSlug] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [togglingSlug, setTogglingSlug] = useState<string | null>(null);
  const [cloningSlug, setCloningSlug] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [inlineError, setInlineError] = useState("");
  const loadSeqRef = useRef(0);

  useEffect(() => {
    if (expandedSlug && !skills.some((s) => s.slug === expandedSlug)) {
      setExpandedSlug(null);
      setDetail(null);
      setDraft(null);
      setConfirmDelete(false);
      setInlineError("");
    }
  }, [skills, expandedSlug]);

  async function openSkill(slug: string) {
    const seq = ++loadSeqRef.current;
    setExpandedSlug(slug);
    setDetail(null);
    setDraft(null);
    setConfirmDelete(false);
    setInlineError("");
    setLoadingSlug(slug);
    try {
      const loaded = await onLoadDetail(slug);
      if (loadSeqRef.current !== seq) return;
      setDetail(loaded);
      setDraft({
        title: loaded.title,
        trigger: loaded.trigger,
        executor: loaded.executor,
        content: loaded.content,
      });
    } catch (e) {
      if (loadSeqRef.current !== seq) return;
      setInlineError(e instanceof Error ? e.message : String(e));
    } finally {
      if (loadSeqRef.current === seq) {
        setLoadingSlug(null);
      }
    }
  }

  function toggle(slug: string) {
    if (saving || deleting) return;
    if (expandedSlug === slug) {
      loadSeqRef.current += 1;
      setExpandedSlug(null);
      setDetail(null);
      setDraft(null);
      setLoadingSlug(null);
      setConfirmDelete(false);
      setInlineError("");
      return;
    }
    void openSkill(slug);
  }

  const isDirty = Boolean(
    detail &&
      draft &&
      !detail.read_only &&
      (draft.title !== detail.title ||
        draft.trigger !== detail.trigger ||
        draft.executor !== detail.executor ||
        draft.content !== detail.content),
  );

  const canSubmit = Boolean(
    draft &&
      draft.title.trim() &&
      draft.trigger.trim() &&
      draft.executor.trim() &&
      draft.content.trim(),
  );

  async function handleSave(e: React.FormEvent, slug: string) {
    e.preventDefault();
    if (!draft || !canSubmit || saving || deleting) return;
    setSaving(true);
    setInlineError("");
    try {
      const updated = await onSave(slug, {
        title: draft.title.trim(),
        trigger: draft.trigger.trim(),
        executor: draft.executor.trim(),
        content: draft.content,
      });
      setDetail(updated);
      setDraft({
        title: updated.title,
        trigger: updated.trigger,
        executor: updated.executor,
        content: updated.content,
      });
      setConfirmDelete(false);
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete(item: SkillSummary) {
    if (saving || deleting) return;
    setDeleting(true);
    setInlineError("");
    try {
      await onDelete(item.slug, item.title);
      setExpandedSlug(null);
      setDetail(null);
      setDraft(null);
      setConfirmDelete(false);
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : String(err));
    } finally {
      setDeleting(false);
    }
  }

  async function handleTogglePluginSkill(item: SkillSummary, nextEnabled: boolean) {
    if (!onTogglePluginSkill || togglingSlug) return;
    setTogglingSlug(item.slug);
    setInlineError("");
    try {
      const updated = await onTogglePluginSkill(item.slug, nextEnabled);
      if (detail && detail.slug === item.slug) {
        setDetail(updated);
      }
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : String(err));
    } finally {
      setTogglingSlug(null);
    }
  }

  async function handleClonePluginSkill(item: SkillSummary) {
    if (!onClonePluginSkill || cloningSlug) return;
    setCloningSlug(item.slug);
    setInlineError("");
    try {
      const created = await onClonePluginSkill(item.slug);
      setExpandedSlug(created.slug);
      setDetail(created);
      setDraft({
        title: created.title,
        trigger: created.trigger,
        executor: created.executor,
        content: created.content,
      });
      setConfirmDelete(false);
    } catch (err) {
      setInlineError(err instanceof Error ? err.message : String(err));
    } finally {
      setCloningSlug(null);
    }
  }

  if (loading && !skills.length) {
    return (
      <div className="card skills-card">
        <p className="skills-loading-inline">
          <Loader2 className="spin" aria-hidden="true" />
          正在读取 Skills…
        </p>
      </div>
    );
  }

  if (!skills.length) {
    return (
      <div className="card skills-card skills-empty">
        <p className="skills-empty-title">还没有已保存的 Skill</p>
        <p className="skills-empty-desc">
          Dreaming 会自动从高频重复流程中提炼 Skill 建议，采纳后或安装带内置 Skill 的插件后即可在此管理。
        </p>
      </div>
    );
  }

  return (
    <div className="card skills-card">
      <div className="skills-list">
        {skills.map((item) => {
          const isOpen = expandedSlug === item.slug;
          const isLoading = loadingSlug === item.slug;
          const isPlugin = item.source === "plugin" || Boolean(item.read_only);
          const isEnabled = item.enabled !== false;
          const isToggling = togglingSlug === item.slug;
          const isCloning = cloningSlug === item.slug;
          const pluginBadge = item.source_plugin_name || item.source_plugin_id || "插件";

          return (
            <div
              key={item.slug}
              className={
                "skill-item" +
                (isOpen ? " is-open" : "") +
                (isPlugin && !isEnabled ? " is-muted" : "")
              }
            >
              <div className="skill-item-head-row">
                <button
                  type="button"
                  className="skill-item-head"
                  aria-expanded={isOpen}
                  onClick={() => toggle(item.slug)}
                >
                  <span className="skill-item-summary">
                    <span className="skill-item-top">
                      <span className="skill-item-title">{item.title}</span>
                      <span className="skill-executor-chip">
                        {formatSkillExecutor(item.executor)}
                      </span>
                      {isPlugin && (
                        <span
                          className="skill-plugin-badge"
                          title={`来自插件 ${item.source_plugin_id || pluginBadge}`}
                        >
                          <Puzzle aria-hidden="true" />
                          {pluginBadge}
                        </span>
                      )}
                      {isPlugin && item.overridden_by_user && (
                        <span className="skill-override-badge">已被自定义覆盖</span>
                      )}
                      {isPlugin && !isEnabled && (
                        <span className="skill-muted-badge">已停用</span>
                      )}
                    </span>
                    <span className="skill-item-trigger">{item.trigger}</span>
                  </span>
                  <ChevronDown className="skill-chevron" aria-hidden="true" />
                </button>
                {isPlugin && onTogglePluginSkill && (
                  <label
                    className="skill-plugin-toggle"
                    title={isEnabled ? "停用此插件 Skill" : "启用此插件 Skill"}
                  >
                    <input
                      type="checkbox"
                      aria-label={`启用插件 Skill ${item.title}`}
                      checked={isEnabled}
                      disabled={Boolean(togglingSlug)}
                      onChange={(e) =>
                        void handleTogglePluginSkill(item, e.target.checked)
                      }
                    />
                    <span>{isToggling ? "…" : isEnabled ? "启用" : "停用"}</span>
                  </label>
                )}
              </div>

              {isOpen && (
                <div className="skill-item-body">
                  {isLoading ? (
                    <p className="skills-loading-inline">
                      <Loader2 className="spin" aria-hidden="true" />
                      加载 Skill 内容中…
                    </p>
                  ) : detail && isPlugin ? (
                    <div className="skill-editor skill-readonly-view">
                      <div className="skill-editor-meta">
                        <span>
                          标识：<code>{detail.slug}</code>
                          {" · "}只读插件内置 Skill
                        </span>
                        <span>更新于 {formatUpdated(detail.updated_at)}</span>
                      </div>

                      {detail.overridden_by_user && (
                        <p className="skill-readonly-note">
                          你已创建同名自定义 Skill（<code>{detail.local_slug}</code>），主对话将优先使用你的自定义版本。
                        </p>
                      )}

                      <div className="skill-readonly-content">
                        <pre>{detail.content}</pre>
                      </div>

                      {inlineError && (
                        <p className="skill-inline-error" role="alert">
                          {inlineError}
                        </p>
                      )}

                      <div className="skill-editor-actions">
                        <div className="skill-editor-actions-left">
                          {onClonePluginSkill && (
                            <button
                              type="button"
                              className="primary skill-clone-btn"
                              disabled={isCloning || Boolean(togglingSlug)}
                              onClick={() => void handleClonePluginSkill(item)}
                            >
                              <Copy aria-hidden="true" />
                              {isCloning
                                ? "复制中…"
                                : detail.overridden_by_user
                                  ? "重新覆盖为自定义"
                                  : "复制为自定义"}
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={isCloning}
                            onClick={() => toggle(item.slug)}
                          >
                            收起
                          </button>
                        </div>
                      </div>
                    </div>
                  ) : detail && draft ? (
                    <form
                      className="skill-editor"
                      onSubmit={(e) => handleSave(e, item.slug)}
                    >
                      <div className="skill-editor-meta">
                        <span>
                          标识：<code>{detail.slug}</code>
                        </span>
                        <span>更新于 {formatUpdated(detail.updated_at)}</span>
                      </div>

                      <div className="skill-editor-grid">
                        <label className="skill-field">
                          名称
                          <input
                            type="text"
                            required
                            maxLength={80}
                            value={draft.title}
                            onChange={(e) =>
                              setDraft({ ...draft, title: e.target.value })
                            }
                          />
                        </label>
                        <label className="skill-field">
                          执行器
                          <input
                            type="text"
                            required
                            maxLength={40}
                            list={`skill-executors-${item.slug}`}
                            value={draft.executor}
                            onChange={(e) =>
                              setDraft({ ...draft, executor: e.target.value })
                            }
                          />
                          <datalist id={`skill-executors-${item.slug}`}>
                            {EXECUTOR_PRESETS.map((preset) => (
                              <option key={preset} value={preset} />
                            ))}
                          </datalist>
                        </label>
                      </div>

                      <label className="skill-field">
                        触发条件
                        <input
                          type="text"
                          required
                          maxLength={160}
                          value={draft.trigger}
                          onChange={(e) =>
                            setDraft({ ...draft, trigger: e.target.value })
                          }
                        />
                      </label>

                      <label className="skill-field">
                        执行步骤与正文
                        <textarea
                          rows={6}
                          required
                          maxLength={12000}
                          className="drawer-textarea skill-content-textarea"
                          placeholder="输入清晰、可复用的执行步骤…"
                          value={draft.content}
                          onChange={(e) =>
                            setDraft({ ...draft, content: e.target.value })
                          }
                        />
                      </label>

                      {inlineError && (
                        <p className="skill-inline-error" role="alert">
                          {inlineError}
                        </p>
                      )}

                      <div className="skill-editor-actions">
                        <div className="skill-editor-actions-left">
                          <button
                            type="submit"
                            className="primary"
                            disabled={saving || deleting || !isDirty || !canSubmit}
                          >
                            {saving ? "保存中…" : "保存"}
                          </button>
                          <button
                            type="button"
                            disabled={saving || deleting}
                            onClick={() => toggle(item.slug)}
                          >
                            {isDirty ? "取消" : "收起"}
                          </button>
                        </div>

                        <div className="skill-editor-actions-right">
                          {confirmDelete ? (
                            <>
                              <button
                                type="button"
                                className="danger-btn skill-delete-confirm"
                                disabled={saving || deleting}
                                onClick={() => handleDelete(item)}
                              >
                                {deleting ? "删除中…" : "确认删除"}
                              </button>
                              <button
                                type="button"
                                disabled={deleting}
                                onClick={() => setConfirmDelete(false)}
                              >
                                保留
                              </button>
                            </>
                          ) : (
                            <button
                              type="button"
                              className="danger-btn skill-delete-btn"
                              disabled={saving || deleting}
                              onClick={() => setConfirmDelete(true)}
                            >
                              <Trash2 aria-hidden="true" />
                              删除
                            </button>
                          )}
                        </div>
                      </div>
                    </form>
                  ) : (
                    <div className="skill-editor">
                      {inlineError && (
                        <p className="skill-inline-error" role="alert">
                          {inlineError}
                        </p>
                      )}
                      <div className="skill-editor-actions">
                        <button
                          type="button"
                          className="pill"
                          onClick={() => openSkill(item.slug)}
                        >
                          重试读取
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
