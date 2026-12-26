import { watchInstruction } from "../i18n/presets.ts";
import { tr, getLocale } from "../i18n/index.ts";
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Bell, ChevronDown, Eye, Loader2, MessageCircle, Plus, RefreshCw, SlidersHorizontal, Sunrise, Trash2 } from "lucide-react";
import {
  safeWebLink, WATCH_POLICIES, watchDays, watchDraft, watchFrequency, watchOutcome, watchPayload, watchRequestError,
  type WatchDraft, type WatchJob, type WatchRun,
} from "../lib/watch-schedules";
import "./watch-delivery.css";

type Props = {
  jobs: WatchJob[];
  loading: boolean;
  loadFailed: boolean;
  disabled: boolean;
  refresh: () => void;
  save: (payload: ReturnType<typeof watchPayload>, id?: number) => Promise<void>;
  run: (id: number) => Promise<string>;
  toggle: (id: number, enabled: boolean) => Promise<void>;
  remove: (id: number) => Promise<void>;
  history: (id: number, signal: AbortSignal) => Promise<WatchRun[]>;
};

const times = () => new Intl.DateTimeFormat(getLocale(), { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const policies = [...WATCH_POLICIES, { value: "silent_log", get label() { return tr("只留检查记录"); }, get description() { return tr("不发推送，也不出现在聊天或早报里。"); } }] as const;
const policyIcons = [Bell, MessageCircle, Sunrise, Eye];
const frequencyOptions = [
  { value: "30", get label() { return tr("每 30 分钟"); } }, { value: "120", get label() { return tr("每 2 小时"); } },
  { value: "360", get label() { return tr("每 6 小时"); } }, { value: "daily", get label() { return tr("每天定时"); } },
  { value: "weekly", get label() { return tr("每周定时"); } }, { value: "custom", get label() { return tr("自定义间隔"); } },
];
const gateOptions = [
  { value: "web_hash", get label() { return tr("看整页文字"); } },
  { value: "web_selector", get label() { return tr("只看网页的某一块"); } },
  { value: "json_field", get label() { return tr("只看数据里的某一项"); } },
];

function formatTime(value: string | null | undefined) {
  return value && Number.isFinite(Date.parse(value)) ? times().format(new Date(value)) : "";
}

function WatchEditor({ job, disabled, save, cancel }: {
  job?: WatchJob;
  disabled: boolean;
  save: (payload: ReturnType<typeof watchPayload>) => Promise<void>;
  cancel: () => void;
}) {
  const [draft, setDraft] = useState(() => watchDraft(job));
  const [edited, setEdited] = useState(false);
  const instruction = edited ? draft.instruction : watchInstruction(job?.watch.instruction);
  const [custom, setCustom] = useState(!["30", "120", "360"].includes(draft.minutes));
  const [error, setError] = useState("");
  const patch = (changes: Partial<WatchDraft>) => {
    setDraft(current => ({ ...current, ...changes }));
    setError("");
  };
  const name = useRef<HTMLInputElement>(null);
  useEffect(() => { name.current?.focus({ preventScroll: true }); }, []);
  const frequency = draft.mode !== "interval" ? draft.mode : custom ? "custom" : draft.minutes;
  const localCheck = draft.gate === "approved_probe";
  const modelCheck = draft.gate === "llm_only";
  const days = <div className="watch-day-picks">
    {watchDays().map((day, index) => <label className="watch-choice" key={day}>
      <input type="checkbox" checked={draft.weekdays.includes(index)} onChange={event => patch({
        weekdays: event.target.checked ? [...draft.weekdays, index].sort() : draft.weekdays.filter(value => value !== index),
      })} />{day}
    </label>)}
  </div>;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (disabled) return;
    setError("");
    let payload: ReturnType<typeof watchPayload>;
    try {
      payload = watchPayload({ ...draft, instruction }, job);
    } catch (error) {
      setError((error as Error).message);
      return;
    }
    try {
      await save(payload);
    } catch (error) {
      setError(watchRequestError(error, "save"));
    }
  }
  return <form className="card watch-editor" noValidate onSubmit={event => void submit(event)}>
    <strong className="watch-heading"><Eye aria-hidden="true" />{job ? tr("编辑盯梢") : tr("新建定时盯梢")}</strong>
    <fieldset className="watch-fields" disabled={disabled}>
      <div className="watch-field-group">
        <b>{tr("想盯什么？")}</b>
        <label>{tr("盯梢名称")}<input ref={name} value={draft.name} required maxLength={60}
          placeholder={tr("例如：图书馆新书到馆")} onChange={event => patch({ name: event.target.value })} /></label>
        {!localCheck && <label>{tr("网页链接")}{modelCheck && tr("（可选）")}<input type="url" inputMode="url" value={draft.url} required={!modelCheck}
          maxLength={4096} placeholder="https://…" onChange={event => patch({ url: event.target.value })} /></label>}
        <label>{tr("什么变化值得提醒？")}<textarea rows={2} value={instruction} required maxLength={1000}
          placeholder={tr("例如：只告诉我哪些新书到了，不用提醒网页排版变化。")}
          onChange={event => { setEdited(true); patch({ instruction: event.target.value }); }} /></label>
        {!job && <p>{tr("这里可以盯公开网页。还没想好链接？也可以先在聊天里告诉 Neko 想盯什么。")}</p>}
      </div>
      <fieldset className="watch-choices">
        <legend>{tr("多久看一次？")}</legend>
        <div className="watch-frequency-picks">
          {frequencyOptions.map(({ value, label }) => <label className="watch-choice" key={value}>
            <input type="radio" name="watch-frequency" checked={frequency === value} onChange={() => {
              if (value === "daily" || value === "weekly") patch({ mode: value,
                ...(value === "weekly" && !draft.weekdays.length ? { weekdays: [0] } : {}),
                ...(value === "daily" && draft.mode === "weekly" ? { weekdays: [] } : {}),
              });
              else {
                setCustom(value === "custom");
                patch({ mode: "interval", ...(value === "custom" ? {} : { minutes: value }),
                  ...(draft.mode === "weekly" ? { weekdays: [] } : {}),
                });
              }
            }} />{label}
          </label>)}
        </div>
        {frequency === "custom" && <label>{tr("每隔多少分钟检查")}<input type="number" min={15} max={1440} required
          value={draft.minutes} onChange={event => patch({ minutes: event.target.value })} /></label>}
        {draft.mode === "weekly" && days}
        {draft.mode !== "interval" && <label>{tr("几点检查")}<input type="time" value={draft.time} required
          onChange={event => patch({ time: event.target.value })} /></label>}
        <p>{tr("检查时间以 Neko 所在设备为准。")}</p>
      </fieldset>
      <fieldset className="watch-choices">
        <legend>{tr("有变化怎么提醒？")}</legend>
        <div className="watch-policy-picks">
          {policies.slice(0, draft.policy === "silent_log" || job?.watch.notify_policy === "silent_log" ? 4 : 3)
            .map(({ value, label, description }, index) => {
              const Icon = policyIcons[index];
              return <label className="watch-choice watch-choice-row" key={value}>
                <input type="radio" name="watch-policy" checked={draft.policy === value} onChange={() => patch({ policy: value })} />
                <span><b><Icon aria-hidden="true" />{label}</b><small>{description}</small></span>
              </label>;
            })}
        </div>
      </fieldset>
      <details className="watch-disclosure">
        <summary><SlidersHorizontal aria-hidden="true" />{tr("更多选项")} <ChevronDown aria-hidden="true" /></summary>
        <div className="watch-field-group">
          {localCheck ? <p>{tr("这项盯梢检查已在本机允许使用的程序。检查对象在本机设置。")}</p>
            : <>
              <label>{tr("检查范围")}<select value={draft.gate} onChange={event => patch({ gate: event.target.value as WatchDraft["gate"] })}>
                {job?.watch.gate_type === "llm_only" && <option value="llm_only">{tr("每次都请 AI 判断")}</option>}
                {gateOptions.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
              </select></label>
              {draft.gate === "web_selector" && <label>{tr("网页区域")}<input value={draft.selector}
                maxLength={256} onChange={event => patch({ selector: event.target.value })} />
                <small>{tr("可以只看库存或价格区域，避免广告变动触发检查。")}</small></label>}
              {draft.gate === "json_field" && <label>{tr("数据的位置")}<input value={draft.path}
                maxLength={256} onChange={event => patch({ path: event.target.value })} />
                <small>{job?.watch.gate_config.match_op ? tr("原有的数值比较条件会保留。") : tr("留空会检查整份数据。")}</small></label>}
            </>}
          {draft.mode !== "weekly" && <fieldset className="watch-choices">
            <legend>{tr("只挑某几天检查（不选就是每天）")}</legend>{days}
          </fieldset>}
          <label className="watch-check"><input type="checkbox" checked={draft.windowEnabled}
            onChange={event => patch({ windowEnabled: event.target.checked })} />{tr("只在指定时段检查")}</label>
          {draft.windowEnabled && <div className="watch-time-pair">
            <label>{tr("检查开始")}<input type="time" value={draft.start} onChange={event => patch({ start: event.target.value })} /></label>
            <label>{tr("检查结束")}<input type="time" value={draft.end} onChange={event => patch({ end: event.target.value })} /></label>
          </div>}
          <label>{tr("每天最多请 AI 判断几次")}<input type="number" min={1} max={24} required value={draft.aiLimit}
            onChange={event => patch({ aiLimit: event.target.value })} /></label>
          {!modelCheck && <label className="watch-check"><input type="checkbox" checked={draft.notifyOnInit}
            onChange={event => patch({ notifyOnInit: event.target.checked })} />{tr("第一次检查也可以提醒")}</label>}
        </div>
      </details>
    </fieldset>
    <p>{modelCheck ? tr("每次检查都要用 AI。")
      : draft.notifyOnInit ? tr("第一次检查也会判断是否值得提醒。")
      : tr("第一次先记下当前内容，之后有值得提醒的变化才会通知你。")}</p>
    <div className="watch-actions">
      <button type="submit" className="primary" disabled={disabled}>{disabled ? tr("保存中…") : job ? tr("保存盯梢") : tr("开始盯梢")}</button>
      <button type="button" disabled={disabled} onClick={cancel}>{tr("取消")}</button>
    </div>
    {error && <p className="watch-error" role="alert">{error}</p>}
  </form>;
}

function WatchHistory({ id, history }: Pick<Props, "history"> & { id: number }) {
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<WatchRun[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setRuns(undefined);
    setFailed(false);
    void history(id, controller.signal).then(rows => {
      if (!controller.signal.aborted) setRuns(rows.slice(0, 10));
    }, () => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [history, id, open]);
  return <details className="watch-disclosure" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{tr("检查记录")} <ChevronDown aria-hidden="true" /></summary>
    {failed ? <p role="alert">{tr("没能读到记录，请收起后再打开。")}</p> : !runs ? <p role="status">{tr("正在读取检查记录…")}</p>
      : !runs.length ? <p>{tr("还没有检查记录。")}</p>
      : <ol className="watch-history-list">{runs.map(run => <li key={run.id}>
        <time dateTime={run.started_at}>{formatTime(run.started_at)}</time>
        <b>{run.status === "running" ? tr("检查中") : watchOutcome(run.outcome || run.status).text}</b>
        {run.summary && <p>{run.summary}</p>}
      </li>)}</ol>}
  </details>;
}

export function WatchSchedulePanel({ jobs, loading, loadFailed, disabled, refresh, save, run, toggle, remove, history }: Props) {
  const [editor, setEditor] = useState<number | "new">();
  const [notice, setNotice] = useState<{ id?: number; error?: string; text?: string }>({});
  const [pending, setPending] = useState<{ id?: number; action: "save" | "run" | "toggle" | "delete" }>();
  const inFlight = useRef(false);
  const editorId = useId();
  const busy = Boolean(pending) || disabled;
  useEffect(() => {
    if (typeof editor === "number" && !jobs.some(job => job.id === editor)) setEditor(undefined);
  }, [editor, jobs]);

  function endEdit() {
    setEditor(undefined);
    requestAnimationFrame(() => document.getElementById(`${editorId}-${editor}`)?.focus());
  }
  async function submit(payload: ReturnType<typeof watchPayload>) {
    if (inFlight.current) return;
    const id = typeof editor === "number" ? editor : undefined;
    inFlight.current = true;
    setPending({ action: "save", id });
    setNotice({});
    try {
      await save(payload, id);
      endEdit();
      setNotice({ id, text: id == null ? tr("盯梢已创建。") : tr("盯梢已保存。") });
    } finally {
      inFlight.current = false;
      setPending(undefined);
    }
  }
  async function actOn(job: WatchJob, action: "run" | "toggle" | "delete") {
    if (inFlight.current) return;
    if (action === "delete" && !window.confirm(tr("删除盯梢「{0}」？之后将不再检查。", job.watch.name))) return;
    inFlight.current = true;
    setPending({ id: job.id, action });
    setNotice({});
    try {
      if (action === "run") setNotice({ id: job.id, text: tr("刚刚检查：{0}", watchOutcome(await run(job.id)).text) });
      else if (action === "toggle") {
        await toggle(job.id, !job.enabled);
        setNotice({ id: job.id, text: job.enabled ? tr("盯梢已暂停。") : tr("盯梢已恢复。") });
      } else {
        await remove(job.id);
        setEditor(undefined);
        setNotice({ text: tr("盯梢已删除。") });
        requestAnimationFrame(() => document.getElementById(`${editorId}-new`)?.focus());
      }
    } catch (error) {
      setNotice({ id: job.id, error: watchRequestError(error, action) });
    } finally {
      inFlight.current = false;
      setPending(undefined);
    }
  }
  return <div className="watch-panel">
    <div className="watch-panel-intro">
      <h3>{tr("定时盯梢")}</h3>
      <p>{tr("Neko 会按时帮你看一眼，只在有值得关注的变化时提醒。")}</p>
      <div className="watch-actions">
        {editor == null && <button id={`${editorId}-new`} type="button" className="primary" disabled={busy || loading}
          onClick={() => setEditor("new")}>
          <Plus aria-hidden="true" />{tr("新建盯梢")}</button>}
        <button type="button" onClick={refresh} disabled={busy || loading}><RefreshCw aria-hidden="true" />{tr("刷新状态")}</button>
      </div>
    </div>
    {notice.id == null && notice.text && <p role="status">{notice.text}</p>}
    {editor === "new" && <WatchEditor key="new" disabled={busy} save={submit} cancel={endEdit} />}
    {loadFailed && <p className="watch-error" role="alert">{tr("没能读取最新状态，请刷新重试。")}</p>}
    {loading && <p role="status">{tr("正在读取盯梢…")}</p>}
    {!loading && !loadFailed && !jobs.length && editor !== "new" && <div className="card watch-empty">{tr("还没有定时盯梢。可以先从一个常看的网页开始。")}</div>}
    {!!jobs.length && <div className="watch-list">
      <h3>{tr("我的盯梢")} <small>{jobs.filter(job => job.enabled).length} {tr("项开启")}</small></h3>
      <p>{tr("「立即查一次」会真的检查；发现变化时，仍按设置提醒。")}</p>
      {jobs.map(job => {
        const { name, gate_config, instruction, notify_policy, next_run_at, cooldown_until } = job.watch;
        if (editor === job.id) return <WatchEditor key={job.id} job={job} disabled={busy} save={submit} cancel={endEdit} />;
        const last = formatTime(job.last_run);
        const next = formatTime(next_run_at);
        const link = safeWebLink(gate_config.url);
        const running = pending?.id === job.id && pending.action === "run";
        const removing = pending?.id === job.id && pending.action === "delete";
        const outcome = watchOutcome(job.result);
        const coolingDown = !!cooldown_until && Date.parse(cooldown_until) > Date.now();
        return <article key={job.id} className="card watch-item">
          <div className="watch-item-heading"><strong>{name}</strong><span className="watch-status" data-state={job.enabled ? "on" : "off"}>
            {running ? tr("检查中") : job.enabled ? tr("已开启") : tr("已暂停")}</span></div>
          <p>{watchInstruction(instruction)}</p>
          {link && <a className="watch-source" href={link} target="_blank" rel="noreferrer" title={link} aria-label={tr("打开原网页：{0}", new URL(link).host)}>{new URL(link).host}</a>}
          <p>{watchFrequency(job)} · {policies.find(policy => policy.value === (notify_policy === "push_now" ? "auto" : notify_policy))?.label ?? tr("按设置提醒")}</p>
          <p className="watch-last-result" data-tone={outcome.tone}>{last && tr("上次 {0} · ", last)}{outcome.text}</p>
          {job.enabled && next && <p>{coolingDown ? tr("连续检查失败，下次重试") : tr("下次检查")} · {next}</p>}
          <div className="watch-actions">
            <button type="button" className="pill" disabled={!job.enabled || busy || editor != null} aria-busy={running || undefined}
              onClick={() => void actOn(job, "run")}>
              {running ? <Loader2 className="spin" aria-hidden="true" /> : <RefreshCw aria-hidden="true" />}
              {running ? tr("检查中…") : tr("立即查一次")}</button>
            <button id={`${editorId}-${job.id}`} type="button" disabled={busy || editor != null}
              onClick={() => setEditor(job.id)}>{tr("编辑")}</button>
            <button type="button" disabled={busy || editor != null} onClick={() => void actOn(job, "toggle")}>{job.enabled ? tr("暂停") : tr("恢复")}</button>
            <button type="button" className="danger-btn" aria-label={tr("删除盯梢：{0}", name)} disabled={busy || editor != null}
              aria-busy={removing || undefined} onClick={() => void actOn(job, "delete")}>
              <Trash2 aria-hidden="true" />{removing ? tr("删除中…") : tr("删除")}</button>
          </div>
          {notice.id === job.id && (notice.error ? <p className="watch-error" role="alert">{notice.error}</p>
            : notice.text && <p role="status">{notice.text}</p>)}
          <WatchHistory id={job.id} history={history} key={`${job.last_run}:${job.result}`} />
        </article>;
      })}
    </div>}
  </div>;
}
