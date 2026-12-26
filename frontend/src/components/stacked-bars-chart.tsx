import { getLocale, tr } from "../i18n/index.ts";
import { ChevronLeft, ChevronRight, Hand, X } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { StackedBarsData, StackedBarsItem } from "../lib/chat-types";
import {
  STACKED_BAR_MIN_TARGET_WIDTH, stackedBarAverage, stackedBarDay, stackedBarPage, stackedBarParts, stackedBarScale, stackedBarTone,
} from "../lib/stacked-bars.ts";
import "./stacked-bars-chart.css";

const numbers = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
const smallNumbers = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 2 });
const signedNumbers = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2, signDisplay: "exceptZero" });
const compactNumbers = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 });

type ChartPart = ReturnType<typeof stackedBarParts>[number];
type Format = (value: number) => string;

function Swatch({ tone }: { tone: ChartPart["tone"] }) {
  return <span aria-hidden="true" className="sbc-swatch" data-tone={tone} />;
}

function ChartControl({ label, children, disabled, onClick }: {
  label: string;
  children: ReactNode;
  disabled?: boolean;
  onClick: () => void;
}) {
  return <button className="sbc-control" type="button" aria-label={label} title={label}
    aria-disabled={disabled || undefined} onClick={() => !disabled && onClick()}>
    <span aria-hidden="true">{children}</span>
  </button>;
}

function ChartDetail({ id, item, parts, total, format, delta, first, last, switchBy, close }: {
  id: string;
  item: StackedBarsItem;
  parts: ChartPart[];
  total: string;
  format: Format;
  delta?: string;
  first: boolean;
  last: boolean;
  switchBy: (offset: number) => void;
  close: () => void;
}) {
  const sum = parts.reduce((acc, part) => acc + part.value, 0);
  const day = stackedBarDay(item);
  return <section className="sbc-detail" id={id} aria-labelledby={`${id}-title`}>
    <header className="sbc-detail-head">
      <div className="sbc-detail-heading" id={`${id}-title`} aria-live="polite">
        {item.date && <b><time dateTime={item.date} title={item.date}>
          {day.monthDay} {day.weekday && tr("周{0}", day.weekday)}
        </time></b>}
        {item.label && <b>{item.label}</b>}
        <strong>{total}</strong>
        {delta !== undefined && <span className="sbc-delta">{tr("较目标")} {delta}</span>}
        {item.badge && <span className="sbc-badge" data-status={item.badge.tone}>{item.badge.label}</span>}
      </div>
      <div className="sbc-controls">
        <ChartControl label={tr("上一列")} disabled={first} onClick={() => switchBy(-1)}><ChevronLeft /></ChartControl>
        <ChartControl label={tr("下一列")} disabled={last} onClick={() => switchBy(1)}><ChevronRight /></ChartControl>
        <ChartControl label={tr("关闭详情")} onClick={close}><X /></ChartControl>
      </div>
    </header>
    {item.detail?.summary && <p className="sbc-summary">{item.detail.summary}</p>}
    {!!item.detail?.meta?.length && <ul className="sbc-meta">
      {item.detail.meta.map((entry, index) => <li key={index}>
        {typeof entry === "string" ? entry : <>{entry.label} <b>{entry.value}</b></>}
      </li>)}
    </ul>}
    {sum > 0 && <div className="sbc-mini-stack" aria-hidden="true">
      {parts.filter(part => part.value > 0).map(part => <span key={part.key} data-tone={part.tone}
        style={{ width: `${part.value / sum * 100}%` }} />)}
    </div>}
    {!!parts.length && <ul className="sbc-breakdown">
      {parts.map(part => {
        const override = item.detail?.breakdown?.find(entry => entry.key === part.key);
        return <li key={part.key}>
          <div><span><Swatch tone={part.tone} />{part.label}</span>
            <b>{override?.share_display ?? percent.format(sum ? part.value / sum : 0)}</b></div>
          <strong>{override?.value_display ?? format(part.value)}</strong>
          {override?.note && <small>{override.note}</small>}
        </li>;
      })}
    </ul>}
  </section>;
}

