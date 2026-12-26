import { tr } from "../i18n/index.ts";
import type { ThinkingTheme } from "../lib/theme-runtime";
import { useEffect, useId, useState, type ReactNode } from "react";
import { ChevronDown, Loader2, Square } from "lucide-react";
import "./cat-thinking.css";

const scenes = [
  {
    name: "yarn",
    lines: ["正在玩毛线球…", "把乱掉的线头理顺中…", "滚着毛线球找线索…"],
    drawing: (
      <>
        <path d="M14 22c.9 3 4.1 4.1 7.4 2.7 4-1.7 4.1 2.6 7.3 1.3" />
        <g className="cat-thinking__yarn-ball">
          <circle className="cat-thinking__wash" cx="13" cy="14.5" r="8" />
          <path d="M7.1 9.1c3.9 1 8.5 5.1 10.7 11.8M10.1 7c4.1 1.5 8.5 6.2 10.5 10.7M5.2 13.4c2.5-.1 4.4.4 6.4 1.7m-5.8 2.5c2.5-.5 5.2-.4 8.1.8m.7-9.2 2.9-1.1m-.7 3.4 2.6-.9" />
        </g>
      </>
    ),
  },
  {
    name: "paw",
    lines: ["正在认真磨爪子…", "踩奶构思中…", "伸出小肉垫翻资料…"],
    drawing: (
      <g className="cat-thinking__paw-print">
        <path className="cat-thinking__wash" d="M9.3 20.9c.5-1.9 1.8-2.4 2.9-4.1 1.6-2.4 5-2.5 6.7-.1 1.1 1.6 2.9 2.4 3.7 4.1 1.5 3.5-1.1 5.4-4 4.5-1.7-.6-3.4-.6-5.2 0-2.6.9-5.1-1.1-4.1-4.4Z" />
        <ellipse className="cat-thinking__wash" cx="7.1" cy="13.7" rx="2.2" ry="2.9" transform="rotate(-26 7.1 13.7)" />
        <ellipse className="cat-thinking__wash" cx="12.4" cy="9.6" rx="2.2" ry="3" transform="rotate(-10 12.4 9.6)" />
        <ellipse className="cat-thinking__wash" cx="19" cy="9.4" rx="2.2" ry="3" transform="rotate(12 19 9.4)" />
        <ellipse className="cat-thinking__wash" cx="24.6" cy="13.1" rx="2.1" ry="2.9" transform="rotate(27 24.6 13.1)" />
      </g>
    ),
  },
  {
    name: "fish",
    lines: ["叼着小鱼干去打听…", "顺着网线摸鱼找资料…", "闻着小鱼干香味检索中…"],
    drawing: (
      <g className="cat-thinking__fish-body">
        <path className="cat-thinking__wash" d="M20.9 14.1c-4.6-5.6-12.8-5.1-17.2 2.1 5 6.2 13.1 6.9 17.5 1.7l6 3.2c-.4-2-1-3.6-.9-5 .1-1.7.5-3.4 1.2-5l-6.6 3Z" />
        <path d="M11.5 11.2c2.1 2.9 2.4 6.6.3 9.9m4.3-6.1 1.5 1.3-1.5 1.4" />
        <circle cx="8.6" cy="15.5" r=".8" fill="currentColor" stroke="none" />
      </g>
    ),
  },
  {
    name: "ears",
    lines: ["竖起耳朵搜寻线索…", "正在翻找靠谱答案…", "灵敏捕捉关键信息中…"],
    drawing: (
      <>
        <path className="cat-thinking__ear-signal" d="M3 14c-.7-2-.6-4 .4-5.7m24.9 5.5c.7-2 .5-4-.5-5.6" />
        <g className="cat-thinking__ear-tips">
          <path className="cat-thinking__wash" d="M6 22c-.5-4 .1-9.6 1.5-14.2 2.8.9 4.8 4.3 5.9 7.6a12 12 0 0 1 5.3-.1c1.1-3.6 3.2-6.7 6-7.8 1.4 4.7 1.8 10.1 1.3 14.5" />
          <path d="M8.8 17 9 12.8l2.4 3.4m11.9.7-.3-4.2-2.4 3.4" />
        </g>
        <path d="M6 22c4.9-2.5 14.7-2.8 20 0" />
      </>
    ),
  },
  {
    name: "tail",
    lines: ["晃着尾巴整理回复…", "快写好啦，稍等喵…", "理顺思路准备汇报…"],
    drawing: (
      <>
        <path className="cat-thinking__tail-stroke cat-thinking__wash" d="M10.2 25.6c-1.2-4 1.1-7.2 4.3-9.4 3.3-2.3 7.6-2.5 7.4-6.1-.1-1.9-2-2.5-3.8-1.9-1.5.6-2.6-.9-2-2.2 1-2 5.4-2.1 7.6.2 2.5 2.4 2.4 6.5-.1 9.4-2.1 2.4-6.5 2.9-8.5 5.1-1.1 1.2-1.3 2.8-.9 4.6Z" />
        <path d="M6 26.3c3.4-1 7.8-1.1 11.5-.5" />
      </>
    ),
  },
  {
    name: "box",
    lines: ["钻进纸箱翻翻看…", "正在把零散线索拼起来…", "在百宝箱里翻找答案…"],
    drawing: (
      <>
        <path d="m5.3 17-2.5-4.1 9.4-2.5m14.5 6.6 2.5-4.1-9.4-2.5" />
        <g className="cat-thinking__box-head">
          <path className="cat-thinking__cat-face" d="M9.2 17.8c-.6-2.2-.3-5.9.5-8.6 1.9.5 3.7 2.3 4.5 3.4a8 8 0 0 1 3.7-.1c1.2-1.6 2.7-2.9 4.3-3.4.8 2.8 1.2 6.4.5 8.6Z" />
          <path d="M12.8 15.6h.1m6.2 0h.1m-3.4 1h.4" />
        </g>
        <path className="cat-thinking__box-front" d="M5.3 17h21.4l-1.5 9H6.8Z" />
        <path d="M15 17v3.6h3.5V17" />
      </>
    ),
  },
] as const;