export function StackedBarsChart({ chart, variant }: { chart: StackedBarsData; variant: "briefing" | "dashboard" }) {
  const id = useId();
  const plot = useRef<HTMLDivElement>(null);
  const columnButtons = useRef(new Map<number, HTMLButtonElement>());
  const [capacity, setCapacity] = useState(1);
  const [anchor, setAnchor] = useState<number>();
  const [selection, setSelection] = useState<{ item: StackedBarsItem; index: number }>();
  const [visibilityOverride, setVisibilityOverride] = useState<{ config: string; visible: boolean }>();

  useLayoutEffect(() => {
    const node = plot.current;
    if (!node) return;
    function resize(width: number) {
      // Real button width, not the viewport: briefings can sit in a narrow desktop column.
      setCapacity(Math.max(1, Math.floor(width / STACKED_BAR_MIN_TARGET_WIDTH)));
    }
    resize(node.getBoundingClientRect().width);
    const observer = new ResizeObserver(([entry]) => resize(entry.contentRect.width));
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  const { items, target, unit = "", interactive = true, toggle_optional_series: toggle } = chart;
  const selected = interactive && selection && items[selection.index] === selection.item ? selection.index : undefined;
  const toggleConfig = toggle && `${toggle.key}:${toggle.default_visible}`;
  const optionalVisible = visibilityOverride && visibilityOverride.config === toggleConfig
    ? visibilityOverride.visible : toggle?.default_visible;
  const hiddenKey = optionalVisible === false ? toggle?.key : undefined;
  const average = stackedBarAverage(chart);
  const partsByItem = items.map(item => stackedBarParts(chart, item, hiddenKey));
  const peak = Math.max(0, target?.value ?? 0, average?.value ?? 0, ...items.map(item =>
    Math.max(item.total, stackedBarParts(chart, item).reduce((sum, part) => sum + part.value, 0))));
  const { max, ticks } = stackedBarScale(peak);
  const y = (value: number) => `${100 - value / max * 100}%`;
  const refsAreClose = target && average && Math.abs(target.value - average.value) / max < .17;
  const targetLabel = target?.label || tr("目标");
  const averageLabel = average?.label || tr("均值");
  const { start, end } = stackedBarPage(items.length, capacity, selected ?? anchor ?? items.length - 1);
  const page = items.slice(start, end);
  const format = (value: number) => `${value > 0 && value < .01 ? smallNumbers.format(value) : numbers.format(value)}${unit}`;
  const short = (value: number) => value >= 100 || (value > 0 && value < .01)
    ? (value >= 100 ? compactNumbers.format(value) : value.toExponential(0)) : numbers.format(value);
  const axisUnit = unit.length <= 2 ? unit : "";
  const detailId = `${id}-detail`;

  function choose(index: number) {
    setAnchor(index);
    setSelection({ item: items[index], index });
  }

  function close(restoreFocus = false) {
    setSelection(undefined);
    if (restoreFocus && selected !== undefined) columnButtons.current.get(selected)?.focus({ preventScroll: true });
  }

  return <figure className="stacked-bars" data-variant={variant} aria-labelledby={`${id}-label`}
    onKeyDown={event => {
      if (event.key === "Escape" && selected !== undefined) {
        event.stopPropagation();
        event.preventDefault();
        close(true);
      }
    }}>
    <figcaption className="sbc-caption">
      <strong id={`${id}-label`}>{chart.label || tr("分段趋势")}</strong>
      <div className="sbc-references">
        {average && <span className="sbc-reference" data-reference="average">{averageLabel} <b>{format(average.value)}</b></span>}
        {target && <span className="sbc-reference" data-reference="target">{targetLabel} <b>{format(target.value)}</b></span>}
      </div>
    </figcaption>
    {chart.summary_line && <p className="sbc-summary">{chart.summary_line}</p>}
    <div className="sbc-legend-row">
      <ul className="sbc-legend">
        {chart.series.map(({ key, label, tone_slot }, index) => key !== hiddenKey && <li key={key}>
          <Swatch tone={stackedBarTone(tone_slot, index)} />{label}
        </li>)}
      </ul>
      {toggle && toggleConfig && <button type="button" className="sbc-toggle" aria-pressed={optionalVisible}
        onClick={() => setVisibilityOverride({ config: toggleConfig, visible: !optionalVisible })}>
        <span>{toggle.label}</span>
      </button>}
    </div>
    <div className="sbc-layout">
      <div className="sbc-axis" aria-hidden="true">
        {ticks.filter(tick => !target || Math.abs(tick - target.value) / max >= .15).map(tick =>
          <span key={tick} style={{ top: y(tick) }} title={format(tick)}>{short(tick)}{axisUnit}</span>)}
        {target && <span className="sbc-target-tick" style={{ top: y(target.value) }} title={format(target.value)}>
          {short(target.value)}{axisUnit}
        </span>}
      </div>
      <div className="sbc-plot" ref={plot}>
        <div className="sbc-guides" aria-hidden="true">
          {ticks.map(tick => <span key={tick} style={{ top: y(tick) }} />)}
          {average && <span data-reference="average" style={{ top: y(average.value) }} />}
          {target && <span data-reference="target" style={{ top: y(target.value) }} />}
        </div>
        <div className="sbc-columns" style={{ "--sbc-count": page.length } as CSSProperties}>
          {page.map((item, i) => {
            const index = start + i;
            const active = selected === index;
            const dimmed = selected !== undefined && !active;
            const date = stackedBarDay(item);
            const total = item.total_display || format(item.total);
            const parts = partsByItem[index].filter(part => part.value > 0);
            const height = parts.reduce((sum, part) => sum + part.value, 0);
            const content = <>
              <span className="sbc-bar-lane" aria-hidden="true">
                <span className="sbc-total" style={{ bottom: `${height / max * 100}%` }} title={total}>
                  {item.total_display || `${short(item.total)}${axisUnit}`}
                </span>
                <span className="sbc-stack" style={{ height: `${height / max * 100}%` }}>
                  {parts.map(part => <span key={part.key} className="sbc-fill" data-tone={part.tone}
                    style={{ height: `${part.value / height * 100}%` }} />)}
                </span>
              </span>
              <span className="sbc-date" aria-hidden="true">
                {item.date ? <time dateTime={item.date}>
                  <b>{getLocale() === "zh-CN" && date.weekday && <span className="sbc-date-prefix">{tr("周")}</span>}{date.weekday}</b>
                  <span><span className="sbc-date-prefix">{date.monthDay.slice(0, 3)}</span>{date.day}</span>
                </time> : <><b>{item.label}</b>{item.sublabel && <span>{item.sublabel}</span>}</>}
              </span>
            </>;
            const description = tr("{0}：{1}", date.title, total);
            const key = `${index}:${item.date ?? item.label}`;
            return interactive ? <button key={key} type="button" className="sbc-column"
              aria-label={description} aria-expanded={active} aria-controls={active ? detailId : undefined}
              title={description} data-dimmed={dimmed || undefined}
              ref={node => { if (node) columnButtons.current.set(index, node); else columnButtons.current.delete(index); }}
              onClick={() => active ? close() : choose(index)}>{content}</button>
              : <div key={key} className="sbc-column" role="img" aria-label={description} title={description}>{content}</div>;
          })}
        </div>
      </div>
      <div className="sbc-reference-rail" aria-hidden="true">
        {target && <span data-reference="target" title={targetLabel} style={{ top: y(target.value) }}>{targetLabel}</span>}
        {average && !refsAreClose && <span data-reference="average" style={{ top: y(average.value) }}>{short(average.value)} {tr("均")}</span>}
      </div>
    </div>
    {selected !== undefined ? <>
      <div className="sbc-layout sbc-pointer-grid" aria-hidden="true">
        <div><span style={{ left: `${(selected - start + .5) / page.length * 100}%` }} /></div>
      </div>
      <ChartDetail id={detailId} item={items[selected]} parts={partsByItem[selected]} format={format}
        total={items[selected].total_display || format(items[selected].total)}
        delta={target ? `${signedNumbers.format(items[selected].total - target.value)}${unit}` : undefined}
        first={selected === 0} last={selected === items.length - 1}
        switchBy={offset => choose(selected + offset)} close={() => close(true)} />
    </> : interactive && <p className="sbc-hint"><Hand aria-hidden="true" />{tr("轻触柱子或日期查看详情")}</p>}
    {items.length > capacity && <nav className="sbc-page" aria-label={tr("图表分页")}>
      <ChartControl label={tr("上一页数据")} disabled={start === 0} onClick={() => { close(); setAnchor(start - 1); }}><ChevronLeft /></ChartControl>
      <span aria-live="polite">{tr("第 {0}–{1} 列 / {2} 列", start + 1, end, items.length)}</span>
      <ChartControl label={tr("下一页数据")} disabled={end === items.length} onClick={() => { close(); setAnchor(end); }}><ChevronRight /></ChartControl>
    </nav>}
  </figure>;
}