type Scene = (typeof scenes)[number];

function pickScene(groupRoll: number, lineRoll: number, previous: Scene) {
  const choices = scenes.filter((scene) => scene !== previous);
  const scene = choices[Math.floor(groupRoll * choices.length)];
  return { scene, line: scene.lines[Math.floor(lineRoll * scene.lines.length)] };
}

function TurnElapsed({ since }: { since: string }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.floor((now - Date.parse(since)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  const minutes = String(Math.floor(seconds / 60)).padStart(2, "0");
  return <span className="cat-thinking__elapsed" aria-hidden="true" title={tr("本轮已用时间")}>
    {minutes}:{String(seconds % 60).padStart(2, "0")}
  </span>;
}

export function CatThinking({ liveStatus, since, children, stop, stopping, theme }: {
  liveStatus?: string; since?: string; children?: ReactNode; stop?: () => void; stopping?: boolean; theme?: ThinkingTheme;
}) {
  const [{ scene, line, roll = 0 }, setCurrent] = useState<{ scene: Scene; line: Scene["lines"][number]; roll?: number }>({
    scene: scenes[0], line: scenes[0].lines[2],
  });
  const [expanded, setExpanded] = useState(false);
  const detailId = useId();
  const hasStatus = Boolean(liveStatus?.trim() || children);
  const themedLine = theme?.lines[Math.floor(roll * theme.lines.length)];
  const captionText = liveStatus === "正在联网检索…" ? tr("正在联网检索…") : themedLine ?? tr(line);

  useEffect(() => {
    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    const tick = () => {
      const groupRoll = Math.random();
      const lineRoll = Math.random();
      setCurrent(({ scene: previous }) => ({ ...pickScene(groupRoll, lineRoll, previous), roll: lineRoll }));
    };
    let timer: number | undefined;
    function sync() {
      if (timer !== undefined) window.clearInterval(timer);
      timer = media.matches ? undefined : window.setInterval(tick, 4500);
    }
    sync();
    media.addEventListener("change", sync);
    return () => {
      media.removeEventListener("change", sync);
      if (timer !== undefined) window.clearInterval(timer);
    };
  }, []);

  const caption = (
    <span className="cat-thinking__caption" key={scene.name}>
      {theme?.preset !== "minimal" && <svg className="cat-thinking__icon" data-cat-scene={scene.name} viewBox="0 0 32 32" aria-hidden="true">
        {scene.drawing}
      </svg>}
      <span>{captionText}</span>
    </span>
  );

  return (
    <div className="cat-thinking" data-neko-part="thinking">
      {hasStatus ? (
        <button
          className="cat-thinking__row cat-thinking__toggle"
          type="button"
          aria-label={tr("{0} {1}技术步骤", captionText, expanded ? tr("收起") : tr("查看"))}
          aria-expanded={expanded}
          aria-controls={detailId}
          onClick={() => setExpanded((open) => !open)}
        >
          {caption}
          <ChevronDown className="cat-thinking__chevron" aria-hidden="true" />
        </button>
      ) : (
        <div className="cat-thinking__row">{caption}</div>
      )}
      <div className="cat-thinking__actions">
        {since && <TurnElapsed since={since} />}
        {stop && <button type="button" className="stop-reply-btn" aria-label={tr("停止回复")}
          title={stopping ? tr("正在停止…") : tr("停止回复")} aria-busy={stopping} disabled={stopping} onClick={stop}>
          {stopping ? <Loader2 className="spin" aria-hidden="true" /> : <Square fill="currentColor" aria-hidden="true" />}
        </button>}
      </div>
      {hasStatus && (
        <div className="tide-fold" inert={!expanded} id={detailId}>
          <div><div className="cat-thinking__detail">
            {children}
            {liveStatus && <code>{liveStatus}</code>}
          </div></div>
        </div>
      )}
    </div>
  );
}
