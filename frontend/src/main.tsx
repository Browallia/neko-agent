import { DecisionList, useDecisionList } from "./chat/DecisionList";
import { ContinuationSources, ScheduledContinuation } from "./chat/ContinuationSources";
import { aggregatePlans, drawerDeliveries, livePipelineCards, PlanChain } from "./chat/PlanChain";
import { spaceLabel } from "./i18n/format.ts";
import { SettingsSection, enabledText, revealSetting } from "./components/settings-section";
import { SystemHealth, useSystemHealth } from "./components/system-health";
import { RotationSettings } from "./components/rotation-settings";
import { LanguagePicker } from "./components/language-picker";
import { tr, getLocale, getLanguages, listenLanguages, setLanguages, subscribeLanguage, type LanguageSettings } from "./i18n/index.ts";
import { AppearancePicker } from "./components/appearance-picker";
import { BaselineBanner } from "./components/baseline-banner";
import { useAppearance, usePluginAppearance } from "./hooks/use-appearance";
import { currentResolvedTheme } from "./lib/theme";
import { createLocalThemeAssetClient } from "./lib/local-theme-assets";
import { resolveBuiltInThemeAsset, resolveThemeAsset, subscribeThemeAssets, themeAssetRevision } from "./lib/theme-assets";
import { AttentionCards } from "./components/attention-cards";
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { createRoot } from "react-dom/client";
import {
  Workflow,
  BookOpen,
  ArrowUpRight,
  LayoutDashboard,
  MessageCircleHeart,
  MoonStar,
  PanelLeftClose,
  History,
  Archive,
  Clock3,
  RefreshCw,
  Search,
  Check,
  CheckCircle2,
  CheckSquare,
  ChevronRight,
  AlertCircle,
  Folders,
  Square as SquareIcon,
  Sparkles,
  Plus,
  Copy,
  BookmarkPlus,
  ArchiveRestore,
  Feather,
  Cloud,
  Laptop,
  ChevronDown,
  ArrowDown,
  X,
  Loader2,
  Trash2,
  Terminal,
  Send,
  Settings,
  SlidersHorizontal,
  Stethoscope,
  UserRound,
} from "lucide-react";
import "./styles/style.css";
import "./styles/theme-plugins.css";
import { PluginWorkbench } from "./plugin-views/registry";
import { CHAT_TEXT_LIMIT, offerPluginCompose, ownWorkbenchHash, resolvePluginCompose, withPluginQuote,
  type ComposeChoice, type PluginDraft } from "./plugin-views/workbench-context";
import type { WorkbenchActions } from "./plugin-views/host-bridge";
import type { ActOnLooseEnd, LooseEndResult } from "./lib/batch-d";
import { ChatComposer } from "./components/chat-composer";
import { useComposerPermissions } from "./hooks/use-composer-permissions";
import { QuickSearchDialog } from "./components/quick-search-dialog";
import { SearchDetailDialog, type SearchDetail } from "./components/search-detail-dialog";
import { DoctorPanel, type DoctorArea } from "./components/doctor-panel";
import { MentionLabels } from "./components/reference-labels";
import { VoiceSettings } from "./components/voice-settings";
import { isMention, MENTION_LIMIT, mentionKey, type MentionRef, type QuickItem, type QuickScope } from "./lib/batch-a";
import "./styles/batch-a.css";
import { PluginNav, PluginsView, usePluginCatalog, WorkspaceNav, type PluginHubNavigation } from "./components/plugins";
import { initialView, useAppHistory } from "./hooks/use-plugin-history";
import { parseWikiHash, wikiHash, type WikiRoute } from "./lib/wiki/wiki-route";
import { PendingInboxTrigger } from "./components/pending-inbox-trigger";
import { PendingInboxDrawer } from "./components/pending-inbox-drawer";
import { usePendingInbox } from "./hooks/use-pending-inbox";
import { conflictReceipt, decisionIdentity, type DecisionGuard, type PendingItem } from "./lib/pending-inbox";
import {
  agentAuthHeaders, clearAgentToken, DevicePairError, nekoClientId, readAgentToken, redeemDevicePairCode, saveAgentToken,
  submitLoginCredential,
  takePairCode, throwIfAgentAuthFailed,
} from "./lib/agent-token";
import { DevicesDialog, SidebarDevicesButton } from "./components/devices-dialog";
import { todoReminderLabel } from "./lib/todo-reminders";
import { installAppViewport } from "./lib/app-viewport";
import { installMobileSidebarSwipe } from "./lib/mobile-sidebar-swipe";
import { installChatScroll } from "./lib/chat-scroll";
import { createPwaInstall } from "./lib/pwa-install";
import { continuationTakeovers, decisionForTurn, dismissDecision, type DismissMode } from "./lib/decision-ui";
import { ImageLightbox } from "./components/image-lightbox";
import { ReplyMediaGallery } from "./components/reply-media-gallery";
import { clearMediaCache, type PreviewImage } from "./lib/media-cache";
import { MessageAttachments } from "./components/chat-attachment";
import { QuoteBlock, QuoteButton, ToolChips, ToolSteps } from "./components/chat-blocks";
import { CatThinking } from "./components/cat-thinking";
import { dismissDialog, DialogClose, ModalDialog, SheetHandle } from "./components/modal-dialog";
import { PwaInstallButton } from "./components/pwa-install-button";
import { SpaceIcon, SpaceIconPicker } from "./components/space-icon-picker";
import { useEvents, type AppEvent } from "./hooks/use-events";
import type { ChatSubmission, MessageAttachment, Quote, Turn , BriefingPluginSection, PluginViewCardData} from "./lib/chat-types";
import { useChatEvents } from "./chat/useChatEvents";
import { guardFor, guardKey } from "./lib/proposal-ui";
import { reconcile, applyChatEvent, chatCursorAfter, hasUserBubbleContent, mergeHistoryTurns, showsReply, snapshotCursor, snapshotTurns, upsertChatTurn, type ChatCursor, type ChatPage } from "./lib/chat-timeline";
import { appendAttachments, postChat, prepareImage } from "./lib/chat-input";
import { RuntimeUsage } from "./components/runtime-usage";
import { useConnections } from "./components/connections";
import {
  BriefingDetails,
  Library,
  Quick,
  SpaceManagement,
  TurnToolbar,
  type Space,
  type SpaceSuggestion,
  type Destination,
  type Visit,
  type Card,
} from "./components/library";
import {
  SkillsManager,
  type SkillDetail,
  type SkillPayload,
  type SkillSummary,
} from "./components/skills";
import { Gauges, type Quotas } from "./components/insights";
import { useDreamReportJump } from "./hooks/use-dream-report-jump";
import { DreamReportView } from "./components/dream-report";
import { MorningBriefingCard } from "./components/morning-briefing-card";
import { BriefingHistoryPanel } from "./components/briefing-history-panel";
import { PluginViewCard, type ViewRenderFetcher } from "./components/plugin-view-card";
import { ChatStatusBar } from "./components/chat-status-bar";
import { BriefingTopButton, type BriefingShortcut } from "./components/briefing-top-button";
import { todoDisplayDetail, todoDisplaySummary } from "./lib/todo-display";
import { clearWikiCurationFromBriefings, mergeMessageUpdate, mergeTurn, removeProposalFromBriefings, removeWikiFromBriefings, updateLooseEndInBriefings, updateTopicsInBriefings } from "./lib/message-update";
import { ScheduleTimeEditor } from "./components/schedule-time-editor";
import { WatchSchedulePanel } from "./components/watch-schedule-panel";
import { WatchEventCard } from "./components/watch-notices";
import { DeliveryGateSettings } from "./components/delivery-gate-settings";
import { deliveryValues, type DeliveryPatch, type DeliveryPreferences } from "./lib/delivery-preferences";
import type { ScheduleRow, WatchJob, WatchRun } from "./lib/watch-schedules";
import { SpaceTopicsView } from "./components/space-topics";
import { TopicDetailView } from "./components/topic-detail";
import { TurnTopicEntry } from "./components/chat-blocks";
import { useTopicResource } from "./hooks/use-topic-resource";
import { parseTopicHash, topicHash } from "./lib/topic-navigation";
import { queueTopicChange, topicStatusLabels, type DreamEntry, type DreamTopicItem, type ProposalResolution, type SpaceTopic,
  type SpaceTopicsResponse, type TopicDetail, type TopicFollowupFields, type TopicStatus, type UpdateTopic, type DismissTopicAction } from "./lib/dream-types";
import {
  ContextCompactControl,
  HandoffBanner,
  type ContextState,
} from "./components/context-compact";
import { MemorySetting } from "./components/memory-setting";
import { MemoryRefsCapsule } from "./components/memory-refs";
import type { MemoryNotice } from "./lib/memory-trust";
import { Markdown } from "./components/markdown";
import { ChatMarkdown } from "./components/chat-markdown";
import { OpenMarkdownArtifact } from "./components/artifact-links";
import { MarkdownArtifactPreview, type MarkdownArtifact } from "./components/markdown-artifact-preview";
import { ApprovalCard } from "./components/approval-card";
import {
  formatApprovalReceipt,
  upsertApproval,
  type ApprovalDecisionScope,
  type ApprovalItem,
} from "./lib/approval-types";
import {
  DecisionCard,
  type DecisionReplyPayload,
} from "./components/decision-card";
import {
  resolveProviderMeta,
  providerOrder, mainPluginModels, subtaskProviders, dispatchPattern,
  type DynamicProviders,
  formatModelDisplay,
  type CodexChannels,
  type ProviderKey,
} from "./lib/model-meta";
import { EffortQuickTrigger, EffortSelector, MainEffortControl, type MainEffortProps, type ProviderEfforts } from "./components/codex-effort";
import { ModelBrand } from "./components/model-brand";
import { ModelPicker } from "./components/model-picker";
import { QuotaRingsWidget } from "./components/quota-rings";
import { CustomSelect } from "./components/ui-select";
import {
  SidebarVersionButton, VersionDialog, VersionNotice, VersionPanel,
} from "./components/update-banner";
import { useVersionUpdate } from "./hooks/use-version-update";
import { buildDrift, refreshProtected, requestBuildRefresh } from "./lib/update-client";
import { BudgetSettings, type BudgetPreferences } from "./components/budget-settings";
import { EventReviewSettings } from "./components/event-review-settings";
import { WebSearchSettings, type WebSearchPreferences } from "./components/web-search-settings";
import { OpenTask } from "./components/task-lineage";
import { SubtaskBoard } from "./components/subtask-board";
import { groupBoardTasks, type BoardFilter } from "./lib/subtask-board";
import {
  CallbackBanner,
  CallbackDelivery,
  ExecutionDrawer,
  ContinuationBanner,
  isContinuationTurn,
  TaskCard,
  ChatSubtaskCards,
  ReportChip,
  pending,
  runnerLabels,
  useSubtasks,
  type Subtask,
  type BoardRow,
} from "./components/subtasks";

type SpaceScene = { slug: string; name: string; sample: string; icon?: string | null };
const defaults: Record<string, SpaceScene> = {
  life: { slug: "life", get name() { return tr("生活"); }, get sample() { return tr("午饭花了 38 元"); } },
  daily: { slug: "daily", get name() { return tr("日常"); }, get sample() { return tr("明天记得去取快递"); } },
  work: { slug: "work", get name() { return tr("工作"); }, get sample() { return tr("帮我派一个子任务调研当前项目架构"); } },
  stock: { slug: "stock", get name() { return tr("股票"); }, get sample() { return tr("宁德时代 300750 放观察池"); } },
};
type Scene = string;
const tone = (slug?: string | null) =>
  slug && Object.hasOwn(defaults, slug) ? slug : "custom-space";
type TodoItem = {
  id: number;
  content: string;
  summary?: string | null;
  created_at: string;
  domain?: Scene | null;
  space_slug?: string | null;
  space_name?: string | null;
  status: "todo" | "done";
  due_at: string | null;
};
type JobKind = "morning" | "dreaming" | "weekly_briefing" | "weekly_maintenance";
type Job = ScheduleRow & { kind: JobKind; weekday?: number | null };
type Schedule = Job | WatchJob;
type DreamStatus = {
  running: boolean;
  schedule_id?: number | null;
  trigger?: "manual" | "scheduled" | null;
  started_at?: string | null;
  finished_at?: string | null;
  last_run?: string | null;
  last_status: "idle" | "running" | "done" | "error" | "skipped";
  last_skipped_at?: string | null;
  skip_reason?: "no_new_signals" | null;
  summary?: string;
  error?: string;
};
type Settings = LanguageSettings & WebSearchPreferences & BudgetPreferences & DeliveryPreferences & {
  context_rotate_max_tokens: string;
  context_idle_rotate_hours: string;
  main_effort?: string;
  codex_effort?: string;
  effective_effort?: string;
  effective_provider?: string;
  effective_model?: string;
  main_provider: string;
  default_subtask_provider: string;
  include_profile_in_cloud: string;
  deepseek_model: string;
  stt_configured?: boolean;
};
type Stats = {
  codex_channels?: CodexChannels;
  providers?: DynamicProviders;
  codex_efforts?: Record<string, string[]>;
  auto_provider?: string;
  provider_efforts?: ProviderEfforts;
  model: string;
  cloud: boolean;
  models: Record<string, string | null>;
  deepseek_models?: string[];
  provider_notices?: Record<string, string>;
  subtask_routes?: Record<string, string[]>;
  settings?: Settings;
  usage: Record<string, { tokens: number; estimated: number }>;
  remaining: number | null;
  context_state?: ContextState;
};

const providers: Record<string, string> = {
  get auto() { return tr("智能自动"); },
  agy: "AGY",
  codex: "Codex",
  claude: "Claude",
  copilot: "GitHub Copilot",
  dsh: "DeepSeek DSH",
  get local() { return tr("本地规则"); },
  deepseek: "DeepSeek",
  ollama: "Ollama",
};
const kinds: Record<JobKind, string> = {
  get morning() { return tr("每日早报"); },
  get weekly_maintenance() { return tr("每周深度维护"); },
  get weekly_briefing() { return tr("每周报告"); },
  get dreaming() { return tr("Dreaming 夜间整理"); },
};
const WEEKDAY_OPTIONS = [
  { value: "0", get label() { return tr("每周一"); } },
  { value: "1", get label() { return tr("每周二"); } },
  { value: "2", get label() { return tr("每周三"); } },
  { value: "3", get label() { return tr("每周四"); } },
  { value: "4", get label() { return tr("每周五"); } },
  { value: "5", get label() { return tr("每周六"); } },
  { value: "6", get label() { return tr("每周日"); } },
];

type View = Scene | "主会话" | "历史" | "归档摘要" | "插件" | "Wiki";
const WikiWorkspace = lazy(() => import("./components/wiki/wiki-workspace"));
type Panel = "子任务" | "Dreaming 记忆" | "定时任务" | "模型与额度";

const viewLabels = ["主会话", "历史", "归档摘要", "插件", "子任务", "Dreaming 记忆", "定时任务", "模型与额度"] as const;
function viewLabel(value: string) {
  const key = viewLabels.find(label => label === value);
  return key ? tr(key) : value;
}

const turnClock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });

function stamp(date: string) {
  const d = new Date(date);
  return (
    (d.toDateString() === new Date().toDateString()
      ? tr("今天")
      : d.toLocaleDateString(getLocale())) +
    " " +
    (Number.isFinite(+d) ? turnClock.format(d) : "")
  );
}
function source(t: Turn) {
  if (t.callback_subtask_id) return tr("子任务回传");
  return t.subtask_id ? tr("派发任务") : t.is_task ? tr("日常待办") : tr("主会话");
}

function excerpt(text: string, limit: number) {
  const sentence = text
    .trim()
    .split(/(?<=[。！？!?])|\n/, 1)[0]
    .trim();
  const chars = Array.from(sentence);
  return chars.length > limit ? chars.slice(0, limit).join("") + "…" : sentence;
}

function tag(t: Turn) {
  const s = t.content;
  switch (t.domain) {
    case "stock":
      return s.match(/\d{5,6}|[A-Z]{2,5}/)?.[0];
    case "daily":
      if (t.is_task) return t.task_status === "done" ? tr("已完成") : tr("待办");
      return /提醒|待办|记得|别忘|计划|安排|打卡|每天|每周|闹钟|明天|后天|下周|今晚/.test(
        s,
      )
        ? tr("待办")
        : "";
    case "work":
      return s.match(
        /(?:今天|明天|明早|周[一二三四五六日]|下周|今晚)(?:[零一二三四五六七八九十\d]+点)?|项目|会议|评审|交付|调研/,
      )?.[0];
    case "life": {
      const m = s.match(
        /(?:花了?|支出|消费|支付|付款|¥|￥)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*[元块]/,
      );
      return m
        ? "¥" + Number(m[1] || m[2]).toFixed(2)
        : /健康|跑步|睡眠|运动|体重|血压/.test(s)
          ? tr("健康")
          : /爸爸|妈妈|家人|父母/.test(s)
            ? tr("家人")
            : "";
    }
  }
}

function Welcome({
  fill,
  scenes,
  domains,
}: {
  fill: (text: string) => void;
  scenes: typeof defaults;
  domains: string[];
}) {
  const now = new Date(),
    minutes = now.getHours() * 60 + now.getMinutes();
  const [art, slot, title] =
    minutes < 300 || minutes >= 1140
      ? ["lamp", "welcome_night", tr("晚安前，把今天轻轻收好吧。")] as const
      : minutes < 690
        ? ["listen", "welcome_morning", tr("早安，今天也慢慢来。")] as const
        : ["curled", "welcome_day", tr("午后好，有什么想随手记下的吗？")] as const;
  return (
    <section className="welcome" data-neko-part="welcome">
      <img className={art} src={resolveThemeAsset(slot)} alt="" />
      <h1>{title}</h1>
      <p>
        {tr("和 Neko 随手说一句，即可自动归类、沉淀 Wiki，或交给后台任务深入调研。")}
      </p>
      <div className="examples">
        {domains.map((key) => {
          const scene = scenes[key];
          return (
            <button
              className={tone(key)}
              key={key}
              title={scene.name}
              onClick={() => fill(scene.sample)}
            >
              <SpaceIcon space={scene} />
              {scene.sample}
            </button>
          );
        })}
      </div>
    </section>
  );
}

function isTransitionalReply(
  t: Turn,
  turnSubtasks: Subtask[],
  isInlineOnlySubtask: boolean,
): boolean {
  if (turnSubtasks.some(pending)) return true;
  if (isInlineOnlySubtask && turnSubtasks[0]?.status !== "done") return true;
  const reply = (t.reply || "").trim();
  if (!reply && !t.decision) return true;
  if (!reply && t.decision) return false;
  return /^(已派发子任务|已安排后台处理|已停止这项后台任务|已重新开始|已重新派发|子任务已取消|服务重启|回复已中断|Queued for background processing|Background task restarted|Task requeued after a service restart|Reply interrupted by a service restart)/.test(
    reply,
  );
}

function requestError(error: unknown) {
  return error instanceof Error && error.name === "Error" ? error.message : tr("请求失败，请检查服务并重试");
}

function App({ pairingError = "" }: { pairingError?: string }) {
  const locale = useSyncExternalStore(subscribeLanguage, getLocale);
  const [pairingNotice, setPairingNotice] = useState(pairingError);
  const [loginPending, setLoginPending] = useState(false);
  const appearance = useAppearance();
  useSyncExternalStore(subscribeThemeAssets, themeAssetRevision);
  const localThemeAssets = useMemo(createLocalThemeAssetClient, []);
  const [themePage, setThemePage] = useState("");
  const [hubNavigation, setHubNavigation] = useState<PluginHubNavigation>();
  const stopTheme = useRef(() => {});
  const [view, setView] = useState<View>(() => parseWikiHash(window.location.hash) ? "Wiki" : initialView(window.location.hash));
  const [wikiRoute, setWikiRoute] = useState<WikiRoute>(() => parseWikiHash(window.location.hash) ?? { kind: "home" });
  const wikiNavigationGuard = useRef<((hash: string) => boolean) | null>(null);
  const pluginNavigationGuard = useRef<((hash: string) => boolean) | null>(null);
  const [panel, setPanel] = useState<Panel>();
  const [quickScope, setQuickScope] = useState<QuickScope>();
  const [searchDetail, setSearchDetail] = useState<SearchDetail>();
  const [doctorOpen, setDoctorOpen] = useState(false);
  const [taskFocus, setTaskFocus] = useState<number>();
  const scrolledTaskFocus = useRef<number | undefined>(undefined);
  const [mentions, setMentions] = useState<MentionRef[]>([]);
  const [collapsed, setCollapsed] = useState(localStorage.rail === "true");
  const [mobile, setMobile] = useState(false);
  const [spacesOpen, setSpacesOpen] = useState(false);
  const navClose = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (!mobile) return;
    const opener = document.activeElement;
    navClose.current?.focus({ preventScroll: true });
    return () => {
      requestAnimationFrame(() => {
        if (opener instanceof HTMLElement && document.activeElement === document.body) {
          opener.focus({ preventScroll: true });
        }
      });
    };
  }, [mobile]);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");
  const [taskFilter, setTaskFilter] = useState<BoardFilter>("all");
  const [boardExpansion, setBoardExpansion] = useState<Record<string, boolean>>({});
  const [taskComposerOpen, setTaskComposerOpen] = useState(false);
  const [limit, setLimit] = useState(100);
  const [target, setTarget] = useState<number>();
  const [briefingDate, setBriefingDate] = useState<string>(() => new Date().toLocaleDateString("sv-SE"));
  const [hasMorningSchedule, setHasMorningSchedule] = useState(false);
  const targetRef = useRef<number | undefined>(undefined);
  targetRef.current = target;
  const scrolledTargetRef = useRef<number | undefined>(undefined);
  const fetchedMissingTargetRef = useRef<number | undefined>(undefined);
  const [toast, setToast] = useState<MemoryNotice & { tone?: string; scope?: "followup" | "memory" }>();
  const [changing, setChanging] = useState(false);
  const [fallback, setFallback] = useState(localStorage.fallback !== "false");
  const [runningJobId, setRunningJobId] = useState<number | null>(null);
  const [dreamStatus, setDreamStatus] = useState<DreamStatus>({
    running: false,
    last_status: "idle",
    summary: "",
    error: "",
  });
  const [dreamPhase, setDreamPhase] = useState<"idle" | "running" | "done">(
    "idle",
  );
  const [dreamLeaving, setDreamLeaving] = useState(false);
  const [dreamNotice, setDreamNotice] = useState<{
    kind: "done" | "error";
    text: string;
  } | null>(null);
  const manualDreamingRef = useRef(false);
  const prevDreamRunningRef = useRef(false);
  const isDreaming = dreamPhase === "running" || dreamStatus.running;
  const topicRoute = parseTopicHash(view);
  const chat = view === "主会话";
  const archive = view === "归档摘要";
  const plugins = view === "插件";
  const workbench = view.startsWith("#");
  const wiki = view === "Wiki";
  const sidebarSwipeCanOpen = !wiki && (!workbench || Boolean(topicRoute));
  const [spaces, setSpaces] = useState<Space[]>([]);
  const wikiSpaces = useMemo(() => spaces.map(space => ({ ...space, name: spaceLabel(space) })), [spaces, locale]);
  const [spaceName, setSpaceName] = useState<string>();
  const [newSpaceIcon, setNewSpaceIcon] = useState("");
  const [spaceSuggestions, setSpaceSuggestions] = useState<SpaceSuggestion[]>([]);
  const [spaceAction, setSpaceAction] = useState("");
  const spaceActionPending = useRef(false);
  const newSpaceButton = useRef<HTMLButtonElement>(null);
  const [cards, setCards] = useState<Card[]>([]);
  const [morningTime, setMorningTime] = useState<string | null>(null);
  const briefingDetails = useRef<HTMLDivElement>(null);
  const morningSchedule = useRef<HTMLDivElement>(null);
  const [scheduleJump, setScheduleJump] = useState(false);
  const [proposalJump, setProposalJump] = useState(false);
  const [dest, setDest] = useState<Destination>({ tab: "记忆" });
  const [dreamDetailsOpen, setDreamDetailsOpen] = useState(false);
  const domains = spaces.length
    ? spaces.filter((s) => !s.archived).map((s) => s.slug)
    : Object.keys(defaults);
  const scenes: Record<string, SpaceScene> = Object.fromEntries(
    spaces.map((s) => [
      s.slug,
      {
        slug: s.slug,
        name: spaceLabel(s),
        icon: s.icon,
        sample: Object.hasOwn(defaults, s.slug) ? defaults[s.slug].sample : tr("记录{0}的进展", s.name),
      },
    ]),
  );
  for (const key of domains) scenes[key] ??= defaults[key];
  const category = domains.find((d) => d === view);
  const currentSpace = spaces.find((space) => space.slug === category);

  const [locked, setLocked] = useState(false);
  const [versionOpen, setVersionOpen] = useState(false);
  const [devicesOpen, setDevicesOpen] = useState(false);
  useEffect(() => {
    if (locked) return;
    function shortcut(e: KeyboardEvent) {
      if (e.defaultPrevented || e.isComposing || e.repeat || e.altKey || e.shiftKey || !(e.metaKey || e.ctrlKey) || e.key.toLowerCase() !== "k") return;
      if (document.querySelector("dialog:modal")) return;
      e.preventDefault();
      setQuickScope(view === "Wiki" ? "wiki" : "all");
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [locked, view]);
  const [onlineDevices, setOnlineDevices] = useState<number | null>();
  const authGeneration = useRef(0);
  const workbenchSession = useRef(new AbortController());
  const contextRequest = useRef(0);
  const contextWriteRequest = useRef(0);
  const contextSettingsRequest = useRef(0);
  const [usageRefreshKey, setUsageRefreshKey] = useState(0);
  const drawer = useRef<HTMLDialogElement>(null);
  const drawerBody = useRef<HTMLElement>(null);
  const requestedDreamDay = useRef<string>(undefined);
  const panelRef = useRef<Panel | undefined>(panel);
  panelRef.current = panel;
  const [artifactPath, openMarkdownArtifact] = useState("");
  const [preview, setPreview] = useState<{ images: PreviewImage[]; index: number }>();
  const openImagePreview = useCallback((images: PreviewImage[], index: number) => setPreview({ images, index }), []);
  const lockSession = useCallback(() => {
    setPreview(undefined);
    setToast(undefined);
    clearMediaCache();
    stopTheme.current();
    localThemeAssets.reset();
    authGeneration.current++;
    workbenchSession.current.abort();
    setPluginDraft({});
    dismissDialog(detailViewModal.current);
    setDetailViewCard(null);
    settledChatIds.current.clear();
    clearAgentToken();
    dismissDialog(drawer.current);
    openMarkdownArtifact("");
    setMobile(false);
    setVersionOpen(false);
    setDevicesOpen(false);
    setQuickScope(undefined);
    setDoctorOpen(false);
    setSearchDetail(undefined);
    setMentions([]);
    setCompactOpen(false);
    setOnlineDevices(undefined);
    setLocked(true);
  }, [localThemeAssets]);
  const loadedBuild = useRef(document.querySelector<HTMLMetaElement>('meta[name="neko-build-id"]')?.content || "");
  const manualUpdate = useRef(false);
  const [observedBuild, setObservedBuild] = useState("");
  const observeBuild = useCallback((build?: string | null) => {
    if (!build) return;
    if (!loadedBuild.current) loadedBuild.current = build;
    setObservedBuild(current => buildDrift(loadedBuild.current, build) || (current === "reload" ? current : ""));
  }, []);
  const onManualUpdate = useCallback((active: boolean) => { manualUpdate.current = active; }, []);
  const authenticatedFetch = useCallback(async (path: string, options: RequestInit = {}) => {
    const token = readAgentToken();
    const headers = agentAuthHeaders(token, options.headers);
    if (!headers.has("X-Neko-Client-Id")) headers.set("X-Neko-Client-Id", nekoClientId());
    const response = await fetch("./api/" + path, { cache: "no-store", ...options, headers });
    throwIfAgentAuthFailed(response, token, lockSession);
    if (response.ok) observeBuild(response.headers.get("X-Neko-Build"));
    return response;
  }, [lockSession, observeBuild]);
  const api = useCallback(async (path: string, options?: RequestInit) => {
    const response = await authenticatedFetch(path, options);
    if (!response.ok) {
      const detail = (await response.json().catch(() => ({}))).detail;
      throw Object.assign(
        new Error(tr("请求失败，请检查服务并重试")),
        { status: response.status, detail },
      );
    }
    return response;
  }, [authenticatedFetch]);
  const themeApi = useCallback((path: string, options?: RequestInit) =>
    readAgentToken() ? api(path, options) : localThemeAssets.fetch(api, path, options), [api, localThemeAssets]);
  const themeUploadsApi = useCallback((path: string, options?: RequestInit) =>
    readAgentToken() ? authenticatedFetch(path, { ...options, redirect: "error" }) : localThemeAssets.fetch(api, path, options, true), [api, authenticatedFetch, localThemeAssets]);
  const readMarkdownArtifact = useCallback(async (path: string, signal: AbortSignal): Promise<MarkdownArtifact> => {
    const query = new URLSearchParams({ path });
    const response = await api("artifacts/markdown?" + query, { signal });
    return response.json();
  }, [api]);

  // Drawer extra state
  const [memoryRevision, setMemoryRevision] = useState(0);
  const [memoryRefreshRevision, setMemoryRefreshRevision] = useState(0);
  const memoryChanged = () => setMemoryRevision((revision) => revision + 1);
  // Local setting writes update their own view; undo runs outside that write flow.
  const refreshMemoryPreferences = () => {
    memoryChanged();
    setMemoryRefreshRevision((revision) => revision + 1);
  };
  const notifyMemoryPreference = (notice: MemoryNotice) => setToast({ ...notice, scope: "memory" });
  const [skillsList, setSkillsList] = useState<SkillSummary[]>([]);
  const [skillsLoading, setSkillsLoading] = useState(false);
  const [todos, setTodos] = useState<TodoItem[]>([]);
  const [newTaskProvider, setNewTaskProvider] = useState("auto");
  const [taskEffort, setTaskEffort] = useState("");
  const [newTaskModel, setNewTaskModel] = useState("");
  const [newTaskTitle, setNewTaskTitle] = useState("");
  const [newTaskPrompt, setNewTaskPrompt] = useState("");
  const [newJobKind, setNewJobKind] = useState<JobKind>("morning");
  const [newJobWeekday, setNewJobWeekday] = useState<number>(0);
  const [routingConfigured, setRoutingConfigured] = useState(false);
  const [quotasLoading, setQuotasLoading] = useState(false);
  const [compactOpen, setCompactOpen] = useState(false);
  const [compacting, setCompacting] = useState(false);
  const [dismissedHandoffId, setDismissedHandoffId] = useState<number>();

  useEffect(() => {
    if (toast) {
      const timer = setTimeout(() => setToast(undefined), toast.duration ?? (toast.undo ? (toast.scope === "followup" ? 5000 : 4000) : 2600));
      return () => clearTimeout(timer);
    }
  }, [toast]);

  useEffect(() => {
    function escape(e: KeyboardEvent) {
      if (e.key === "Escape" && !document.querySelector(".theme-picker:popover-open, dialog.batch-quick:modal")) {
        setMobile(false);
      }
    }
    const desktop = matchMedia("(min-width:1024px)");
    const closeNav = () => setMobile(false);
    desktop.addEventListener("change", closeNav);
    document.addEventListener("keydown", escape);
    return () => {
      desktop.removeEventListener("change", closeNav);
      document.removeEventListener("keydown", escape);
    };
  }, []);

  const [stats, setStats] = useState<Stats>();
  const composerPermissions = useComposerPermissions(api, stats?.settings, setStats, authGeneration, setToast, changing);
  const provider = stats?.settings?.main_provider || "auto";
  const [quotas, setQuotas] = useState<Quotas>();
  const [jobs, setJobs] = useState<Schedule[]>([]);
  const [scheduleView, setScheduleView] = useState<"watches" | "routines">("watches");
  const [schedulesLoaded, setSchedulesLoaded] = useState(false);
  const [schedulesFailed, setSchedulesFailed] = useState(false);
  const [preparingImages, setPreparingImages] = useState(false);
  const [selection, setFiles] = useState<{ files: File[]; warning?: string }>({ files: [] });
  const { files } = selection;
  function replaceFiles(files: File[]) { setFiles({ files }); }

  const model = provider === "auto" ? stats?.model : stats?.models[provider];
  const cloud = provider === "auto" ? stats?.cloud : provider === "deepseek";
  const [turns, setTurns] = useState<Turn[]>([]);
  const briefingTurnIds = useRef<number[]>([]);
  briefingTurnIds.current = turns.filter((turn) => turn.morning_briefing).map((turn) => turn.id);
  const [quote, setQuote] = useState<Quote>();
  const [draft, setDraft] = useState("");
  const [followupDraft, setFollowupDraft] = useState<{ quote: Quote; draft: string }>();
  const looseEndRequests = useRef(new Set<number>());
  const [pluginDraft, setPluginDraft] = useState<PluginDraft>({});
  const voiceDraftBusy = useRef(false);
  const composeOccupied = useRef(false);
  composeOccupied.current = Boolean(draft || quote || files.length || mentions.length || pluginDraft.reference || pluginDraft.pending || followupDraft);
  const [dreams, setDreams] = useState<DreamEntry[]>([]);
  const dreamJump = useDreamReportJump(panel === "Dreaming 记忆", dest, dreams);
  const dreamsRequest = useRef(0);
  const proposalPending = useRef(false);
  const [resolvingProposal, setResolvingProposal] = useState<ProposalResolution | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    if (selection.warning !== undefined) setError(selection.warning);
  }, [selection]);
  const input = useRef<HTMLTextAreaElement>(null);
  const feed = useRef<HTMLElement>(null);
  const sidebar = useRef<HTMLElement>(null);
  const sidebarMask = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const main = feed.current;
    const nav = sidebar.current;
    const mask = sidebarMask.current;
    if (locked || !main || !nav || !mask) return;
    return installMobileSidebarSwipe({ main, sidebar: nav, mask, open: mobile,
      allowOpen: sidebarSwipeCanOpen, setOpen: setMobile });
  }, [locked, mobile, view, sidebarSwipeCanOpen]);
  const thread = useRef<HTMLElement>(null);
  const chatScroll = useRef<ReturnType<typeof installChatScroll>>(null);
  const [showReturnButton, setShowReturnButton] = useState(false);

  const remaining = stats?.remaining;
  const local = stats?.models.ollama ? "ollama" : "local";
  const dispatchPrefix = dispatchPattern(stats?.providers);
  const explicitRoute =
    dispatchPrefix
      .exec(draft.trim())?.[1]
      ?.toLowerCase();
  const explicitCloud = explicitRoute === "deepseek";
  const useCloud = explicitRoute ? explicitCloud : cloud;
  const exhausted = useCloud && remaining === 0;
  const canFallback = fallback && !explicitCloud;
  const { liveChat, setLiveChat, liveChatRef, chatRefresh, chatJournal, settledChatIds } = useChatEvents();
  const generatingId = liveChat.id;
  const busy = generatingId !== undefined;
  const blocked = busy || changing;
  const active = useMemo(() => turns.filter((t) => !t.filed), [turns]);
  const takeovers = useMemo(() => continuationTakeovers(turns), [turns]);
  const decisions = useDecisionList();
  const { visible: chainTurns, timelines } = useMemo(() => aggregatePlans(active), [active]);
  const visible = chainTurns.slice(-limit);
  const [indexing, setIndexing] = useState(false);
  const [stoppingId, setStoppingId] = useState<number>();
  const [eventsOffline, setEventsOffline] = useState(false);
  const chatRevision = useRef(0);
  const liveStatus = liveChat.status;
  const [approvals, setApprovals] = useState<ApprovalItem[]>([]);
  const [inboxOpen, setInboxOpen] = useState(false);
  const [inboxApproval, setInboxApproval] = useState<string>();
  const [inboxTask, setInboxTask] = useState<number>();
  const decisionRequests = useRef(new Map<string, string>());
  const thinkingId = generatingId;
  const summaries = useMemo(
    () =>
      turns.filter(
        (t) =>
          t.id !== thinkingId && showsReply(t) &&
          (t.attention_cards?.length || t.content.trim() || t.attachment || t.reply.trim() || Boolean(t.decision)),
      ),
    [turns, thinkingId],
  );
  const records = archive ? summaries : turns;
  const filterKey = archive ? source : (t: Turn) => t.domain;
  const filters = !chat && !category && !plugins && !workbench && !wiki
    ? Array.from(new Set(records.map(filterKey).filter(Boolean) as string[]))
    : [];
  if (archive && records.some((t) => t.filed)) filters.push(tr("已收起"));
  const selectedFilter = filters.includes(filter) ? filter : "";
  const matching = chat || category || plugins || workbench || wiki ? [] : records.filter((t) =>
    (!selectedFilter || (archive && selectedFilter === tr("已收起") ? t.filed : filterKey(t) === selectedFilter)) &&
    [t.content, t.reply, t.attachment, tag(t), ...(t.attention_cards?.map(c => c.title + " " + c.summary) ?? [])].join(" ").toLowerCase().includes(search.trim().toLowerCase()),
  ).reverse();

  const json = useCallback(
    async (path: string, signal?: AbortSignal) => (await api(path, { signal })).json(),
    [api],
  );
  const diagnosticsOpen = panel === "模型与额度";
  const ready = Boolean(stats) && !locked;
  const health = useSystemHealth(json, ready, diagnosticsOpen);
  const refreshContext = useCallback(async () => {
    const generation = authGeneration.current;
    const request = ++contextRequest.current;
    const state: ContextState = await json("context");
    if (generation === authGeneration.current && request === contextRequest.current) {
      setStats((prev) =>
        generation === authGeneration.current && request === contextRequest.current && prev
          ? { ...prev, context_state: state } : prev,
      );
    }
  }, [json]);
  const postJson = useCallback(
    async (path: string, body: Record<string, unknown>) =>
      (await api(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      })).json(),
    [api],
  );
  useEffect(() => {
    if (!ready || !chat) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      void refreshContext().catch(() => {});
    }, compactOpen ? 10_000 : 30_000);
    return () => window.clearInterval(timer);
  }, [ready, chat, compactOpen, refreshContext]);
  const subscribeEvents = useEvents(ready, api, observeBuild);
  const inbox = usePendingInbox(ready, api, subscribeEvents);
  useEffect(() => {
    if (!locked) return;
    setToast(undefined);
    setFollowupDraft(undefined);
    looseEndRequests.current = new Set();
    setInboxOpen(false);
    setInboxApproval(undefined);
    setInboxTask(undefined);
    decisionRequests.current.clear();
  }, [locked]);

  function decisionGuard(item: { item_uid: string; state_version: number }, payload: unknown): DecisionGuard {
    const key = guardKey(item, payload);
    const previous = decisionRequests.current.get(key);
    const id = previous ?? Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, "0")).join("");
    if (!previous) {
      if (decisionRequests.current.size >= 200) {
        const first = decisionRequests.current.keys().next().value;
        if (first) decisionRequests.current.delete(first);
      }
      decisionRequests.current.set(key, id);
    }
    return guardFor(item, id);
  }

  function acceptDecisionConflict(error: unknown, item?: PendingItem) {
    const conflict = conflictReceipt(error);
    if (!conflict) return false;
    if (conflict.status !== "pending") inbox.apply(conflict);
    if ("scope_type" in conflict.latest) {
      const approval = conflict.latest;
      setApprovals(previous => upsertApproval(previous, approval));
      if (item?.kind === "approval" && conflict.status === "pending") {
        inbox.apply({ ...conflict, inbox_item: { ...item, approval, state_version: conflict.state_version } });
      }
    } else {
      const turn = conflict.latest;
      setTurns(previous => mergeMessageUpdate(previous, turn, undefined, false));
      if (item?.kind === "decision" && turn.decision && conflict.status === "pending" && item.item_uid === conflict.item_uid) {
        inbox.apply({ ...conflict, inbox_item: { ...item, decision: turn.decision, state_version: conflict.state_version } });
      }
    }
    inbox.refresh();
    if (conflict.status === "pending" || !inboxOpen) setToast({
      message: conflict.status === "pending" ? conflict.message : conflict.resolution_summary
        ? tr("这项确认已处理 · {0}", conflict.resolution_summary) : tr("这项确认已处理"),
    });
    return true;
  }
  useEffect(() => subscribeEvents(event => {
    if ((event.type === "devices" || event.type === "sync") && typeof event.online_count === "number") {
      setOnlineDevices(event.online_count);
    } else if (event.type === "offline" || event.type === "server_restarting") {
      setOnlineDevices(null);
    }
  }), [subscribeEvents]);
  const versionUpdate = useVersionUpdate(ready, api, subscribeEvents, onManualUpdate);
  const newBuild = buildDrift(loadedBuild.current, observedBuild, versionUpdate.info);
  function openVersion() {
    setMobile(false);
    setVersionOpen(true);
  }
  function hasRefreshEdits() {
    return refreshProtected(draft, files.length, Boolean(quote || pluginDraft.reference || pluginDraft.pending), Boolean(document.querySelector("dialog[open]")));
  }
  function refreshBuild() {
    requestBuildRefresh(hasRefreshEdits(), () => window.confirm(tr("刷新会关闭当前面板并丢弃未发送或未保存的内容。继续刷新？")),
      () => window.location.reload());
  }
  useEffect(() => {
    const onPreloadError = (event: Event) => {
      event.preventDefault();
      setObservedBuild(current => current || "reload");
    };
    window.addEventListener("vite:preloadError", onPreloadError);
    return () => window.removeEventListener("vite:preloadError", onPreloadError);
  }, []);
  useEffect(() => {
    if (!newBuild || newBuild === "reload" || !manualUpdate.current) return;
    manualUpdate.current = false;
    if (!refreshProtected(draft, files.length, Boolean(quote || pluginDraft.reference || pluginDraft.pending), Boolean(document.querySelector("dialog[open]")))) {
      window.location.reload();
    }
  }, [newBuild, draft, files, quote, pluginDraft]);
  const pluginDirectory = usePluginCatalog(ready, api, subscribeEvents);
  const { workspaceNav } = pluginDirectory;
  const announceThemeFallback = useCallback((name: string) =>
    setToast({ message: tr("已从「{0}」恢复默认潮汐青", name) }), []);
  const pluginAppearance = usePluginAppearance(appearance, pluginDirectory.catalog?.items, themeApi, locked, announceThemeFallback);
  stopTheme.current = pluginAppearance.stop;
  const workspaceSlot = workspaceNav?.find(slot => slot.route_hash === view);
  const workspacePlugin = pluginDirectory.catalog?.items.find(item => item.manifest.id === workspaceSlot?.plugin_id);
  const [quickEntryBusy, setQuickEntryBusy] = useState<string>("");
  const [quickEntryError, setQuickEntryError] = useState("");
  const [detailViewCard, setDetailViewCard] = useState<PluginViewCardData | null>(null);
  const [detailViewLoading, setDetailViewLoading] = useState(false);
  const [detailViewError, setDetailViewError] = useState("");
  const detailViewModal = useRef<HTMLDialogElement>(null);

  const renderPluginView = useCallback<ViewRenderFetcher>(
    async (pluginId, viewId, params, opts) => {
      const response = await api(`plugins/${pluginId}/views/${viewId}/render`, {
        method: "POST",
        signal: opts?.signal,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          params: params ?? {},
          theme:
            opts?.theme ??
            currentResolvedTheme(),
          viewport: opts?.viewport ?? (window.innerWidth <= 640 ? "mobile" : "desktop"),
          surface: opts?.surface ?? "chat_card",
          allow_disabled: opts?.allow_disabled ?? false,
        }),
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(tr("视图渲染失败"));
      }
      return data.view as PluginViewCardData;
    },
    [api],
  );

  const quickEntries = useMemo(() => {
    const items = pluginDirectory.catalog?.items ?? [];
    const list: {
      key: string;
      pluginId: string;
      pluginName: string;
      viewId: string;
      label: string;
      defaultParams: Record<string, unknown>;
    }[] = [];
    for (const plugin of items) {
      if (!plugin.enabled || plugin.status !== "active") continue;
      for (const v of plugin.views ?? []) {
        if (!v.ready || !v.enabled || !v.quick_entry_active) continue;
        list.push({
          key: `${plugin.manifest.id}:${v.id}`,
          pluginId: plugin.manifest.id,
          pluginName: plugin.manifest.name,
          viewId: v.id,
          label: v.quick_entry_label || v.title,
          defaultParams: v.default_params ?? {},
        });
      }
    }
    return list;
  }, [pluginDirectory.catalog]);

  async function openQuickEntry(entry: (typeof quickEntries)[number]) {
    if (quickEntryBusy) return;
    setQuickEntryBusy(entry.key);
    setQuickEntryError("");
    try {
      const card = await renderPluginView(
        entry.pluginId,
        entry.viewId,
        entry.defaultParams,
        { surface: "briefing_drawer" },
      );
      if (drawer.current?.open && panelRef.current === "Dreaming 记忆") {
        setDetailViewError("");
        setDetailViewCard({ ...card, live_render: true, rendered: true });
      }
    } catch (err) {
      if (drawer.current?.open && panelRef.current === "Dreaming 记忆") {
        setQuickEntryError(err instanceof Error ? err.message : tr("打开看板失败"));
      }
    } finally {
      setQuickEntryBusy("");
    }
  }

  async function openBriefingPluginDetail(section: BriefingPluginSection) {
    if (!section.detail_view?.view_id) return;
    setDetailViewError("");
    setDetailViewLoading(true);
    setDetailViewCard({
      plugin_id: section.plugin_id,
      plugin_name: section.plugin_name,
      view_id: section.detail_view.view_id,
      title: section.detail_view.label || section.title,
      subtitle: section.subtitle,
      mode: "declarative",
      params: section.detail_view.params ?? {},
      live_render: true,
      rendered: false,
    });
    try {
      const card = await renderPluginView(
        section.plugin_id,
        section.detail_view.view_id,
        section.detail_view.params ?? {},
        { surface: "briefing_drawer" },
      );
      setDetailViewCard({ ...card, live_render: true, rendered: true });
    } catch (err) {
      setDetailViewError(err instanceof Error ? err.message : tr("无法加载详细看板"));
    } finally {
      setDetailViewLoading(false);
    }
  }
  const [topicSearch, setTopicSearch] = useState("");
  const [topicStatus, setTopicStatus] = useState<TopicStatus | "all">("all");
  const [topicDataRevision, setTopicDataRevision] = useState(0);
  const topicRequests = useRef(new Map<number, Promise<boolean>>());
  const listSource = useRef<{ space: string; search: string }>(undefined);
  useEffect(() => {
    if (!category || search.trim() === topicSearch) return;
    const timer = window.setTimeout(() => setTopicSearch(search.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [category, search, topicSearch]);
  const topicParams = new URLSearchParams({ view: "summary", q: topicSearch, status: topicStatus });
  const spaceResource = useTopicResource<SpaceTopicsResponse>(
    ready && !locked && category ? `spaces/${encodeURIComponent(category)}/topics?${topicParams}` : null,
    api, subscribeEvents, topicDataRevision,
  );
  const detailResource = useTopicResource<TopicDetail>(
    ready && !locked && topicRoute ? `topics/${topicRoute.id}` : null, api, subscribeEvents, topicDataRevision, true,
  );
  const refreshApprovals = useCallback(async () => {
    try {
      const data = await (await api("approvals?status=pending&limit=50")).json();
      if (Array.isArray(data?.items)) {
        setApprovals((prev) => {
          const resolved = prev.filter((item) => item.status !== "pending").slice(0, 20);
          let merged = resolved;
          for (const item of data.items as ApprovalItem[]) {
            merged = upsertApproval(merged, item);
          }
          return merged;
        });
      }
    } catch {
      /* ignore transient fetch failure */
    }
  }, [api]);

  async function resolveApproval(
    approvalId: string,
    payload: { decision: ApprovalDecisionScope; reason: string },
    item?: PendingItem,
  ) {
    const identity = item ?? {
      item_uid: `approval:${approvalId}`,
      state_version: approvals.find(approval => approval.id === approvalId)?.version ?? 1,
    };
    try {
      const resp = await api(`approvals/${encodeURIComponent(approvalId)}/resolve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...payload, ...decisionGuard(identity, payload) }),
      });
      const { approval } = await resp.json() as { approval: ApprovalItem };
      if (approval) {
        setApprovals(previous => upsertApproval(previous, approval));
        inbox.apply({ item_uid: identity.item_uid, state_version: approval.version ?? identity.state_version + 1,
          status: approval.status, client_id: nekoClientId(), resolution_summary: formatApprovalReceipt(approval).label });
      }
      inbox.refresh();
    } catch (error) {
      if (!acceptDecisionConflict(error, item)) {
        void refreshApprovals();
        throw error;
      }
    }
  }

  useEffect(() => {
    if (!ready) return;
    void refreshApprovals();
    function onVisible() {
      if (document.visibilityState === "visible") {
        void refreshApprovals();
      }
    }
    document.addEventListener("visibilitychange", onVisible);
    const unsubscribe = subscribeEvents((event) => {
      if (event.type === "approval_required" || event.type === "approval_resolved") {
        if (event.approval) {
          setApprovals((prev) => upsertApproval(prev, event.approval!));
        } else {
          void refreshApprovals();
        }
      } else if (event.type === "sync") {
        void refreshApprovals();
      }
    });
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      unsubscribe();
    };
  }, [ready, subscribeEvents, refreshApprovals]);
  const queue = useSubtasks(ready, json, subscribeEvents, (rows) => {
    if (!rows.length) return;
    const updates: Turn[] = [];
    for (const row of rows) {
      if (row.turn) updates.push(row.turn);
      if (row.origin_turn) updates.push(row.origin_turn);
      if (row.result_turn) updates.push(row.result_turn);
    }
    if (updates.length) {
      setTurns((current) => {
        const byId = new Map(current.map((turn) => [turn.id, turn]));
        for (const turn of updates) {
          byId.set(turn.id, mergeTurn(byId.get(turn.id), turn, liveChatRef.current.id));
        }
        return Array.from(byId.values()).sort((a, b) => a.id - b.id);
      });
    }
    if (rows.some((row) => !pending(row))) {
      json("chat/stats")
        .then(setStats)
        .catch(() => {});
    }
  });

  const tasks = useMemo(() => Object.values(queue.tasks), [queue.tasks]);
  const cardsForTurn = useMemo(() => livePipelineCards(tasks), [tasks]);
  const pendingCount = tasks.filter(pending).length;
  const pendingTaskTurnIds = useMemo(() => {
    const ids = new Set<number>();
    function mark(task: Subtask) {
      if (!pending(task)) return;
      for (const id of [task.message_id, task.anchor_message_id, task.result_message_id]) {
        if (id != null) ids.add(id);
      }
    }
    Object.values(queue.tasks).forEach(mark);
    for (const turn of turns) {
      for (const task of turn.subtasks || []) {
        if (!queue.tasks[task.id]) mark(task);
      }
    }
    return ids;
  }, [queue.tasks, turns]);
  const taskListed = tasks.some(task => task.id === taskFocus);
  useEffect(() => {
    if (panel !== "子任务" || !taskFocus || taskListed) return;
    const request = new AbortController();
    void (async () => {
      try {
        const result: Subtask = await (await api(`subtasks/${taskFocus}`, { signal: request.signal })).json();
        if (!request.signal.aborted) queue.merge([result]);
      } catch {
        if (!request.signal.aborted) setToast({ message: tr("找不到这项后台任务，它可能已被移除。") });
      }
    })();
    return () => request.abort();
  }, [panel, taskFocus, taskListed, api, queue.merge]);

  useLayoutEffect(() => {
    if (panel !== "子任务" || !taskFocus) { scrolledTaskFocus.current = undefined; return; }
    if (taskFilter !== "all" || scrolledTaskFocus.current === taskFocus) return;
    const row = drawerBody.current?.querySelector<HTMLElement>(`[data-task-located="${taskFocus}"]`);
    if (!row) {
      const group = groupBoardTasks(tasks).find(group => group.tasks.some(({ task }) => task.id === taskFocus));
      if (group && !boardExpansion[`all:${group.id}`]) setBoardExpansion(current => ({ ...current, [`all:${group.id}`]: true }));
      return;
    }
    const frame = requestAnimationFrame(() => {
      scrolledTaskFocus.current = taskFocus;
      row.scrollIntoView({ block: "nearest" });
      row.querySelector("button")?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [panel, taskFocus, taskFilter, tasks, boardExpansion]);
  function taskCard(task: Subtask, board?: BoardRow) {
    const messageId = task.result_message_id || task.anchor_message_id || task.message_id;
    const [pluginId, resource] = (task.owner ?? "").split("/");
    const route = resource && workspaceNav?.find(slot => slot.plugin_id === pluginId)?.route_hash;
    const link = route && workbenchLink(pluginId, route + "/" + encodeURIComponent(resource));
    return (
      <TaskCard
        key={task.id}
        task={task}
        board={board}
        located={!!board && task.id === taskFocus}
        blocked={changing}
        json={json}
        api={api}
        subscribe={subscribeEvents}
        approvals={approvals.filter((a) => a.subtask_id === task.id)}
        onResolveApproval={resolveApproval}
        routes={allSubtaskRoutes}
        act={(action, body) =>
          mutate("subtasks/" + task.id + "/" + action, body ?? {}, "POST")
        }
        onLocate={
          board && (link || messageId)
            ? () => {
                dismissDialog(drawer.current);
                if (link) go(link);
                else if (messageId) go("主会话", messageId);
              }
            : undefined
        }
      />
    );
  }

  function syncDreamStatus(next?: DreamStatus | null) {
    if (!next) return;
    setDreamStatus(next);
    if (manualDreamingRef.current) return;
    if (next.running) {
      prevDreamRunningRef.current = true;
      setDreamLeaving(false);
      setDreamPhase("running");
    } else if (prevDreamRunningRef.current) {
      prevDreamRunningRef.current = false;
      void refreshDreamResults(false);
      if (next.last_status === "done" && next.trigger !== "scheduled") {
        setDreamLeaving(false);
        setDreamPhase("done");
        setDreamNotice({
          kind: "done",
          text: next.summary || tr("记忆与简报已更新"),
        });
      } else {
        setDreamPhase("idle");
      }
    }
  }

  async function refreshDreams() {
    const sequence = ++dreamsRequest.current;
    const generation = authGeneration.current;
    const day = requestedDreamDay.current;
    const next: DreamEntry[] = await json(day ? `dreams?day=${encodeURIComponent(day)}` : "dreams");
    if (sequence === dreamsRequest.current && generation === authGeneration.current) {
      setDreams(next);
    }
  }

  async function refreshDreamResults(includeStatus = true) {
    const [, , nextStatus] = await Promise.all([
      refreshSchedules(),
      refreshDreams(),
      includeStatus ? json("dreaming/status").catch(() => null) : Promise.resolve(null),
    ]);
    if (nextStatus) setDreamStatus(nextStatus);
    if (panel === "Dreaming 记忆") {
      const [todoData, skillData] = await Promise.all([
        json("tasks?status=all"),
        json("skills").catch(() => null),
      ]);
      setTodos(todoData);
      if (skillData) setSkillsList(skillData);
    }
    await refreshLibrary();
  }

  async function refreshSkills() {
    try {
      setSkillsList(await json("skills"));
    } catch {
      // Ignore transient refresh failure; drawer open will surface errors explicitly.
    }
  }

  async function loadSkillDetail(slug: string): Promise<SkillDetail> {
    return await json("skills/" + encodeURIComponent(slug));
  }

  async function saveSkill(
    slug: string,
    payload: SkillPayload,
  ): Promise<SkillDetail> {
    const updated: SkillDetail = await (
      await api("skills/" + encodeURIComponent(slug), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      })
    ).json();
    setSkillsList((current) => {
      const summary: SkillSummary = {
        slug: updated.slug,
        title: updated.title,
        trigger: updated.trigger,
        executor: updated.executor,
        updated_at: updated.updated_at,
      };
      return [summary, ...current.filter((item) => item.slug !== slug)];
    });
    setToast({ message: tr("已保存 Skill「{0}」", updated.title) });
    return updated;
  }

  async function deleteSkill(slug: string, title: string): Promise<void> {
    await api("skills/" + encodeURIComponent(slug), { method: "DELETE" });
    await refreshSkills();
    setToast({ message: tr("已删除 Skill「{0}」", title) });
  }

  async function togglePluginSkill(slug: string, enabled: boolean): Promise<SkillDetail> {
    const updated: SkillDetail = await (
      await api("skills/" + encodeURIComponent(slug) + "/toggle", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      })
    ).json();
    await refreshSkills();
    setToast({
      message: tr("{0}插件 Skill「{1}」", enabled ? tr("已启用") : tr("已停用"), updated.title),
    });
    return updated;
  }

  async function clonePluginSkill(slug: string): Promise<SkillDetail> {
    const created: SkillDetail = await (
      await api("skills/" + encodeURIComponent(slug) + "/clone", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      })
    ).json();
    await refreshSkills();
    setToast({ message: tr("已复制为自定义 Skill「{0}」", created.title) });
    return created;
  }

  async function deleteBriefingWiki(pageId: number): Promise<boolean> {
    try {
      await api("wiki/" + pageId, { method: "DELETE" });
      setTurns((current) => removeWikiFromBriefings(current, pageId));
      void refreshLibrary().catch(() => {});
      return true;
    } catch {
      return false;
    }
  }

  async function rollbackBriefingWiki(sha: string): Promise<boolean> {
    try {
      await api("dreaming/wiki/rollback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sha }),
      });
      setTurns((current) => clearWikiCurationFromBriefings(current, sha));
      void refreshLibrary().catch(() => {});
      void refreshChat().catch(() => {});
      setToast({ message: tr("已回滚昨夜 Wiki 整理") });
      return true;
    } catch {
      return false;
    }
  }

  const libraryRequest = useRef(0);
  const libraryApplied = useRef(0);
  async function refreshLibrary() {
    const sequence = ++libraryRequest.current;
    const generation = authGeneration.current;
    const [next, brief, todoData] = await Promise.all([
      json("spaces?include_archived=1"),
      json("briefing"),
      json("tasks?status=all").catch(() => null),
    ]);
    if (generation !== authGeneration.current || sequence <= libraryApplied.current) return;
    libraryApplied.current = sequence;
    setSpaces(next);
    if (Array.isArray(todoData)) setTodos(todoData);
    setCards((brief.cards as Card[]).flatMap((card) => {
      if (card.kind === "echo") return [];
      if (card.kind !== "rhythm") return [card];
      return card.health_tags?.length ? [{ ...card, text: card.health_tags.join(" · ") }] : [];
    }));
    if (typeof brief.date === "string" && brief.date) setBriefingDate(brief.date);
    setHasMorningSchedule(Boolean(brief.morning_enabled));
    setMorningTime(brief.morning_enabled ? brief.morning_briefing?.scheduled_at ?? null : null);
    if (brief.dreaming) syncDreamStatus(brief.dreaming);
  }

  async function resolveProposal(id: string, action: ProposalResolution["action"]) {
    if (proposalPending.current) return false;
    proposalPending.current = true;
    setResolvingProposal({ id, action });
    setError("");
    const generation = authGeneration.current;
    try {
      const response = await api("proposals/" + encodeURIComponent(id) + "/resolve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action }),
      });
      const result = await response.json();
      if (generation !== authGeneration.current) return false;
      setTurns((current) => removeProposalFromBriefings(current, id));
      if (action === "accept") {
        refreshMemoryPreferences();
      }
      const updates = await Promise.allSettled([
        refreshDreams(),
        result.space ? load() : refreshLibrary(),
        refreshSkills(),
      ]);
      if (generation !== authGeneration.current) return false;
      if (updates.some((update) => update.status === "rejected")) {
        setError(tr("提案已处理，部分数据刷新失败。请重新打开「Dreaming 记忆」查看。"));
      }
      return true;
    } catch (e) {
      if (generation === authGeneration.current) {
        setError(requestError(e));
      }
      return false;
    } finally {
      proposalPending.current = false;
      setResolvingProposal(null);
    }
  }

  async function request(
    path: string,
    method = "GET",
    body?: object,
    onError = (message: string) => setError(message),
  ) {
    try {
      const response = await api(path, {
        method,
        headers: body ? { "Content-Type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
      });
      const result =
        response.status === 204 ? { ok: true } : await response.json();
      if (method !== "GET" && path !== "spaces/suggest") {
        if (path.startsWith("spaces") || result?.space) {
          if (
            category &&
            path === "spaces/" + encodeURIComponent(category) &&
            (method === "DELETE" || result.archived)
          ) {
            go("主会话");
          }
          await load();
        } else {
          await refreshLibrary();
          if (path.startsWith("tasks")) {
            setTodos(await json("tasks?status=all"));
          }
          if (path.startsWith("skills")) {
            await refreshSkills();
          }
        }
      }
      return result;
    } catch (e) {
      onError(requestError(e));
    }
  }
  async function spaceRequest(
    path: string,
    action: string,
    method: string,
    body?: object,
    onError = (message: string) => setToast({ message }),
  ) {
    if (spaceActionPending.current) return;
    spaceActionPending.current = true;
    setSpaceAction(action);
    try {
      return await request(path, method, body, onError);
    } finally {
      spaceActionPending.current = false;
      setSpaceAction("");
    }
  }
  const visit: Visit = (d) => {
    if ("wikiPage" in d) {
      openWiki({ kind: "page", id: d.wikiPage });
      return;
    }
    if (panel !== "Dreaming 记忆") open("Dreaming 记忆");
    dreamJump.pending.current = Boolean(d.dreamDay);
    requestedDreamDay.current = d.dreamDay;
    if (panel === "Dreaming 记忆" && d.dreamDay && !dreams.some(entry => entry.day === d.dreamDay)) {
      void refreshDreams().catch(() => {});
    }
    setDreamDetailsOpen(Boolean(d.dreamDay));
    setDest(d);
    drawerBody.current?.scrollTo(0, 0);
  };
  const openMemoryConflicts = (dreamDay: string, briefingDay?: string) => visit({
    tab: "记忆", dreamDay, focus: "conflicts", history: briefingDay ? { date: briefingDay } : undefined,
  });
  function keepDraftOrFill(prompt: string) {
    if (!draft) setDraft(prompt);
    else setToast({ message: tr("已为你保留当前草稿") });
    input.current?.focus();
  }
  async function load() {
    const generation = authGeneration.current;
    const revision = chatRevision.current;
    const initialLanguages = getLanguages();
    try {
      let page = await json("messages?view=history");
      if (generation !== authGeneration.current) return;
      if (page.settings?.ui_locale && initialLanguages === getLanguages()) {
        await setLanguages(page.settings).catch(() => setToast({ message: tr("页面加载失败，请重试") }));
        if (generation !== authGeneration.current) return;
      }
      setStats(page);
      if (revision === chatRevision.current) {
        for (const turn of page.messages as Turn[]) {
          if (turn.steer_status === "done" || turn.steer_status === "merged") settledChatIds.current.add(turn.id);
        }
        const cursor = snapshotCursor(page);
        liveChatRef.current = cursor;
        setLiveChat(cursor);
        setTurns((current) => snapshotTurns(current, page));
      }
      if (workbenchSession.current.signal.aborted) workbenchSession.current = new AbortController();
      setLocked(false);
      setError("");
      setIndexing(true);
      await refreshLibrary();
      const pages: Turn[][] = [];
      while (page.messages.length === 100) {
        page = await json(
          "messages?view=history&before=" + page.messages[0].id,
        );
        pages.push(page.messages);
      }
      const earlier = pages.reverse().flat();
      if (earlier.length) setTurns((current) => mergeHistoryTurns(current, earlier));
    } catch (e) {
      setError(requestError(e));
    } finally {
      setIndexing(false);
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function refreshQuotas(silent = false) {
    if (!silent) setQuotasLoading(true);
    try {
      const data = await json("quotas");
      setQuotas(data);
    } catch {
      setQuotas((prev) => prev ?? {});
    } finally {
      if (!silent) setQuotasLoading(false);
    }
  }

  const accounts = useConnections(
    api,
    async () => {
      const current = await json("messages");
      setStats(current);
      await refreshQuotas(false);
    },
    panel === "模型与额度",
  );
  const refreshChat = useCallback(async () => {
    chatRefresh.current?.abort();
    const request = new AbortController();
    chatRefresh.current = request;
    const journal: AppEvent[] = [];
    chatJournal.current = journal;
    try {
      const page: ChatPage = await (await api("messages?view=history", { signal: request.signal })).json();
      if (request.signal.aborted) return;
      let cursor = snapshotCursor(page);
      for (const turn of page.messages) {
        if (turn.steer_status === "done" || turn.steer_status === "merged") settledChatIds.current.add(turn.id);
      }
      const reconciliation = reconcile(page, journal);
      cursor = reconciliation.cursor;
      liveChatRef.current = cursor;
      setLiveChat(cursor);
      setStoppingId((current) => current === cursor.id ? current : undefined);
      setTurns(reconciliation.apply);
    } catch {
      // Global event reconnect and foreground refresh also reconcile the saved state.
    } finally {
      if (chatJournal.current === journal) chatJournal.current = null;
    }
  }, [api]);

  function updateTopicsInDreams(id: number, update: (item: DreamTopicItem) => DreamTopicItem) {
    setDreams((entries) => entries.map((entry) => entry.report ? {
      ...entry, report: { ...entry.report, topics: entry.report.topics.map((item) => item.topic_id === id ? update(item) : item) },
    } : entry));
  }

  function writeTopicChange(path: string, method: string, body: object, id: number, apply: (result: SpaceTopic) => void) {
    const generation = authGeneration.current;
    return queueTopicChange(topicRequests.current, id, async () => {
      if (generation !== authGeneration.current) return false;
      try {
        const result = await (await api(path, {
          method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        })).json();
        if (generation !== authGeneration.current) return false;
        apply(result);
        setTopicDataRevision((revision) => revision + 1);
        if (panelRef.current === "Dreaming 记忆") void refreshDreams().catch(() => {});
        return true;
      } catch {
        return false;
      }
    });
  }

  const updateTopic: UpdateTopic = (id, patch) => writeTopicChange("topics/" + id, "PATCH", patch, id, (updated) => {
    const actions = patch.status && updated.status !== "active" ? { next_actions: [], next_action_items: [] } : {};
    spaceResource.update((current) => ({
      ...current,
      topics: current.topics.map((item) => item.id === id ? { ...item, ...updated, ...actions } : item),
    }));
    detailResource.update((item) => item.id === id ? { ...item, ...updated, ...actions } : item);
    setTurns((current) => current.map((turn) => turn.topic_id === id ? {
      ...turn, topic_title: updated.title, topic_status: updated.status,
    } : turn));
    if (patch.status) {
      const { status, wait_state, wait_note, last_activity_at } = updated;
      updateTopicsInDreams(id, (item) => ({ ...item, status, wait_state, wait_note, last_activity_at, ...actions }));
      setTurns((current) => updateTopicsInBriefings(current, id, (item) => ({
        ...item, status, wait_state, wait_note, done: status !== "active", ...actions,
      })));
      if (updated.status === "done" || updated.status === "paused") {
        setToast({ message: topicStatusLabels[updated.status], undo: () => {
          setToast(undefined);
          void updateTopic(id, { status: "active", status_locked: false }).then((ok) => {
            if (!ok) setToast({ message: tr("恢复失败，请重试") });
          });
        } });
      }
    }
  });

  const dismissTopicAction: DismissTopicAction = (id, text) => writeTopicChange(
    "topics/" + id + "/dismiss-action", "POST", { text }, id, () => {
      const remove = <T extends TopicFollowupFields>(item: T): T => ({
        ...item,
        next_actions: item.next_actions?.filter((action) => action !== text),
        next_action_items: item.next_action_items?.filter((action) => action.text !== text),
      });
      updateTopicsInDreams(id, remove);
      detailResource.update((item) => item.id === id ? remove(item) : item);
      spaceResource.update((current) => ({
        ...current, topics: current.topics.map((item) => item.id === id ? remove(item) : item),
      }));
      setTurns((current) => updateTopicsInBriefings(current, id, remove));
    },
  );

  async function stopChat(id: number) {
    setStoppingId(id);
    try {
      await api(`chat/${id}/cancel`, { method: "POST" });
    } catch (e) {
      setStoppingId(undefined);
      setError(requestError(e));
      void refreshChat();
    }
  }

  useEffect(() => {
    if (!ready) return;
    const onVisible = () => {
      if (document.visibilityState === "visible") void refreshChat();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("online", onVisible);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("online", onVisible);
      chatRefresh.current?.abort();
    };
  }, [ready, refreshChat]);

  useEffect(() => {
    if (!ready || !eventsOffline) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refreshChat();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [ready, eventsOffline, refreshChat]);

  useEffect(() => {
    if (!ready) return;
    const messageRequests = new Map<number, object>();
    let briefingRefresh: number | undefined;
    const refreshMessage = (id: number) => {
      const generation = authGeneration.current;
      const request = {};
      messageRequests.set(id, request);
      json("messages/" + id).then((updated: Turn) => {
        if (generation !== authGeneration.current || messageRequests.get(id) !== request) return;
        setTurns((current) => mergeMessageUpdate(current, updated, liveChatRef.current.id, !archive || Boolean(updated.archived)));
      }).catch((error) => {
        if (error.status === 404 && generation === authGeneration.current && messageRequests.get(id) === request) {
          setTurns(current => current.filter(turn => turn.id !== id || !turn.filed));
        }
      }).finally(() => {
        if (messageRequests.get(id) === request) messageRequests.delete(id);
      });
    };
    const unsubscribe = subscribeEvents((event) => {
      const { type, id, turn } = event;
      // Ignore draft frames from older servers during rolling upgrades.
      if (type === "chat_delta") return;
      if (type === "restart_deferred") setToast({ message: tr("已推迟重启，继续聊天") });
      if (type.startsWith("chat_")) {
        const target = event.to_id ?? id;
        if ((type === "chat_started" || type === "chat_steered") &&
            typeof target === "number" && settledChatIds.current.has(target)) return;
        if (type === "chat_done" && turn?.steer_status === "done") settledChatIds.current.add(turn.id);
        for (const mergedId of event.merged_ids ?? []) settledChatIds.current.add(mergedId);
        chatRevision.current++;
        chatJournal.current?.push(event);
        const previous = liveChatRef.current;
        const next = chatCursorAfter(previous, event);
        liveChatRef.current = next;
        if (previous !== next) setLiveChat(next);
        setTurns((current) => applyChatEvent(current, previous, event));
        if (type === "chat_steered") {
          if (event.reply_media_omitted) setToast({ message: tr("回复最多保留 4 张图片，本次合并已达到上限。") });
          setStoppingId((current) => current === event.from_id ? event.to_id : current);
          setApprovals((current) => current.map((item) =>
            item.scope_type === "main_chat" && item.message_id === event.from_id
              ? { ...item, message_id: event.to_id! } : item,
          ));
        }
        if (type === "chat_done") {
          setStoppingId((current) => current === id ? undefined : current);
          void refreshLibrary().catch(() => {});
          json("chat/stats").then(setStats).catch(() => {});
        }
        const tasks = event.subtask ? [event.subtask] : turn?.subtasks;
        if (tasks?.length) queue.merge(tasks, true);
        const approval = event.approval_required ?? event.approval_resolved;
        if (approval) setApprovals((current) => upsertApproval(current, approval));
        if (event.compacted) {
          setToast({ message: tr("上下文较长，已自动压缩早期 {0} 轮摘要", event.compacted.source_count) });
          void refreshContext().catch(() => {});
        }
      }
      if (type === "providers") json("chat/stats").then(setStats).catch(() => {});
      if (type === "offline") setEventsOffline(true);
      if (type === "sync") {
        setEventsOffline(false);
        void refreshChat();
        void refreshContext().catch(() => {});
      }
      if (type === "sync" || type === "quotas" || type === "chat_done") void refreshQuotas(true);
      if (type === "sync" || type === "skills" || type === "plugins") {
        if (panelRef.current === "Dreaming 记忆") {
          void refreshSkills();
        }
      }
      if (type === "sync" || type === "briefing" || type === "topics") {
        void refreshLibrary().catch(() => {});
        if (panelRef.current === "定时任务") {
          void refreshSchedules().catch(() => {});
        }
        if (panelRef.current === "Dreaming 记忆") {
          void refreshDreams().catch(() => {});
        }
      }
      if ((type === "sync" || type === "dreaming") && !manualDreamingRef.current) {
        json("dreaming/status").then(syncDreamStatus).catch(() => {});
      }
      if (type === "message" && typeof id === "number") refreshMessage(id);
      if (type === "briefing" || type === "sync") {
        window.clearTimeout(briefingRefresh);
        briefingRefresh = window.setTimeout(() => briefingTurnIds.current.forEach(refreshMessage), 100);
      }
    });
    return () => {
      window.clearTimeout(briefingRefresh);
      messageRequests.clear();
      unsubscribe();
    };
  }, [archive, ready, refreshChat, refreshContext, subscribeEvents]);

  useEffect(() => {
    if (dreamPhase !== "done") {
      setDreamLeaving(false);
      return;
    }
    const fadeTimer = window.setTimeout(() => setDreamLeaving(true), 3900);
    const hideTimer = window.setTimeout(() => {
      setDreamPhase("idle");
      setDreamLeaving(false);
    }, 4200);
    return () => {
      window.clearTimeout(fadeTimer);
      window.clearTimeout(hideTimer);
    };
  }, [dreamPhase, dreamStatus.finished_at]);

  const hasChatThread = chat && !locked && active.length > 0;
  useLayoutEffect(() => {
    if (!hasChatThread || !feed.current || !thread.current) {
      setShowReturnButton(false);
      return;
    }
    const initialId = targetRef.current ? "turn" + targetRef.current : undefined;
    const controller = installChatScroll(
      feed.current,
      thread.current,
      setShowReturnButton,
      initialId ? { initialTargetId: initialId } : undefined,
    );
    chatScroll.current = controller;
    return () => {
      controller.dispose();
      chatScroll.current = null;
    };
  }, [hasChatThread]);

  useLayoutEffect(() => {
    if (view !== "主会话" && feed.current) feed.current.scrollTop = 0;
  }, [view]);

  useEffect(() => {
    if (!target || view !== "主会话") return;
    const idx = active.findIndex((turn) => turn.id === target);
    if (idx < 0) {
      // Target is not yet in active: if initial pagination is still running, wait for it;
      // otherwise fetch the single turn on demand (e.g. an older or filed record).
      if (indexing || fetchedMissingTargetRef.current === target) return;
      fetchedMissingTargetRef.current = target;
      const targetId = target;
      const generation = authGeneration.current;
      void json("messages/" + targetId)
        .then((fetched: Turn) => {
          if (generation !== authGeneration.current || targetRef.current !== targetId) return;
          if (fetched.filed) {
            setSearchDetail({ kind: "message", id: String(targetId), label: tr("已归档原话") });
            setTarget(undefined);
            return;
          }
          setTurns((current) => {
            if (current.some((item) => item.id === fetched.id)) return current;
            return [...current, fetched].sort((a, b) => a.id - b.id);
          });
        })
        .catch(() => {
          if (generation === authGeneration.current && targetRef.current === targetId) {
            setTarget(undefined);
          }
        });
      return;
    }
    const neededLimit = active.length - idx;
    if (neededLimit > limit) {
      setLimit(Math.max(100, neededLimit));
      return;
    }
    const elementId = "turn" + target;
    const behavior: ScrollBehavior = matchMedia("(prefers-reduced-motion:reduce)").matches
      ? "instant"
      : "smooth";
    if (scrolledTargetRef.current !== target) {
      const scrolled = chatScroll.current?.scrollToTurn(elementId, behavior);
      if (scrolled) {
        scrolledTargetRef.current = target;
      } else {
        const item = document.getElementById(elementId);
        if (item) {
          item.scrollIntoView({ block: "center", behavior });
          scrolledTargetRef.current = target;
        }
      }
    }
    const timer = window.setTimeout(() => {
      setTarget((cur) => (cur === target ? undefined : cur));
      if (scrolledTargetRef.current === target) scrolledTargetRef.current = undefined;
    }, 1700);
    return () => window.clearTimeout(timer);
  }, [target, view, active, limit, indexing, hasChatThread]);

  const { go, writePluginHash, workspaceHash, writeWorkspaceHash, write: writeViewHistory, allow: canNavigate } =
    useAppHistory(view, pluginNavigationGuard, (next, id) => {
      dismissDialog(drawer.current);
      showView(next, id);
    }, workspaceNav, {
      guard: wikiNavigationGuard,
      matches: hash => !!parseWikiHash(hash),
      restore: hash => setWikiRoute(parseWikiHash(hash) ?? { kind: "home" }),
      open: () => openWiki({ kind: "home" }),
    });

  function openThemeHub(pluginId?: string, tab: "installed" | "market" = "installed") {
    const hash = pluginId ? `#plugins/${encodeURIComponent(pluginId)}` : "#plugins";
    if (!canNavigate(hash)) return;
    writePluginHash(hash);
    showView("插件", undefined, tab);
  }

  function workbenchLink(pluginId: string, hash?: string) {
    return workspaceNav?.find(slot => slot.plugin_id === pluginId && ownWorkbenchHash(slot.route_hash, hash)) ? hash : undefined;
  }

  function openWorkbenchLink(pluginId: string, hash?: string) {
    const link = workbenchLink(pluginId, hash);
    if (link) go(link);
  }

  const [taskMount, setTaskMount] = useState<{ element: HTMLElement; rows: Subtask[]; pluginId: string }>();
  const workbenchActions: WorkbenchActions = {
    renderSubtasks(element, items) {
      if (!workspaceSlot || !Array.isArray(items)) throw Error("无法显示任务");
      const pluginId = workspaceSlot.plugin_id;
      const rows = items.filter((item): item is Subtask => {
        const task = item as Partial<Subtask> | null;
        return !!task && Number.isSafeInteger(task.id) && typeof task.title === "string"
          && typeof task.owner === "string" && task.owner.startsWith(pluginId + "/");
      });
      const mount = { element, rows, pluginId };
      setTaskMount(mount);
      return () => setTaskMount(active => active === mount ? undefined : active);
    },
    compose(value) {
      if (!go("主会话")) return;
      const next = offerPluginCompose(draft, pluginDraft, value, files.length > 0 || !!quote);
      setDraft(next.draft);
      setPluginDraft(next.state);
      requestAnimationFrame(() => input.current?.focus());
    },
    writeHash: writeWorkspaceHash,
    openHostRoute(target) {
      if (target.kind === "main_chat") go("主会话", target.message_id);
      else if (target.kind === "wiki") openWiki(target.page_id ? { kind: "page", id: target.page_id } : { kind: "home" });
      else if (workspaceSlot) {
        const hash = `#plugins/${encodeURIComponent(workspaceSlot.plugin_id)}`;
        if (canNavigate(hash)) {
          writePluginHash(hash);
          showView("插件");
        }
      }
    },
    async openView(viewId, params, signal) {
      if (!workspacePlugin?.views?.some(meta => meta.id === viewId && meta.ready && meta.enabled)) throw Error(tr("看板未启用"));
      const card = await renderPluginView(workspacePlugin.manifest.id, viewId, params, { surface: "briefing_drawer", signal });
      signal.throwIfAborted();
      setDetailViewError("");
      setDetailViewLoading(false);
      const rendered = { ...card, live_render: true, rendered: true };
      setDetailViewCard(rendered);
      signal.addEventListener("abort", () => setDetailViewCard(current => current === rendered ? null : current), { once: true });
    },
    toast: (message, tone) => setToast({ message, tone }),
  };

  function choosePluginCompose(choice: ComposeChoice) {
    const next = resolvePluginCompose(draft, pluginDraft, choice);
    setDraft(next.draft);
    setPluginDraft(next.state);
    input.current?.focus();
  }

  function openQuickSearch() {
    setQuickScope(view === "Wiki" ? "wiki" : "all");
  }

  function openSearchItem(item: QuickItem | MentionRef) {
    if (item.kind === "skill") { setSearchDetail({ ...item, kind: "skill" }); return; }
    const id = Number(item.id);
    if (!Number.isSafeInteger(id) || id <= 0) return;
    if (item.kind === "topic") go(topicHash(id, item.space_slug ? { space: item.space_slug } : {}));
    else if (item.kind === "wiki") openWiki({ kind: "page", id });
    else if (item.kind === "subtask") {
      open("子任务");
      setTaskFilter("all");
      setTaskFocus(id);
    } else if ("filed" in item && item.filed) setSearchDetail({ ...item, kind: "message" });
    else go("主会话", id);
  }

  function focusComposer() {
    requestAnimationFrame(() => input.current?.focus({ preventScroll: true }));
  }

  function quoteIntoChat(id: number, text: string) {
    if (!go("主会话")) return;
    setSearchDetail(undefined);
    setQuote({ reply_to: id, quoted_role: "user", quoted_text: text || tr("这条对话") });
    focusComposer();
  }

  function quoteSearchItem(item: QuickItem) {
    if (item.kind === "message") { quoteIntoChat(Number(item.id), item.label); return; }
    if (!isMention(item)) return;
    const duplicate = mentions.some(ref => mentionKey(ref) === mentionKey(item));
    if (!duplicate && mentions.length >= MENTION_LIMIT) {
      setToast({ message: tr("最多引用 5 项，请先移除一项。") });
      return;
    }
    if (!go("主会话")) return;
    if (!duplicate) {
      const { kind, id, label, space_slug } = item;
      setMentions(current => [...current, { kind, id, label, space_slug }]);
    }
    focusComposer();
  }

  function followDoctorAction(area: DoctorArea) {
    setDoctorOpen(false);
    if (area === "network") {
      dismissDialog(drawer.current);
      setDevicesOpen(true);
      return;
    }
    setDevicesOpen(false);
    if (area === "models") {
      open("模型与额度");
      requestAnimationFrame(() => revealSetting("limits"));
    } else if (area === "memory") open("Dreaming 记忆");
    else if (area === "plugins") {
      dismissDialog(drawer.current);
      go("插件");
    }
  }

  function openWiki(route: WikiRoute, replace = false) {
    const hash = wikiHash(route);
    if (!canNavigate(hash)) return false;
    dismissDialog(drawer.current);
    writeViewHistory("Wiki", hash, replace);
    setWikiRoute(route);
    if (view !== "Wiki") showView("Wiki");
    else setMobile(false);
    return true;
  }

  function selectPalette(key: string) {
    appearance.select(key);
    if (appearance.baseline) appearance.exitBaseline();
  }

  function showView(next: View, id?: number, themeTab?: PluginHubNavigation["themeTab"]) {
    setMobile(false);
    setHubNavigation(next === "插件" ? { themeTab } : undefined);
    const restoredSearch = topicRoute && listSource.current?.space === next ? listSource.current.search : "";
    setSearch(restoredSearch);
    setTopicSearch(restoredSearch.trim());
    setFilter("");
    const index = id ? active.findIndex((turn) => turn.id === id) : -1;
    setLimit(index >= 0 ? Math.max(100, active.length - index) : 100);
    scrolledTargetRef.current = undefined;
    fetchedMissingTargetRef.current = undefined;
    setView(next);
    setTarget(id);
  }

  const schedulesRequest = useRef(0);
  async function refreshSchedules() {
    const sequence = ++schedulesRequest.current;
    const generation = authGeneration.current;
    try {
      const nextJobs = await json("schedules");
      if (sequence === schedulesRequest.current && generation === authGeneration.current) {
        setJobs(nextJobs);
        setSchedulesFailed(false);
      }
    } catch (error) {
      if (sequence === schedulesRequest.current && generation === authGeneration.current) {
        setSchedulesFailed(true);
        setScheduleJump(false);
      }
      throw error;
    } finally {
      if (sequence === schedulesRequest.current && generation === authGeneration.current) {
        setSchedulesLoaded(true);
      }
    }
  }

  async function changeWatch(path: string, method: "POST" | "PATCH", body?: object) {
    const generation = authGeneration.current;
    const updated: ScheduleRow & { watch?: WatchJob["watch"] } = await (await api(path, {
      method, ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
    })).json();
    if (generation !== authGeneration.current) throw new Error(tr("登录已失效"));
    setJobs(current => {
      if (updated.watch) {
        const row: WatchJob = { ...updated, kind: "custom_watch", watch: updated.watch };
        return [...current.filter(job => job.id !== row.id), row].sort((a, b) => a.at.localeCompare(b.at) || a.id - b.id);
      }
      // Manual checks return the parent row and final disposition, not the watch spec.
      return current.map(job => job.id === updated.id && job.kind === "custom_watch"
        ? { ...job, last_run: updated.last_run, result: updated.result } : job);
    });
    void refreshSchedules().catch(() => {});
    return updated;
  }

  async function removeWatch(id: number) {
    const generation = authGeneration.current;
    await api(`schedules/${id}`, { method: "DELETE" });
    if (generation !== authGeneration.current) throw new Error(tr("登录已失效"));
    setJobs(current => current.filter(job => job.id !== id));
    void refreshSchedules().catch(() => {});
  }

  const watchHistory = useCallback(async (id: number, signal: AbortSignal): Promise<WatchRun[]> =>
    json(`schedules/${id}/runs`, signal), [json]);

  async function saveDeliverySettings(patch: DeliveryPatch) {
    const generation = authGeneration.current;
    const updated: DeliveryPreferences = await (await api("settings", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch),
    })).json();
    if (generation !== authGeneration.current) throw new Error(tr("登录已失效"));
    setStats(current => generation === authGeneration.current && current?.settings
      ? { ...current, settings: { ...current.settings, ...deliveryValues(updated) } } : current);
  }

  useEffect(() => {
    if (panel !== "定时任务" || scheduleView !== "routines" || !scheduleJump || !schedulesLoaded) return;
    const input = morningSchedule.current?.querySelector("input");
    input?.scrollIntoView({ block: "nearest" });
    input?.focus({ preventScroll: true });
    setScheduleJump(false);
  }, [panel, scheduleView, scheduleJump, schedulesLoaded]);

  useEffect(() => {
    if (panel !== "Dreaming 记忆" || !proposalJump || !briefingDetails.current) return;
    briefingDetails.current.scrollIntoView({ block: "start" });
    briefingDetails.current.focus({ preventScroll: true });
    setProposalJump(false);
  }, [panel, proposalJump, cards]);

  async function refreshPanel(next: Panel) {
    if (next === "子任务") {
      const page = await json("subtasks?limit=100&include_result_turn=true");
      queue.merge(page.items, true);
      return;
    }
    if (next === "模型与额度") {
      setStats(await json("messages"));
    } else {
      await refreshSchedules();
      if (next === "Dreaming 记忆") {
        setSkillsLoading(true);
        try {
          const [, todoData, skillData] = await Promise.all([
            refreshDreams(),
            json("tasks?status=all"),
            json("skills"),
          ]);
          await refreshLibrary();
          setTodos(todoData);
          setSkillsList(skillData);
        } finally {
          setSkillsLoading(false);
        }
      }
    }
  }

  function open(next: Panel) {
    setTaskFocus(undefined);
    dreamJump.pending.current = false;
    requestedDreamDay.current = undefined;
    setScheduleJump(false);
    setProposalJump(false);
    setDreamDetailsOpen(false);
    setMobile(false);
    setPanel(next);
    if (next === "定时任务") {
      setScheduleView("watches");
      setSchedulesLoaded(false);
      setSchedulesFailed(false);
    }
    if (next === "模型与额度") {
      setUsageRefreshKey((k) => k + 1);
    }
    setDest({ tab: "记忆" });
    setError("");
    refreshPanel(next).catch((e) => setError(requestError(e)));
  }

  async function compactNow() {
    if (compacting || busy) return;
    const generation = authGeneration.current;
    const write = ++contextWriteRequest.current;
    contextRequest.current++;
    setCompacting(true);
    try {
      const res: { state?: ContextState; message: string } = await (
        await api("context/compact", { method: "POST" })
      ).json();
      if (generation !== authGeneration.current) return;
      contextRequest.current++;
      if (res.state && write === contextWriteRequest.current) {
        setStats((prev) =>
          generation === authGeneration.current && write === contextWriteRequest.current && prev
            ? { ...prev, context_state: res.state } : prev,
        );
      }
      if (write === contextWriteRequest.current) setToast({ message: res.message || tr("上下文已压缩") });
      else void refreshContext().catch(() => {});
    } finally {
      setCompacting(false);
    }
  }

  function locateLooseEnd(id: number) {
    if (go("主会话", id)) dismissDialog(drawer.current);
  }

  function fillFollowup(value: { quote: Quote; draft: string }, replace = false) {
    if (!go("主会话")) return false;
    dismissDialog(drawer.current);
    composeOccupied.current = true;
    if (replace) {
      replaceFiles([]);
      setMentions([]);
      setPluginDraft({});
    }
    setFollowupDraft(undefined);
    setQuote(value.quote);
    setDraft(value.draft);
    requestAnimationFrame(() => input.current?.focus({ preventScroll: true }));
    return true;
  }

  const actOnLooseEnd: ActOnLooseEnd = async (id, action) => {
    const requests = looseEndRequests.current;
    if (requests.has(id)) return;
    requests.add(id);
    const generation = authGeneration.current;
    try {
      const result: LooseEndResult = await postJson(`loose-ends/${id}/action`, { action });
      if (generation !== authGeneration.current) return;
      setTurns(current => updateLooseEndInBriefings(current, result.item));
      if (action === "continue" && result.quote) {
        const continuation = { quote: result.quote, draft: result.draft };
        if (!composeOccupied.current && !voiceDraftBusy.current && fillFollowup(continuation)) return;
        setFollowupDraft(continuation);
        if (go("主会话")) dismissDialog(drawer.current);
      } else if (action === "done" || action === "dismiss") {
        setToast({ scope: "followup", message: action === "done" ? tr("已标为处理完毕") : tr("以后不再提醒这件事"), undo: () => {
          setToast(undefined);
          void actOnLooseEnd(id, "reopen").catch(error => {
            if (generation === authGeneration.current) setToast({ scope: "followup", message: (error as Error).message });
          });
        } });
      } else if (action === "todo") {
        void refreshLibrary().catch(() => {});
        setToast({ scope: "followup", message: tr("已建为待办") });
      }
    } catch (error) {
      if ((error as { status?: number }).status === 409) void refreshChat();
      throw error instanceof TypeError ? new Error(tr("暂时没能确认，请重试")) : error;
    } finally {
      requests.delete(id);
    }
  };

  async function saveContextSettings(patch: { context_rotate_max_tokens: number | null; context_idle_rotate_hours: number }) {
    const generation = authGeneration.current;
    const write = ++contextWriteRequest.current;
    const settingsRequest = ++contextSettingsRequest.current;
    contextRequest.current++;
    const result: Settings & { context_state: ContextState } = await (
      await api("settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      })
    ).json();
    if (generation !== authGeneration.current) return;
    contextRequest.current++;
    setStats((prev) => generation === authGeneration.current && prev ? {
      ...prev,
      settings: settingsRequest === contextSettingsRequest.current ? result : prev.settings,
      context_state: write === contextWriteRequest.current ? result.context_state : prev.context_state,
    } : prev);
    if (settingsRequest === contextSettingsRequest.current) setToast({ message: tr("上下文设置已保存") });
    if (write !== contextWriteRequest.current) void refreshContext().catch(() => {});
  }

  async function choose(key: ProviderKey, selectedModel?: string) {
    const patch: Record<string, string | Record<string, string>> = { main_provider: key };
    if (selectedModel && resolveProviderMeta(key, stats?.providers).multiModel) {
      if (stats?.providers?.[key]) patch.provider_models = { [key]: selectedModel };
      else patch[key + "_model"] = selectedModel;
    }
    const ok = await mutate("settings", patch, "PUT");
    if (ok) {
      setDismissedHandoffId(undefined);
      if (!active.length) {
        const meta = resolveProviderMeta(key, stats?.providers);
        const fmt = selectedModel
          ? displayModel(key, selectedModel)
          : null;
        const label =
          fmt && fmt.raw !== "default"
            ? `${fmt.channel || meta.name} · ${fmt.title}${fmt.tier ? " " + fmt.tier : ""}`
            : meta.name;
        setToast({ message: tr("已切换至 {0}", label) });
      }
    }
  }

  async function mutate(path: string, body?: object, method = "PATCH", fromMorningBriefing = false) {
    const generation = authGeneration.current;
    if (!fromMorningBriefing) {
      setChanging(true);
      setError("");
    }
    try {
      const response = await api(path, {
        method,
        headers: body ? { "Content-Type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
      });
      if (path.startsWith("messages")) {
        const changed: Turn = await response.json();
        setTurns((current) =>
          current.map((t) => (t.id === changed.id ? changed : t)),
        );
        await refreshLibrary();
        if (panel === "Dreaming 记忆") {
          setTodos(await json("tasks?status=all"));
        }
      } else if (path.startsWith("subtasks/")) {
        queue.merge([await response.json()], true);
      } else if (path === "subtasks" && method === "POST") {
        const created: Subtask = await response.json();
        queue.merge([created], true);
        // Fetch linked turn so main session shows it immediately
        const page = await json("messages?view=active");
        setStats(page);
        setTurns((current) => {
          const byId = new Map(current.map((t) => [t.id, t]));
          for (const t of page.messages) byId.set(t.id, t);
          return Array.from(byId.values()).sort((a, b) => a.id - b.id);
        });
      } else if (path.startsWith("tasks/")) {
        const res = await response.json();
        if (generation !== authGeneration.current) return false;
        if (res.turn) {
          setTurns((current) => mergeMessageUpdate(current, res.turn, liveChatRef.current.id));
        }
        detailResource.update((item) => {
          if (!item.todos.some((todo) => todo.message_id === res.id)) return item;
          const todos = item.todos.map((todo) => todo.message_id === res.id ? { ...todo, status: res.status } : todo);
          return { ...item, todos, open_todo_count: todos.filter((todo) => todo.status === "todo").length };
        });
        setTodos((current) =>
          current.map((item) =>
            item.id === res.id ? { ...item, status: res.status } : item,
          ),
        );
        void refreshLibrary().catch(() => {});
      } else if (path === "settings") {
        await response.json();
        setStats(await json("messages"));
      } else if (panel) {
        await refreshPanel(panel);
      }
      if (path === "tasks" || path.startsWith("schedules")) await refreshLibrary();
      return true;
    } catch (e) {
      if (!fromMorningBriefing) setError(requestError(e));
      return false;
    } finally {
      if (!fromMorningBriefing) setChanging(false);
    }
  }

  async function change(t: Turn, patch: { domain?: Scene | ""; filed?: boolean }) {
    const path = "messages/" + t.id;
    if (await mutate(path, patch)) {
      const nextDomain = patch.domain;
      const changingDomain = nextDomain !== undefined;
      const prevDomain = t.archived && t.domain ? t.domain : "";
      setToast({
        message: changingDomain
          ? nextDomain === ""
            ? tr("已设为仅聊天")
            : t.archived
              ? tr("已归入「{0}」", scenes[nextDomain]?.name || nextDomain)
              : tr("已记入分类记忆")
          : patch.filed
            ? tr("已归档此轮对话")
            : tr("已移回会话"),
        undo: () => {
          setToast(undefined);
          mutate(
            path,
            changingDomain ? { domain: prevDomain } : { filed: !!t.filed },
          );
        },
      });
    }
  }

  const [failedChat, setFailedChat] = useState<ChatSubmission[]>([]);

  async function closeDecision(id: number, mode: DismissMode) {
    if (!decisions.start(id)) return;
    try {
      const decision = turns.find(turn => turn.id === id)?.decision;
      const guard = decision ? {
        ...decisionGuard(decisionIdentity(id, decision), mode), revision: decision.budget_pause?.revision,
      } : undefined;
      const updated = await dismissDecision(api, id, mode, guard);
      applyInboxMessageReceipt(updated);
    } catch (error) {
      if (!acceptDecisionConflict(error)) {
        setToast({ message: error instanceof Error ? error.message : tr("关闭确认卡失败") });
      }
    } finally {
      decisions.finish(id);
    }
  }

  async function chooseAttachments(chosen: File[]) {
    if (preparingImages) return;
    const generation = authGeneration.current;
    setPreparingImages(true);
    try {
      const prepared: File[] = [];
      let compressed = 0;
      for (const file of chosen) {
        const next = prepared.length < 5 ? await prepareImage(file) : file;
        prepared.push(next);
        if (file !== next) compressed++;
      }
      if (generation !== authGeneration.current) return;
      setFiles(prev => appendAttachments(prev.files, prepared));
      if (compressed) setToast({ message: tr("已自动压缩 {0} 张大图", compressed) });
    } finally {
      setPreparingImages(false);
    }
  }

  function send(override?: { text: string; decision_reply?: DecisionReplyPayload }) {
    if (preparingImages && !override) return;
    const text = override ? override.text.trim() : withPluginQuote(draft.trim(), pluginDraft.reference, dispatchPrefix);
    const attachments = override ? [] : files;
    const draftReply = override?.decision_reply;
    const decision = draftReply && turns.find(turn => turn.id === draftReply.message_id)?.decision;
    const decisionReply = draftReply && decision
      ? { ...draftReply, ...decisionGuard(decisionIdentity(draftReply.message_id, decision), draftReply) }
      : draftReply;
    const immediateDecision = decision && (decision.attention_source || decision.budget_pause);
    if ((!text && !attachments.length) || (!override && Array.from(text).length > CHAT_TEXT_LIMIT) || changing || versionUpdate.switchingNow ||
        (!immediateDecision && (!model || (exhausted && !canFallback)))) return;
    if (decisionReply && !decisions.start(decisionReply.message_id)) return;
    const reference = override ? undefined : quote;
    const selectedMentions = override || !mentions.length ? undefined : mentions;
    if (!override) {
      chatScroll.current?.scrollToBottom("instant");
      setDraft("");
      replaceFiles([]);
      setQuote(undefined);
      setMentions([]);
      setPluginDraft({});
    }
    void runChat({
      text, attachments, reference, mentions: selectedMentions, selected: exhausted ? local : provider, decisionReply,
    });
  }

  async function runChat({ text, selected, attachments, reference, decisionReply, mentions }: ChatSubmission) {
    setError("");
    const generation = authGeneration.current;
    let failure: unknown;
    try {
      const turn = await postChat(api, { text, selected, attachments, reference, decisionReply, mentions });
      if (generation !== authGeneration.current) return;
      if (decisionReply && turn.resolved_decision_turn) applyInboxMessageReceipt(turn.resolved_decision_turn);
      setTurns((current) => upsertChatTurn(current, turn));
    } catch (error) {
      if (generation !== authGeneration.current) return;
      if (!decisionReply) {
        setFailedChat((current) => [...current, { text, selected, attachments, reference, mentions }]);
      }
      if (!decisionReply) setError(requestError(error));
      else if (!acceptDecisionConflict(error)) failure = error;
    } finally {
      if (decisionReply) {
        decisions.finish(decisionReply.message_id, failure);
      }
    }
  }

  async function submitInboxDecision(item: PendingItem, text: string, reply: DecisionReplyPayload) {
    if (item.kind !== "decision" || !decisions.start(item.message_id)) return;
    try {
      const turn = await postChat(api, {
        text, selected: exhausted ? local : provider, attachments: [],
        decisionReply: { ...reply, ...decisionGuard(item, reply) },
      });
      const source = turn.resolved_decision_turn;
      if (source?.decision) applyInboxMessageReceipt(source);
      setTurns(current => upsertChatTurn(current, turn));
      inbox.refresh();
    } catch (error) {
      if (!acceptDecisionConflict(error, item)) throw error;
    } finally {
      decisions.finish(item.message_id);
    }
  }

  function applyInboxMessageReceipt(turn: Turn) {
    if (!turn.decision) return;
    inbox.apply({ ...decisionIdentity(turn.id, turn.decision), status: turn.decision.status,
      resolution_summary: turn.decision.resolution?.summary, client_id: nekoClientId() });
    setTurns(current => mergeMessageUpdate(current, turn, undefined, false));
  }

  async function dismissInboxDecision(item: PendingItem, mode: DismissMode) {
    if (item.kind !== "decision" || !decisions.start(item.message_id)) return;
    try {
      const updated = await dismissDecision(api, item.message_id, mode, {
        ...decisionGuard(item, mode), revision: item.decision.budget_pause?.revision,
      });
      applyInboxMessageReceipt(updated);
      inbox.refresh();
    } catch (error) {
      if (!acceptDecisionConflict(error, item)) throw error;
    } finally {
      decisions.finish(item.message_id);
    }
  }

  async function openAttachment(path: string, item: MessageAttachment) {
    try {
      const blob = await (await api(path)).blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.download = item.name;
      link.href = url;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (e) {
      setError(requestError(e));
    }
  }

  function quoteButton(t: Turn, role: Quote["quoted_role"]) {
    if (role === "user" && isContinuationTurn(t)) return null;
    const text = role === "assistant" ? t.reply : t.content || tr("［附件］");
    if (!text.trim()) return null;
    return (
      <QuoteButton quote={{ reply_to: t.id, quoted_role: role, quoted_text: text }}
        compact={chat} disabled={changing} onQuote={value => {
          setQuote(value);
          if (!chat) go("主会话");
          requestAnimationFrame(() => input.current?.focus({ preventScroll: true }));
        }} />
    );
  }

  async function quoteTopicTurn(id: number) {
    try {
      const turn: Turn = await json("messages/" + id);
      setQuote({ reply_to: id, quoted_role: "user", quoted_text: turn.content || tr("［附件］") });
      go("主会话");
      requestAnimationFrame(() => input.current?.focus({ preventScroll: true }));
    } catch (error) {
      setToast({ message: (error as Error).message });
    }
  }

  function backFromTopic() {
    if (!topicRoute) return;
    const { source } = topicRoute;
    if ("space" in source) go(domains.includes(source.space) ? source.space : "主会话");
    else go("主会话", source.message);
  }

  function showTurnSpace(t: Turn) {
    return generatingId !== t.id && !pendingTaskTurnIds.has(t.id);
  }

  function controls(t: Turn, showKnowledge = false) {
    const leftSlot = (
      <div className={"turn-meta-left " + tone(t.domain)}>
        {showTurnSpace(t) && (
          <CustomSelect
            className="turn-space"
            disabled={blocked}
            ariaLabel={tr("修改分类")}
            placeholder={tr("仅聊天")}
            value={t.domain && (t.archived || (t.topic_id && t.topic_title)) ? t.domain : ""}
            options={[
              { value: "", label: tr("仅聊天") },
              ...domains.map((d) => ({
                value: d,
                label: scenes[d].name,
                dotColor: `var(--domain-${tone(d)}, var(--accent-primary))`,
              })),
            ]}
            onChange={(domain) => change(t, { domain: domain as Scene | "" })}
          />
        )}
        {t.is_task ? (
          <button
            className={"todo-pill " + (t.task_status === "done" ? "done" : "")}
            disabled={blocked}
            onClick={() =>
              mutate("tasks/" + t.id, { done: t.task_status !== "done" })
            }
          >
            {t.task_status === "done" ? <CheckSquare /> : <SquareIcon />}
            {t.task_status === "done" ? tr("已完成") : tr("待办")}
          </button>
        ) : t.archived && tag(t) ? (
          <code>{tag(t)}</code>
        ) : null}
      </div>
    );
    const topicSlot = showTurnSpace(t) && <TurnTopicEntry turn={t} disabled={blocked}
      open={(id) => go(topicHash(id, { message: t.id }))}
      load={async (slug, signal) => {
        const response = await api(`spaces/${encodeURIComponent(slug)}/topics?view=summary&status=active&limit=100`, { signal });
        const data: SpaceTopicsResponse = await response.json();
        return data.topics;
      }}
      assign={(id) => mutate(`messages/${t.id}`, { topic_id: id })} />;
    const rightSlot = (
      <>
        {!chat && t.content && quoteButton(t, "user")}
        {quoteButton(t, "assistant")}
        {!t.archived && (
          <button type="button" aria-label={tr("记住")} title={tr("记住")}
            disabled={blocked}
            onClick={() => change(t, { domain: t.domain || domains[0] || "daily" })}
          >
            <BookmarkPlus />
            {tr("记住")}
          </button>
        )}
        <button type="button" aria-label={t.filed ? tr("移回会话") : tr("归档此轮")} title={t.filed ? tr("移回会话") : tr("归档此轮")}
          disabled={blocked}
          onClick={() => change(t, { filed: !t.filed })}
        >
          {t.filed ? (
            <>
              <ArchiveRestore />
              {tr("移回会话")}
            </>
          ) : (
            <>
              <Archive />
              {tr("归档此轮")}
            </>
          )}
        </button>
        {t.reply.trim() && (
          <button type="button" aria-label={tr("复制")} title={tr("复制")}
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(t.reply);
                setToast({ message: tr("已复制内容") });
              } catch {
                setError(tr("无法访问剪贴板，请手动复制"));
              }
            }}
          >
            <Copy />
            {tr("复制")}
          </button>
        )}
      </>
    );
    return (
      <TurnToolbar
        turn={t}
        visit={visit}
        request={request}
        showKnowledge={showKnowledge}
        leftSlot={leftSlot}
        topicSlot={topicSlot}
        rightSlot={rightSlot}
      />
    );
  }

  const routineJobs = jobs.filter(job => job.kind !== "custom_watch");
  const firstMorningJob = routineJobs.find((job) => job.kind === "morning" && job.enabled)
    ?? routineJobs.find((job) => job.kind === "morning");
  const dreamJobs = routineJobs.filter(job => job.kind === "dreaming");
  const dreamJob = dreamJobs.find(job => job.enabled) ?? dreamJobs[0];
  const lastDreamRun = dreamStatus.last_run || dreamJob?.last_run;

  async function runSchedule(j: Job) {
    const isDream = j.kind === "dreaming";
    if (runningJobId === j.id || (isDream && isDreaming)) return;
    setRunningJobId(j.id);
    setError("");
    const startedMs = Date.now();
    if (isDream) {
      manualDreamingRef.current = true;
      prevDreamRunningRef.current = true;
      setDreamLeaving(false);
      setDreamNotice(null);
      setDreamPhase("running");
      setDreamStatus((prev) => ({
        ...prev,
        running: true,
        schedule_id: j.id,
        trigger: "manual",
        last_status: "running",
        error: "",
      }));
    }
    try {
      const response = await api("schedules/" + j.id + "/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const updated = await response.json();
      if (isDream) {
        const elapsed = Date.now() - startedMs;
        if (elapsed < 450) {
          await new Promise((resolve) => setTimeout(resolve, 450 - elapsed));
        }
      }
      if (isDream) {
        await refreshDreamResults(true);
        prevDreamRunningRef.current = false;
        const summary = updated?.dreaming?.summary || tr("记忆与简报已更新");
        if (updated?.dreaming) setDreamStatus(updated.dreaming);
        setDreamLeaving(false);
        setDreamPhase("done");
        setDreamNotice({ kind: "done", text: summary });
        if (!panel) {
          setToast({ message: tr("Dreaming 整理完成 · ") + summary });
        }
      } else {
        if (updated.message_id) {
          const turn: Turn = await json("messages/" + updated.message_id);
          setTurns((current) => mergeMessageUpdate(current, turn, liveChatRef.current.id));
          dismissDialog(drawer.current);
          go("主会话", turn.id);
        }
        setToast({ message: tr("晨间简报已发到主会话") });
        void refreshLibrary().catch(() => {});
      }
    } catch (e) {
      const msg = requestError(e);
      if (isDream && String((e as { detail?: unknown })?.detail ?? msg).includes("正在整理中")) {
        prevDreamRunningRef.current = true;
        setDreamPhase("running");
        const st = await json("dreaming/status").catch(() => null);
        if (st) setDreamStatus(st);
      } else {
        if (isDream) {
          prevDreamRunningRef.current = false;
          setDreamPhase("idle");
          setDreamStatus((prev) => ({
            ...prev,
            running: false,
            last_status: "error",
            error: msg,
          }));
          setDreamNotice({ kind: "error", text: msg });
        }
        setError(msg);
      }
    } finally {
      if (isDream) manualDreamingRef.current = false;
      setRunningJobId(null);
    }
  }

  function jobButtons(j: Job) {
    const isThisDream = j.kind === "dreaming";
    const isJobRunning =
      runningJobId === j.id || (isThisDream && isDreaming);
    const runLabel = isJobRunning
      ? isThisDream
        ? tr("整理中…")
        : tr("运行中…")
      : panel === "定时任务"
        ? tr("立即运行")
        : tr("立即整理");
    return (
      <div className="row">
        <button
          type="button"
          disabled={blocked || isJobRunning}
          aria-busy={isJobRunning || undefined}
          className={"pill" + (isJobRunning ? " is-running" : "")}
          onClick={() => runSchedule(j)}
        >
          {isJobRunning && <Loader2 className="spin" />}
          {runLabel}
        </button>
        <button
          type="button"
          disabled={blocked || isJobRunning}
          onClick={() => mutate("schedules/" + j.id, { enabled: !j.enabled })}
        >
          {j.enabled ? tr("暂停") : tr("开启")}
        </button>
        {panel === "定时任务" && (
          <button
            type="button"
            disabled={blocked || isJobRunning}
            className="danger-btn"
            aria-label={tr("删除定时任务")}
            onClick={() => mutate("schedules/" + j.id, undefined, "DELETE")}
          >
            <Trash2 />
            {tr("删除")}
          </button>
        )}
      </div>
    );
  }

  function nav(name: View | Panel, icon: ReactNode, count?: number) {
    const domain = domains.find((d) => d === name);
    const label = domain ? scenes[domain].name : viewLabel(name);
    return (
      <button
        key={name}
        className={domain ? `nav space-nav ${tone(domain)}` : name === "主会话" ? "nav primary-nav" : "nav"}
        title={label}
        aria-label={label}
        aria-current={(panel ?? view) === name ? "page" : undefined}
        onClick={() =>
          name === "Dreaming 记忆" ||
          name === "子任务" ||
          name === "定时任务" ||
          name === "模型与额度"
            ? open(name)
            : go(name)
        }
      >
        {icon}
        <span>{label}</span>
        {count !== undefined && <small>{count}</small>}
      </button>
    );
  }

  function models() {
    return (
      <>
        {providerOrder(stats?.providers).map(
          (key) => {
            const value = key === "auto" ? stats?.model : key === "local" ? tr("本地规则") : stats?.models[key];
            const meta = resolveProviderMeta(key, stats?.providers);
            const fmt =
              value && meta.multiModel
                ? displayModel(key, value)
                : null;
            return (
              <button
                className="choice"
                key={key}
                disabled={!value || blocked || Boolean(stats?.providers?.[key] && !selectableModels[key]?.length)}
                aria-pressed={provider === key}
                onClick={() => choose(key)}
              >
                <span
                  className="choice-icon"
                  style={{
                    color: value ? meta.color : undefined,
                    background: value ? meta.soft : undefined,
                  }}
                >
                  <ModelBrand provider={key === "auto" ? stats?.auto_provider || key : key} model={value} />
                </span>
                <span>
                  {meta.name}
                  <small>
                    {meta.tagline} ·{" "}
                    {fmt
                      ? fmt.raw === "default"
                        ? tr("本机默认模型")
                        : `${fmt.channel ? fmt.channel + " · " : ""}${fmt.title}${fmt.tier ? " " + fmt.tier : ""}`
                      : value || tr("未配置")}
                  </small>
                </span>
                {provider === key && <Check />}
              </button>
            );
          },
        )}
      </>
    );
  }

  const toggle = () => {
    if (wiki) { setMobile(!mobile); return; }
    if (matchMedia("(min-width:1024px)").matches) {
      localStorage.rail = String(!collapsed);
      setCollapsed(!collapsed);
    } else setMobile(!mobile);
  };

  const toastInDrawer = panel === "Dreaming 记忆" && (toast?.scope === "followup" || toast?.scope === "memory");
  const toastNotice = toast && <div className="app-toast" role="status" aria-live="polite" data-tone={toast.tone}>
    {toast.message}
    {toast.undo && <button type="button" disabled={locked || (toast.scope !== "followup" && blocked)} onClick={toast.undo}>{tr("撤销")}</button>}
  </div>;

  const warning = error && (
    <div role="alert">
      {error}
      <button type="button" aria-label={tr("清除提示")} title={tr("清除提示")} onClick={() => setError("")}>
        <X />
      </button>
    </div>
  );

  const brand = (
    <button type="button" className="brand" aria-label={tr("打开侧边栏")} title={tr("打开侧边栏")} onClick={toggle}>
      <img src={resolveThemeAsset("avatar")} alt="" />
    </button>
  );

  const title = topicRoute ? tr("话题详情") : category ? scenes[category].name
    : plugins && pluginAppearance.choices.length ? (themePage ? tr("插件中心 / {0}", themePage) : tr("插件中心"))
    : workspaceSlot?.label ?? viewLabel(view);
  useEffect(() => { document.title = locked ? "Neko" : `Neko · ${title}`; }, [title, locked]);
  const allSubtaskRoutes = stats?.subtask_routes ?? queue.routes;

  const providerEfforts = stats?.provider_efforts ?? queue.providerEfforts;
  const codexEfforts = stats?.codex_efforts ?? queue.codexEfforts;
  const codexChannels = stats?.codex_channels ?? queue.codexChannels;
  function displayModel(key: string, id: string) {
    return formatModelDisplay(key, id, key === "codex" ? codexChannels[id] : undefined);
  }
  function modelOption(key: string, value: string) {
    const fmt = displayModel(key, value);
    return {
      value, label: fmt.title, prefixBadge: fmt.channel, prefixTone: fmt.channelTone,
      badge: fmt.tier, badgeTone: fmt.tierTone, description: fmt.description,
      meta: fmt.raw !== "default" && fmt.channelTone !== "api" ? fmt.raw : undefined,
    };
  }
  function effortLevels(key: string | undefined, modelId: string | null | undefined) {
    if (!key || !modelId) return undefined;
    return providerEfforts[key]?.[modelId] ?? (key === "codex" ? codexEfforts[modelId] : undefined);
  }
  const effectiveProvider = stats?.settings?.effective_provider
    ?? (provider === "auto" ? stats?.auto_provider : provider);
  const effectiveModel = stats?.settings?.effective_model ?? model;
  const mainEffort: MainEffortProps = {
    provider: effectiveProvider,
    model: effectiveModel,
    automatic: provider === "auto",
    options: effortLevels(effectiveProvider, effectiveModel),
    value: stats?.settings?.effective_effort ?? stats?.settings?.codex_effort,
    onChange: (main_effort) => mutate("settings", { main_effort }, "PUT"),
    disabled: blocked,
  };
  const taskLevels = effortLevels(newTaskProvider, newTaskModel || allSubtaskRoutes[newTaskProvider]?.[0]);

  const selectableModels = useMemo<Record<string, string[]>>(
    () => ({
      ...mainPluginModels(stats?.providers, stats?.provider_notices),
      agy: allSubtaskRoutes.agy || [],
      codex: allSubtaskRoutes.codex || [],
      claude: allSubtaskRoutes.claude || [],
      copilot: allSubtaskRoutes.copilot || [],
      dsh: allSubtaskRoutes.dsh || [],
      deepseek: stats?.deepseek_models?.length
        ? stats.deepseek_models
        : allSubtaskRoutes.deepseek || [],
    }),
    [allSubtaskRoutes, stats?.deepseek_models, stats?.providers, stats?.provider_notices],
  );

  const navBody = (
    <>
      <div className="logo">
        {brand}
        <strong>Neko</strong>
        <button type="button" ref={navClose} aria-label={tr("收起侧边栏")} title={tr("收起侧边栏")} onClick={toggle}>
          {mobile ? <X /> : <PanelLeftClose />}
        </button>
      </div>
      <nav>
        <button type="button" className="nav batch-search-launch" aria-label={tr("全站快搜")} title={tr("全站快搜")} aria-haspopup="dialog"
          aria-keyshortcuts="Control+K Meta+K" onClick={openQuickSearch}>
          <Search aria-hidden="true" /><span>{tr("全站快搜")}</span><kbd>{/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"}</kbd>
        </button>
        {nav("主会话", <MessageCircleHeart aria-hidden="true" />)}
        <WorkspaceNav slots={workspaceNav} active={panel ? undefined : view} go={go} />
        {nav("Wiki", <BookOpen aria-hidden="true" />, spaces.reduce((count, space) => count + space.page_count, 0))}
        <PluginNav catalog={pluginDirectory.catalog} loadError={pluginDirectory.loadError}
          active={plugins && !panel} onClick={() => go("插件")} />
        <div className="space-heading">
          <button className="nav space-toggle" type="button" title={tr("自动归类")} aria-label={tr("自动归类")}
            aria-controls="nav-spaces" aria-expanded={spacesOpen} onClick={() => setSpacesOpen(!spacesOpen)}>
            <Folders /><span>{tr("自动归类")}</span><ChevronRight className="tide-chevron" />
          </button>
          <div className="space-controls">
            <button
              ref={newSpaceButton}
              type="button"
              title={tr("新建空间")}
              aria-label={tr("新建空间")}
              aria-expanded={spaceName !== undefined}
              disabled={!spaces.length || !!spaceAction}
              onClick={() => {
                setSpaceName(spaceName === undefined ? "" : undefined);
                setNewSpaceIcon("");
              }}
            >
              <Plus />
            </button>
            <button
              type="button"
              title={tr("从近期会话与子任务归纳空间")}
              aria-label={tr("归纳空间")}
              aria-busy={spaceAction === "suggest"}
              disabled={!spaces.length || !!spaceAction}
              onClick={async () => {
                setSpaceName(undefined);
                const result = await spaceRequest(
                  "spaces/suggest",
                  "suggest",
                  "POST",
                );
                if (result) {
                  setSpaceSuggestions(result.suggestions);
                  if (!result.suggestions.length) {
                    setToast({ message: tr("暂未发现新的空间建议") });
                  }
                }
              }}
            >
              {spaceAction === "suggest" ? (
                <Loader2 className="spin" />
              ) : (
                <Sparkles />
              )}
            </button>
          </div>
        </div>
        {spaceName !== undefined && (
          <form
            className="space-create"
            onKeyDown={(e) => {
              if (e.key !== "Escape") return;
              e.stopPropagation();
              if (e.nativeEvent.isComposing || spaceAction) return;
              e.preventDefault();
              setSpaceName(undefined);
              newSpaceButton.current?.focus();
            }}
            onSubmit={async (e) => {
              e.preventDefault();
              const name = spaceName.trim();
              if (
                name &&
                (await spaceRequest("spaces", "create", "POST", { name, icon: newSpaceIcon }))
              ) {
                setSpaceName(undefined);
                setSpacesOpen(true);
                setToast({ message: tr("已创建空间「{0}」", name) });
              }
            }}
          >
            <input
              autoFocus
              aria-label={tr("空间名称")}
              placeholder={tr("新空间名称")}
              maxLength={40}
              value={spaceName}
              onChange={(e) => setSpaceName(e.target.value)}
              readOnly={spaceAction === "create"}
            />
            <SpaceIconPicker
              space={{ icon: newSpaceIcon }}
              disabled={!!spaceAction}
              onSelect={setNewSpaceIcon}
            />
            <button type="submit" aria-label={tr("创建空间")} title={tr("创建空间")} disabled={!spaceName.trim() || !!spaceAction}>
              <Check />
            </button>
          </form>
        )}
        {!!spaceSuggestions.length && (
          <section className="space-suggestions" aria-label={tr("空间建议")}>
            <div className="space-suggestion-heading">
              <b>{tr("空间建议")}</b>
              <button type="button" aria-label={tr("关闭空间建议")} title={tr("关闭空间建议")} onClick={() => setSpaceSuggestions([])}>
                <X />
              </button>
            </div>
            {spaceSuggestions.map((suggestion) => (
              <div className="space-suggestion" key={suggestion.slug}>
                <b>{suggestion.name}</b>
                <p>{suggestion.reason} {tr("· 匹配")} {suggestion.count} {tr("条记录")}</p>
                <button
                  type="button"
                  className="pill"
                  disabled={!!spaceAction}
                  aria-label={tr("采纳空间建议「{0}」", suggestion.name)}
                  onClick={async () => {
                    const result = await spaceRequest("spaces/apply", suggestion.slug, "POST", suggestion);
                    if (result) {
                      setSpacesOpen(true);
                      setSpaceSuggestions((current) => current.filter((s) => s.slug !== suggestion.slug));
                      setToast({ message: tr("已创建「{0}」，归类 {1} 条记录", suggestion.name, result.count) });
                    }
                  }}
                >
                  {spaceAction === suggestion.slug ? tr("采纳中…") : tr("采纳")}
                </button>
              </div>
            ))}
          </section>
        )}
        <div id="nav-spaces" className="tide-fold" inert={!spacesOpen}>
          <div>{domains.map((d) =>
            nav(d, <SpaceIcon space={scenes[d]} />, spaces.find((s) => s.slug === d)?.topic_count ?? 0),
          )}</div>
        </div>
        <h4>{tr("记忆与后台")}</h4>
        {nav("子任务", <Workflow aria-hidden="true" />, tasks.filter(pending).length)}
        {nav("Dreaming 记忆", <MoonStar aria-hidden="true" />)}
        {nav("定时任务", <Clock3 aria-hidden="true" />)}
        {nav("历史", <History aria-hidden="true" />)}
        {nav("归档摘要", <Archive aria-hidden="true" />, summaries.length)}
      </nav>
      <div className="sidebar-rest" aria-hidden="true">
        <img src={resolveThemeAsset("sidebar_rest_light")} alt="" />
        <img src={resolveThemeAsset("sidebar_rest_dark")} alt="" />
      </div>
      <div className="sidebar-footer">
        <QuotaRingsWidget
          quotas={quotas}
          providers={stats?.providers}
          loading={quotasLoading}
          modelsByProvider={stats?.models}
          subtaskRoutes={allSubtaskRoutes}
          collapsed={collapsed}
          onOpenDrawer={() => {
            open("模型与额度");
            requestAnimationFrame(() =>
              revealSetting("limits"),
            );
          }}
          onRefresh={() => refreshQuotas(false)}
        />
        <SidebarDevicesButton count={onlineDevices} onClick={() => setDevicesOpen(true)} />
        <SidebarVersionButton update={versionUpdate} onOpen={openVersion} />
        <AppearancePicker {...appearance} palette={appearance.baseline ? "tide" : appearance.palette}
          choices={pluginAppearance.choices} current={pluginAppearance.current} select={selectPalette} setPalette={selectPalette}
          manage={() => openThemeHub()} market={() => openThemeHub(undefined, "market")} configure={openThemeHub} />
        <PwaInstallButton install={pwaInstall} />
        <button type="button" className="sidebar-settings" title={tr("模型与额度")} aria-label={tr("模型与额度")} aria-haspopup="dialog"
          onClick={() => {
            open("模型与额度");
          }}><Settings aria-hidden="true" />{!!health?.issues.length && <span className="health-dot" aria-label={tr("需关注")} />}</button>
      </div>
    </>
  );

  const activeSubtaskModels =
    newTaskProvider !== "auto" ? allSubtaskRoutes[newTaskProvider] || [] : [];

  const spaceNameMap = useMemo<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    for (const [slug, scene] of Object.entries(scenes)) {
      map[slug] = scene.name;
    }
    return map;
  }, [scenes]);

  const briefingShortcut = useMemo<BriefingShortcut | null>(() => {
    let latestBriefingTurn: Turn | null = null;
    for (let i = active.length - 1; i >= 0; i--) {
      if (active[i].morning_briefing) {
        latestBriefingTurn = active[i];
        break;
      }
    }
    if (latestBriefingTurn?.morning_briefing) {
      const mb = latestBriefingTurn.morning_briefing;
      const isToday = mb.date === briefingDate;
      const hasAttention = mb.sections.some(
        (sec) =>
          (sec.kind === "proposals" && sec.count > 0) ||
          (sec.kind === "wiki" && sec.items.length > 0),
      );
      return {
        turnId: latestBriefingTurn.id,
        isToday,
        hasAttention,
        date: mb.date,
      };
    }
    if (hasMorningSchedule || morningTime) {
      return {
        turnId: null,
        isToday: false,
        hasAttention: false,
        date: null,
      };
    }
    return null;
  }, [active, briefingDate, hasMorningSchedule, morningTime]);

  const wallpaper = pluginAppearance.current?.wallpaper;
  const wallpaperScope = !plugins && wallpaper && (wallpaper.light.image || (wallpaper.mode === "split" && wallpaper.dark.image))
    ? wallpaper.scope : undefined;
  return (
    <div
      className={
        "shell " + ((wiki && !locked ? !mobile : collapsed) ? "rail " : "") + (mobile ? "mobile" : "")
      }
      data-neko-wallpaper-view={wallpaperScope === "window" || chat ? wallpaperScope : undefined}
      data-neko-part="shell"
    >
      {wallpaperScope === "window" && <div className="neko-wallpaper" aria-hidden="true" />}
      <OpenTask.Provider value={setInboxTask}>
      <OpenMarkdownArtifact.Provider value={openMarkdownArtifact}>
      {!locked && (
        <>
          <aside ref={sidebar} data-neko-part="sidebar">{navBody}</aside>
          <button ref={sidebarMask} className="mask" aria-label={tr("关闭导航")} title={tr("关闭导航")}
            inert={!mobile} onClick={() => setMobile(false)} />
        </>
      )}
      <div className="workspace" inert={mobile}>
        {wallpaperScope === "chat" && chat && <div className="neko-wallpaper" aria-hidden="true" />}
        {appearance.baseline && <BaselineBanner
          name={pluginAppearance.selected?.name ?? (appearance.selection.startsWith("plugin:") ? appearance.selection.split(":")[1] : undefined)}
          disable={pluginAppearance.canDisableSelected && !locked ? async () => {
            await api(`plugins/${encodeURIComponent(pluginAppearance.selected!.pluginId)}/disable`, { method: "POST" });
            pluginDirectory.refresh();
          } : undefined}
          restore={() => appearance.select("tide")} exit={appearance.exitBaseline} />}
        <header data-neko-part="header" className={category ? `space-page-header ${tone(category)}` : ""}>
          {!locked && brand}
          {!locked && chat && <WorkspaceNav slots={workspaceNav} go={go} mobile />}
          {!locked && chat ? (
            <>
              <strong className="chat-heading">{tr("主会话")}</strong>
              <ModelPicker
                codexChannels={codexChannels}
                dynamicProviders={stats?.providers}
                provider={provider}
                currentModel={model}
                autoModel={stats?.model}
                modelsByProvider={stats?.models || {}}
                selectableModels={selectableModels}
                providerNotices={stats?.provider_notices}
                autoProvider={stats?.auto_provider}
                mainEffort={mainEffort}
                disabled={blocked}
                onSelect={choose}
              />
              <EffortQuickTrigger {...mainEffort} />
            </>
          ) : (
            <>
              {category && <SpaceIcon space={scenes[category]} />}
              <h2 title={category ? title : undefined}>{locked ? "Neko" : title}</h2>
            </>
          )}
          {!locked && (
            <>
              <div className="spacer" />
              <button type="button" className="batch-header-search" aria-label={tr("全站快搜")} title={tr("全站快搜")} aria-haspopup="dialog"
                onClick={openQuickSearch}><Search aria-hidden="true" /></button>
              <PendingInboxTrigger items={inbox.items} onOpen={() => setInboxOpen(true)} />
              {pendingCount > 0 && (
                <button type="button"
                  className="pill active-tasks-pill"
                  title={tr("查看后台任务")}
                  aria-label={tr("{0} 项后台处理中，查看详情", pendingCount)}
                  onClick={() => open("子任务")}
                >
                  <Loader2 className="spin" />
                  <span>{tr("正在处理")}</span>{pendingCount}<span>{tr("项任务")}</span>
                </button>
              )}
              {themePage && plugins && <span className="theme-static theme-header-status">{tr("纯外观主题")}</span>}
              {!chat && !topicRoute && (
                <button className="pill" onClick={() => go("主会话")}>
                  {tr("回到主会话")} <ArrowUpRight />
                </button>
              )}
              {chat && (
                <BriefingTopButton
                  briefing={briefingShortcut}
                  onJump={(id) => go("主会话", id)}
                  onOpenSettings={() => {
                    setSchedulesLoaded(false);
                    open("定时任务");
                    setScheduleJump(true);
                  }}
                />
              )}
              {chat && (
                <ContextCompactControl
                  state={stats?.context_state}
                  settings={stats?.settings}
                  open={compactOpen}
                  onOpenChange={setCompactOpen}
                  compacting={compacting}
                  disabled={busy}
                  onCompact={compactNow}
                  onSaveSettings={saveContextSettings}
                  onRefresh={refreshContext}
                />
              )}
              <button
                className={"moon" + (isDreaming ? " is-dreaming" : "")}
                aria-label={
                  isDreaming ? tr("正在做梦 · 查看 Dreaming 记忆") : tr("Dreaming 记忆")
                }
                title={isDreaming ? tr("正在做梦 💭") : tr("Dreaming 记忆")}
                onClick={() => open("Dreaming 记忆")}
              >
                <MoonStar />
                {isDreaming && <span className="moon-dot" aria-hidden="true" />}
              </button>
            </>
          )}
        </header>
        {!panel && !versionOpen && <VersionNotice build={newBuild} onRefresh={refreshBuild}
          update={versionUpdate} onOpen={openVersion} />}
        {!toastInDrawer && toastNotice}
        {chat && !locked && (
          <ChatStatusBar
            todos={todos}
            spaceNames={spaceNameMap}
            todayIso={briefingDate}
            onCompleteTodo={(id) => mutate("tasks/" + id, { done: true }, "PATCH", true)}
            onLocateTodo={(id) => go("主会话", id)}
          />
        )}
        {pairingNotice && <div role="alert" data-neko-protected="device-pairing">
          {pairingNotice}
          <button type="button" aria-label={tr("关闭配对提示")} title={tr("关闭配对提示")} onClick={() => setPairingNotice("")}><X /></button>
        </div>}
        {!panel && warning}
        {chat && !locked && dreamPhase !== "idle" && (
          <div
            className={
              "dream-status-wrap " +
              dreamPhase +
              (dreamLeaving ? " leaving" : "")
            }
            aria-live="polite"
          >
            <button
              type="button"
              className={"dream-status-pill " + dreamPhase}
              onClick={() => open("Dreaming 记忆")}
            >
              <span className="dream-status-indicator" aria-hidden="true">
                {dreamPhase === "running" ? (
                  <span className="dream-status-dot" />
                ) : (
                  <CheckCircle2 />
                )}
              </span>
              <span className="dream-status-label">
                {dreamPhase === "running" ? tr("正在做梦 💭") : tr("梦境整理完成")}
              </span>
              <span className="dream-status-detail">
                {dreamPhase === "running"
                  ? tr("正在整理近期记忆与简报…")
                  : dreamStatus.summary || tr("已更新近期整理与简报")}
              </span>
              <ChevronRight className="dream-status-arrow" aria-hidden="true" />
            </button>
          </div>
        )}
        <main ref={feed} className={chat ? "chat" : workspaceSlot && !locked ? "workbench-main" : wiki && !locked ? "wiki-main" : ""} id={chat ? "chat-feed" : undefined}>
          {locked ? (
            <form
              className="login card"
              data-neko-protected="login-gate"
              onSubmit={async (e) => {
                e.preventDefault();
                if (loginPending) return;
                const raw = String(new FormData(e.currentTarget).get("key") || "").trim();
                if (!raw) return;
                setPairingNotice("");
                setLoginPending(true);
                try {
                  await submitLoginCredential(raw);
                  authGeneration.current++;
                  load();
                } catch (error) {
                  setPairingNotice(error instanceof Error ? error.message : tr("配对码无效或已过期，请重新扫码"));
                } finally {
                  setLoginPending(false);
                }
              }}
            >
              <img src={resolveBuiltInThemeAsset("avatar")} width="80" alt="Neko" />
              <h2>{tr("访问主会话")}</h2>
              <input
                name="key"
                type="password"
                required
                autoComplete="off"
                aria-label={tr("访问口令或 8 位配对码")}
                aria-describedby="login-pairing-hint"
                placeholder={tr("输入访问口令，或 8 位配对码")}
              />
              <small id="login-pairing-hint">{tr("在已登录设备左下角打开「设备与连接」，用手机扫二维码；访问口令可向管理员获取。")}</small>
              <button className="primary" disabled={loginPending}>
                {loginPending ? tr("连接中…") : tr("进入")}
              </button>
              {appearance.selection.startsWith("plugin:") && <button type="button" className="pill"
                onClick={() => appearance.select("tide")}>{tr("重置外观")}</button>}
            </form>
          ) : topicRoute ? (
            <TopicDetailView key={topicRoute.id} topic={detailResource.data} error={detailResource.error}
              spaceName={detailResource.data && scenes[detailResource.data.space_slug]?.name || undefined}
              backLabel={"space" in topicRoute.source ? tr("返回自动归类") : tr("返回主会话")} back={backFromTopic}
              locate={(id) => go("主会话", id)} quote={quoteTopicTurn}
              retry={() => setTopicDataRevision((revision) => revision + 1)}
              toggle={(id, done) => mutate("tasks/" + id, { done })}
              update={updateTopic} dismiss={dismissTopicAction} />
          ) : workspaceSlot && workspacePlugin ? (
            <>
            <PluginWorkbench slot={workspaceSlot} plugin={workspacePlugin} api={authenticatedFetch} subscribeEvents={subscribeEvents}
              authSignal={workbenchSession.current.signal} hash={workspaceHash} actions={workbenchActions}
              revision={pluginDirectory.workbenchRevisions.get(workspaceSlot.plugin_id) ?? 0} />
            {taskMount?.pluginId === workspaceSlot.plugin_id && createPortal(
              <ChatSubtaskCards tasks={taskMount.rows.map(row => {
                const live = queue.tasks[row.id];
                if (live?.owner === row.owner && live.attempt >= row.attempt) return live;
                return row.execution_status ? { ...row, status: row.execution_status } : row;
              })} renderTask={taskCard} json={json} />, taskMount.element)}
            </>
          ) : wiki ? (
            <Suspense fallback={<p role="status">{tr("正在打开 Wiki…")}</p>}>
              <WikiWorkspace api={api} route={wikiRoute} navigate={openWiki} spaces={wikiSpaces}
                navigationGuard={wikiNavigationGuard} subscribeEvents={subscribeEvents}
                changed={() => void refreshLibrary().catch(() => {})}
                notify={(message) => setToast({ message })}
                returnToMain={() => go("主会话")}
                openConversation={(id) => go("主会话", id)}
                toggleTheme={() => appearance.setTheme(currentResolvedTheme() === "dark" ? "light" : "dark")}
                openNavigation={() => setMobile(true)} />
            </Suspense>
          ) : plugins ? (
            <PluginsView api={api} themeApi={themeApi} themeUploadsApi={themeUploadsApi} baseline={appearance.baseline} directory={pluginDirectory} navigationGuard={pluginNavigationGuard}
              writeHash={writePluginHash} currentTheme={pluginAppearance.current} selectTheme={appearance.select}
              hubNavigation={hubNavigation} onThemePage={setThemePage} />
          ) : chat ? (
            !active.length ? (
              <>
                <Welcome
                  scenes={scenes}
                  domains={domains}
                  fill={(text) => {
                    if (!draft) setDraft(text);
                    else setToast({ message: tr("已为你保留当前草稿") });
                    input.current?.focus({ preventScroll: true });
                  }}
                />
              </>
            ) : (
              <section ref={thread} className="thread" data-neko-part="chat-thread" aria-live="polite">
                {chainTurns.length > limit && (
                  <button
                    className="pill older"
                    onClick={() => setLimit(limit + 100)}
                  >
                    {tr("加载更早记录")}
                  </button>
                )}
                {visible.map((t, i) => {
                  const prev = visible[i - 1],
                    date = new Date(t.created_at);
                  const timestamp = stamp(t.created_at);
                  const show =
                    !prev ||
                    date.toDateString() !==
                      new Date(prev.created_at).toDateString() ||
                    +date - Date.parse(prev.created_at) > 1800000;
                  if (t.morning_briefing) {
                    return (
                      <article key={t.id} id={"turn" + t.id} data-turn-id={t.id} className={target === t.id ? "flash" : undefined}>
                        {show && <time>{timestamp}</time>}
                        <MorningBriefingCard
                          briefing={t.morning_briefing}
                          scheduledAt={morningTime}
                          actOnLooseEnd={actOnLooseEnd} locateLooseEnd={locateLooseEnd}
                          editSchedule={() => {
                            open("定时任务");
                            setScheduleView("routines");
                            setScheduleJump(true);
                          }}
                          finishTodo={(id) => mutate("tasks/" + id, { done: true }, "PATCH", true)}
                          updateTopic={updateTopic}
                          dismissTopicAction={dismissTopicAction}
                          openBriefingTarget={target => {
                            switch (target.kind) {
                              case "approval":
                                setInboxApproval(target.approval_id);
                                setInboxOpen(true);
                                break;
                              case "message": go("主会话", target.message_id); break;
                              case "subtask": setInboxTask(target.subtask_id); break;
                              case "todo": go("主会话", target.id); break;
                            }
                          }}
                          openSpace={(slug) => go(slug)}
                          openEcho={(id) => visit({ tab: "复盘", echo: id })}
                          openHistory={() => visit({ tab: "记忆", history: {
                            date: t.morning_briefing!.date,
                            week: t.morning_briefing!.period_type === "weekly" ? t.morning_briefing!.period_key || "" : undefined,
                          } })}
                          openMemoryConflicts={openMemoryConflicts}
                          openDreaming={() => visit({
                            tab: "记忆", dreamDay: t.morning_briefing?.date,
                          })}
                          openProposals={() => {
                            visit({ tab: "记忆" });
                            setProposalJump(true);
                          }}
                          resolveProposal={resolveProposal}
                          resolvingProposal={resolvingProposal}
                          openWiki={(id) => openWiki({ kind: "page", id })}
                          deleteWiki={deleteBriefingWiki}
                          rollbackWiki={rollbackBriefingWiki}
                          askPrompt={(prompt) => {
                            setDraft(prompt);
                            input.current?.focus();
                          }}
                          askWatch={keepDraftOrFill}
                          openPluginDetail={(sec) => void openBriefingPluginDetail(sec)}
                          canOpenWorkbench={sec => !!workbenchLink(sec.plugin_id, sec.deep_link)}
                          openWorkbench={sec => openWorkbenchLink(sec.plugin_id, sec.deep_link)}
                        />
                      </article>
                    );
                  }
                  if (t.delivery_event && ["custom_watch", "local_trigger"].includes(t.delivery_event.source_kind)) {
                    return <article key={t.id} id={"turn" + t.id} data-turn-id={t.id} className={target === t.id ? "flash" : undefined}>
                      {show && <time>{timestamp}</time>}
                      <WatchEventCard event={t.delivery_event} />
                    </article>;
                  }
                  const isUiCardOnly =
                    Boolean(t.system_record || t.ui_cards?.length || t.decision || t.attention_cards?.length) &&
                    !t.content &&
                    !t.attachment &&
                    !t.callback_subtask_id;
                  const isCallback =
                    Boolean(t.callback_subtask_id) &&
                    !t.content &&
                    !t.attachment;
                  const isContinuation = isContinuationTurn(t);
                  const summarySources = t.continuation_meta?.subtasks;
                  const isSummary = Boolean(summarySources?.length);
                  const turnDecision = decisionForTurn(t, takeovers);
                  const mountedSubtasks: Subtask[] = [];
                  const seenSub = new Set<number>();
                  for (const s of t.subtasks || []) {
                    const live = queue.tasks[s.id] || s;
                    if ((live.anchor_message_id || live.message_id) === t.id) {
                      mountedSubtasks.push(live);
                      seenSub.add(live.id);
                    }
                  }
                  for (const s of Object.values(queue.tasks)) {
                    if (s.anchor_message_id === t.id && !seenSub.has(s.id)) {
                      mountedSubtasks.push(s);
                      seenSub.add(s.id);
                    }
                  }
                  if (t.subtask_id && !seenSub.has(t.subtask_id)) {
                    const live = queue.tasks[t.subtask_id];
                    if (live && (live.anchor_message_id || live.message_id) === t.id) {
                      mountedSubtasks.push(live);
                      seenSub.add(live.id);
                    }
                  }
                  const turnSubtasks = cardsForTurn(t.id, mountedSubtasks);
                  const subtaskRefs = new Map(
                    (t.subtask_refs || [])
                      .filter(ref => (queue.tasks[ref.id]?.anchor_message_id || ref.anchor_message_id) !== t.id)
                      .map(ref => [ref.id, ref]),
                  );
                  for (const s of Object.values(queue.tasks)) {
                    if (s.message_id === t.id && s.anchor_message_id && s.anchor_message_id !== t.id) {
                      subtaskRefs.set(s.id, { id: s.id, anchor_message_id: s.anchor_message_id, title: s.title });
                    }
                  }
                  const isStreaming = thinkingId === t.id;
                  const isInlineOnlySubtask =
                    !isStreaming && turnSubtasks.length === 1 &&
                    turnSubtasks[0].delivery_mode !== "callback" &&
                    !t.tool_calls?.length;
                  const showControls =
                    !isStreaming && !(isInlineOnlySubtask && pending(turnSubtasks[0]));
                  const toolsToShow = (isSummary && !isStreaming ? [] : t.tool_calls || []).filter(
                    (tc) =>
                      !(tc.name === "schedule_continuation" && tc.ok !== false && !tc.pending &&
                        t.scheduled_continuations?.length) && !(
                        tc.name === "present_options" &&
                        !tc.pending &&
                        tc.ok !== false
                      ),
                  );
                  const preview = !isSummary && t.report_path ? t.reply_preview : undefined;
                  const reply = preview || t.reply;
                  const inlineTask = isInlineOnlySubtask ? turnSubtasks[0] : undefined;
                  const inlineReport = inlineTask?.delivery_report_path === undefined
                    ? inlineTask?.report_path : inlineTask.delivery_report_path;
                  const inlineReply = preview || (inlineTask?.status === "done" && inlineTask.result
                    ? (inlineReport ? t.reply : inlineTask.result) : "");

                  return (
                    <article
                      key={t.id}
                      id={"turn" + t.id}
                      data-turn-id={t.id}
                      className={
                        (target === t.id ? "flash " : "") +
                        (isCallback ? "callback-turn" : "")
                      }
                    >
                      {show && !t.attention_cards?.length && <time>{timestamp}</time>}
                      {!isSummary && isContinuation && <ContinuationBanner turn={t} />}
                      {t.attention_cards && <AttentionCards cards={t.attention_cards} timestamp={timestamp} />}
                      {!isContinuation && !isCallback && !isUiCardOnly && hasUserBubbleContent(t) && (
                        <div className="mine-row">
                          <div className="actions">
                            {quoteButton(t, "user")}
                          </div>
                          <div className="mine" data-neko-part="bubble-user">
                            <MentionLabels items={t.mentions} onOpen={openSearchItem} />
                            <QuoteBlock value={t} />
                            <ChatMarkdown text={t.content} user quoteTurn={t.id} />
                            <MessageAttachments turn={t} api={api} open={openAttachment} preview={openImagePreview} />
                            {t.steer_status === "queued" && (
                              <small className="chat-queue-label">{tr("排队中")}</small>
                            )}
                          </div>
                        </div>
                      )}
                      {showsReply(t) && <div className="reply">
                        <div className="reply-body" data-neko-part="bubble-assistant">
                          <div className="reply-byline">
                            <img className="reply-avatar" src={resolveThemeAsset("avatar")} alt={tr("助手")} />
                            <strong>Neko</strong><time dateTime={t.created_at} title={timestamp}>{timestamp.slice(-5)}</time>
                          </div>
                          {!isSummary && isCallback && (
                            <CallbackBanner status={t.callback_status} meta={t.callback_meta} quotedText={t.quoted_text} />
                          )}
                          {t.scheduled_continuations?.map(plan => <ScheduledContinuation key={plan.plan_id} plan={plan} />)}
                          {toolsToShow.length > 0 && <ToolChips items={toolsToShow} openWiki={(id) => openWiki({ kind: "page", id })} />}
                          {isInlineOnlySubtask ? (
                            <>
                              <ChatSubtaskCards tasks={turnSubtasks} renderTask={taskCard} json={json} />
                              {inlineReply && <ChatMarkdown text={inlineReply} reportPath={inlineReport} quoteTurn={t.reply?.trim() ? t.id : undefined} />}
                            </>
                          ) : (
                            <>
                              {isStreaming ? (
                                <CatThinking liveStatus={liveStatus} theme={pluginAppearance.current?.thinking}
                                  stop={() => void stopChat(t.id)} stopping={stoppingId === t.id}>
                                  {toolsToShow.length > 0 && <ToolSteps items={toolsToShow} />}
                                </CatThinking>
                              ) : reply ? (
                                <ChatMarkdown text={reply} reportPath={t.report_path || t.subtask_report_path} quoteTurn={t.id} />
                              ) : t.decision || t.reply_media?.length ? null : (
                                tr("回复已中断")
                              )}
                              {approvals
                                .filter((a) => a.scope_type === "main_chat" && a.message_id === t.id)
                                .map((a) => (
                                  <ApprovalCard
                                    key={a.id}
                                    item={a}
                                    onResolve={resolveApproval}
                                  />
                                ))}
                            </>
                          )}
                          <ReplyMediaGallery items={t.reply_media} api={api} open={openImagePreview} />
                          {!isSummary && !isStreaming && !!t.memory_refs?.length && <MemoryRefsCapsule refs={t.memory_refs} api={api}
                            signal={workbenchSession.current.signal} revision={memoryRevision} changed={memoryChanged} notify={setToast}
                            openConversation={(id) => go("主会话", id)}
                            openWiki={(id, asOf) => openWiki({ kind: "page", id, asOf })} />}
                          {!isSummary && isCallback && t.callback_subtask_id && (
                            <CallbackDelivery id={t.callback_subtask_id} meta={t.callback_meta}
                              reportPath={t.subtask_report_path} reportChars={t.subtask_report_chars}
                              json={json} api={api} subscribe={subscribeEvents} blocked={changing}
                              source={queue.tasks[t.callback_subtask_id]}
                              routes={allSubtaskRoutes}
                              approvals={approvals.filter((a) => a.subtask_id === t.callback_subtask_id)}
                              onResolveApproval={resolveApproval}
                              act={(action, body) => mutate(`subtasks/${t.callback_subtask_id}/${action}`, body ?? {}, "POST")}
                            />
                          )}
                          {!isSummary && <PlanChain nodes={timelines.get(t.id)} onDraft={text => {
                            setDraft(prev => prev ? `${prev}\n${text}` : text);
                            input.current?.focus();
                          }}>
                            {drawerDeliveries(t, timelines.get(t.id)).map(task => (
                              <CallbackDelivery key={task.id} id={task.id} meta={task.callback_meta}
                                executionLabel={tr("查看 #{0} 执行轨迹", task.id)}
                                reportPath={task.report_path} reportChars={task.report_chars}
                                json={json} api={api} subscribe={subscribeEvents} blocked={changing}
                                source={queue.tasks[task.id]} routes={allSubtaskRoutes}
                                approvals={approvals.filter(a => a.subtask_id === task.id)}
                                onResolveApproval={resolveApproval}
                                act={(action, body) => mutate(`subtasks/${task.id}/${action}`, body ?? {}, "POST")}
                              />
                            ))}
                          </PlanChain>}
                          {turnDecision && (
                            <DecisionList card={turnDecision} id={t.id} turns={turns} states={decisions.states}>
                            {submitting => <DecisionCard
                              turnId={t.id}
                              decision={turnDecision}
                              disabled={
                                changing || isStreaming ||
                                (!(turnDecision.attention_source || turnDecision.budget_pause) && (!model || (exhausted && !canFallback)))
                              }
                              submitting={submitting}
                              onSubmit={(text, decision_reply) =>
                                send({ text, decision_reply })
                              }
                              onDismiss={(mode) => void closeDecision(t.id, mode)}
                            />}
                            </DecisionList>
                          )}
                          {!isSummary && !!t.ui_cards?.length && (
                            <div className="pvc-ui-cards" aria-label={tr("插件看板")}>
                              {t.ui_cards.slice(0, 2).map((card) => (
                                <PluginViewCard
                                  key={`${card.plugin_id}:${card.view_id}:${card.deep_link ?? ""}`}
                                  onOpen={workbenchLink(card.plugin_id, card.deep_link)
                                    ? () => openWorkbenchLink(card.plugin_id, card.deep_link) : undefined}
                                  card={card}
                                  renderView={renderPluginView}
                                  subscribeEvents={subscribeEvents}
                                  surface="chat_card"
                                  onAsk={(prompt) => {
                                    setDraft(prompt);
                                    input.current?.focus();
                                  }}
                                />
                              ))}
                            </div>
                          )}
                          {!isInlineOnlySubtask && turnSubtasks.length > 0 && (
                            <ChatSubtaskCards tasks={turnSubtasks} renderTask={taskCard} json={json} />
                          )}
                          {!isSummary && !isCallback && t.report_path && (
                            <ReportChip id={t.id} endpoint={`messages/${t.id}/report`}
                              filename={t.report_path} chars={t.report_chars}
                              fallbackTitle={tr("完整回复报告")} json={json} />
                          )}
                          {[...subtaskRefs.values()].map(ref => (
                            <button key={ref.id} type="button" className="subtask-moved-ref"
                              onClick={() => go("主会话", ref.anchor_message_id)}>
                              {tr("子任务 #")}{ref.id} {tr("已在新回复中继续 · 点击跳转")} <ArrowUpRight />
                            </button>
                          ))}
                          {!isStreaming && summarySources && <ContinuationSources tasks={summarySources} />}
                          {showControls && controls(
                            t,
                            !isTransitionalReply(
                              t,
                              turnSubtasks,
                              isInlineOnlySubtask,
                            ),
                          )}
                        </div>
                      </div>}
                    </article>
                  );
                })}
              </section>
            )
          ) : (
            <section className={category ? "list topic-overview" : "list"}>
              <div className={category ? "space-toolbar" : undefined}>
                <label className="search">
                  <Search />
                  <input
                    type="search"
                    aria-label={category ? tr("搜索空间记录") : undefined}
                    placeholder={tr("搜索{0}记录", title)}
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value);
                      setLimit(100);
                    }}
                  />
                </label>
                {currentSpace && (
                  <SpaceManagement
                    key={currentSpace.slug}
                    space={currentSpace}
                    canDelete={domains.length > 1}
                    busy={!!spaceAction}
                    request={spaceRequest}
                    notify={(message) => setToast({ message })}
                  />
                )}
              </div>
              {category ? (
                <>
                  <div className="filters" aria-label={tr("主题状态")}>
                    {(["all", "active", "paused", "done", "archived"] as const).map((status) =>
                      <button type="button" key={status} className="pill" aria-pressed={topicStatus === status}
                        onClick={() => setTopicStatus(status)}>
                        {status === "all" ? tr("全部") : topicStatusLabels[status]}
                      </button>)}
                  </div>
                  <SpaceTopicsView
                    data={spaceResource.data && topicStatus !== "all" ? {
                      ...spaceResource.data, topics: spaceResource.data.topics.filter((topic) => topic.status === topicStatus),
                    } : spaceResource.data}
                    error={spaceResource.error}
                    searched={!!topicSearch}
                    locate={(id) => go("主会话", id)}
                    quote={quoteTopicTurn}
                    open={(id) => {
                      listSource.current = { space: category, search };
                      go(topicHash(id, { space: category }));
                    }}
                    update={updateTopic}
                    dismiss={dismissTopicAction}
                  />
                </>
              ) : (
                <>
                  {filters.length > 0 && (
                    <div className="filters">
                      {["", ...filters].map((k) => (
                        <button
                          key={k}
                          className="pill"
                          aria-pressed={selectedFilter === k}
                          onClick={() => {
                            setFilter(k);
                            setLimit(100);
                          }}
                        >
                          {scenes[k as Scene]?.name || k || tr("全部")}
                        </button>
                      ))}
                    </div>
                  )}
                  {!matching.length && !indexing && (
                    <div className="empty">
                      <img
                        src={resolveThemeAsset(search || selectedFilter ? "empty_search" : "empty_default")}
                        alt=""
                      />
                      {search || selectedFilter
                        ? tr("没有匹配的记录")
                        : tr("暂无{0}记录", title)}
                    </div>
                  )}
                  {indexing && <p>{tr("正在查找更早记录…")}</p>}
                  {matching.slice(0, limit).map((t) => (
                    <article className={"card " + tone(t.domain)} key={t.id}>
                      <div className="row">
                        {archive ? (
                          source(t) + (t.filed ? tr(" · 已收起") : "")
                        ) : t.filed ? (
                          tr("已收起")
                        ) : (
                          source(t)
                        )}
                        <time>{stamp(t.created_at)}</time>
                      </div>
                      {archive ? (
                        <details>
                          <summary>
                            <span>
                              {excerpt(t.attention_cards?.[0]?.title || t.content || t.quoted_text || "", 48) ||
                                t.attachment}
                              {t.reply && <small>{excerpt(t.reply, 80)}</small>}
                            </span>
                            <ChevronDown />
                          </summary>
                          {t.attention_cards && <AttentionCards cards={t.attention_cards} />}
                          {(t.content || t.attachment) && (
                            <div className="text">
                              <MentionLabels items={t.mentions} onOpen={openSearchItem} />
                              <QuoteBlock value={t} />
                              <Markdown text={t.content} inline />
                              <MessageAttachments turn={t} api={api} open={openAttachment} preview={openImagePreview} />
                            </div>
                          )}
                          <div className="text">
                            {t.reply && <Markdown text={t.reply} />}
                            <ReplyMediaGallery items={t.reply_media} api={api} open={openImagePreview} />
                            {t.callback_subtask_id && t.subtask_report_path && (
                              <ReportChip id={t.callback_subtask_id} filename={t.subtask_report_path}
                                chars={t.subtask_report_chars} fallbackTitle={tr("后台任务完整报告")} json={json} />
                            )}
                            {!t.subtask_report_path && t.report_path && (
                              <ReportChip id={t.id} endpoint={`messages/${t.id}/report`}
                                filename={t.report_path} chars={t.report_chars}
                                fallbackTitle={tr("完整回复报告")} json={json} />
                            )}
                            {t.decision && (
                              <DecisionCard
                                turnId={t.id}
                                decision={t.decision}
                                readOnly
                              />
                            )}
                          </div>
                        </details>
                      ) : (
                        <>
                          {t.attention_cards && <AttentionCards cards={t.attention_cards} />}
                          {(t.content || t.attachment) && (
                            <div className="text">
                              <MentionLabels items={t.mentions} onOpen={openSearchItem} />
                              <QuoteBlock value={t} />
                              <Markdown text={t.content} inline />
                              <MessageAttachments turn={t} api={api} open={openAttachment} preview={openImagePreview} />
                            </div>
                          )}
                          {(t.reply || t.decision || Boolean(t.reply_media?.length)) && (
                              <div className="text">
                                {t.reply && <Markdown text={t.reply} />}
                                <ReplyMediaGallery items={t.reply_media} api={api} open={openImagePreview} />
                                {t.callback_subtask_id && t.subtask_report_path && (
                                  <ReportChip id={t.callback_subtask_id} filename={t.subtask_report_path}
                                    chars={t.subtask_report_chars} fallbackTitle={tr("后台任务完整报告")} json={json} />
                                )}
                                {!t.subtask_report_path && t.report_path && (
                                  <ReportChip id={t.id} endpoint={`messages/${t.id}/report`}
                                    filename={t.report_path} chars={t.report_chars}
                                    fallbackTitle={tr("完整回复报告")} json={json} />
                                )}
                                {t.decision && (
                                  <DecisionCard
                                    turnId={t.id}
                                    decision={t.decision}
                                    readOnly
                                  />
                                )}
                              </div>
                            )}
                        </>
                      )}
                      <div className="row">
                            {controls(t, Boolean(t.reply.trim()))}
                            {t.content && (
                              <details>
                                <summary>{tr("对我的原话操作")}</summary>
                                <Quick
                                  turn={t}
                                  role="user"
                                  visit={visit}
                                  request={request}
                                />
                              </details>
                            )}
                        {!t.filed ? (
                          <button
                            className="locate"
                            onClick={() => go("主会话", t.id)}
                          >
                            {tr("定位原文")} <ArrowUpRight />
                          </button>
                        ) : null}
                      </div>
                    </article>
                  ))}
                  {matching.length > limit && (
                    <button className="pill" onClick={() => setLimit(limit + 100)}>
                      {tr("加载更早记录")}
                    </button>
                  )}
                </>
              )}
            </section>
          )}
        </main>
        {hasChatThread && (
          <div className="chat-return" inert={!showReturnButton}>
            <button
              type="button"
              aria-label={tr("回到底部")} title={tr("回到底部")}
              aria-controls="chat-feed"
              onClick={() => chatScroll.current?.scrollToBottom(
                matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
              )}
            >
              <ArrowDown aria-hidden="true" />
            </button>
          </div>
        )}
        {chat && !locked && (
          <footer>
            {stats?.context_state?.handoff &&
              !stats.context_state.handoff.consumed &&
              dismissedHandoffId !== stats.context_state.handoff.id && (
                <HandoffBanner
                  handoff={stats.context_state.handoff}
                  compaction={stats.context_state.compaction}
                  keepRecent={stats.context_state.keep_recent_turns}
                  onInspectSummary={() => setCompactOpen(true)}
                  onDismiss={() =>
                    setDismissedHandoffId(stats.context_state?.handoff?.id)
                  }
                />
              )}
            {exhausted && (
              <div className="warning">
                {tr("云端预算已用完")}
                {canFallback ? tr("，将使用本机模型") : tr("，草稿已保留")}
                <button type="button"
                  onClick={() => {
                    choose(local);
                    if (explicitCloud)
                      setDraft(
                        draft
                          .trimStart()
                          .replace(
                            /^\/(?:dispatch|派发)\s+(?:deepseek|auto)\b/i,
                            "/dispatch agy",
                          ),
                      );
                  }}
                >
                  {tr("切到本机模型")}
                </button>
              </div>
            )}
            <ChatComposer
              api={api} mentions={mentions} onMentions={setMentions}
              voiceConfigured={stats?.settings?.stt_configured === true} onVoiceConnection={() => setDevicesOpen(true)}
              voiceDraftBusy={voiceDraftBusy} permissions={composerPermissions}
              selectionFeed={mobile ? undefined : feed} quote={quote} quotePreview={quote && <QuoteBlock value={quote} />}
              files={files} draft={draft}
              followupDraft={followupDraft ? {
                apply: () => fillFollowup(followupDraft, true), dismiss: () => setFollowupDraft(undefined),
              } : undefined}
              pluginDraft={pluginDraft} onPluginChoice={choosePluginCompose}
              onClearPluginQuote={() => setPluginDraft(current => ({ ...current, reference: undefined }))}
              onReturnWorkbench={pluginDraft.reference && workbenchLink(pluginDraft.reference.pluginId, pluginDraft.reference.returnHash) ?
                () => openWorkbenchLink(pluginDraft.reference!.pluginId, pluginDraft.reference!.returnHash) : undefined}
              pluginTextTooLong={!!pluginDraft.reference && Array.from(withPluginQuote(draft.trim(), pluginDraft.reference, dispatchPrefix)).length > CHAT_TEXT_LIMIT}
              disabled={preparingImages || changing || versionUpdate.switchingNow || !model || Boolean(exhausted && !canFallback)}
              input={input} failedChat={failedChat}
              onQuote={setQuote} onFiles={replaceFiles} onDraft={setDraft}
              chooseAttachments={chooseAttachments}
              removeFailed={(index) => setFailedChat((current) => current.filter((_, i) => i !== index))}
              send={send}
            />
          </footer>
        )}
      </div>
      <ModalDialog
        ref={detailViewModal}
        className="app-drawer"
        open={!locked && Boolean(detailViewCard)}
        sheet
        aria-label={detailViewCard?.title || tr("插件看板详情")}
        onDismiss={() => {
          setDetailViewCard(null);
          setDetailViewError("");
        }}
      >
        <header data-sheet-header>
          <SheetHandle />
          <h2>{detailViewCard?.title || tr("插件看板详情")}</h2>
          <div className="spacer" />
          <DialogClose />
        </header>
        <section className="app-drawer-body">
          {detailViewError ? (
            <p className="pvc-error" role="alert">{detailViewError}</p>
          ) : detailViewLoading && detailViewCard && !detailViewCard.rendered ? (
            <p className="pvc-empty">{tr("正在加载看板…")}</p>
          ) : detailViewCard ? (
            <PluginViewCard
              card={detailViewCard}
              renderView={renderPluginView}
              surface="briefing_drawer"
              onAsk={(prompt) => {
                dismissDialog(detailViewModal.current);
                dismissDialog(drawer.current);
                setDraft(prompt);
                input.current?.focus();
              }}
            />
          ) : null}
        </section>
      </ModalDialog>
      {devicesOpen && !locked && <DevicesDialog api={api} subscribe={subscribeEvents}
        onDismiss={() => setDevicesOpen(false)} openDoctor={() => setDoctorOpen(true)} openPlugins={() => {
          if (go("插件")) setDevicesOpen(false);
        }} />}
      {!locked && quickScope && <QuickSearchDialog api={api} initialScope={quickScope} onDismiss={() => setQuickScope(undefined)}
        onOpen={openSearchItem} onQuote={quoteSearchItem} />}
      {!locked && searchDetail && <SearchDetailDialog key={`${searchDetail.kind}:${searchDetail.id}`} item={searchDetail} api={api}
        spaceName={slug => scenes[slug]?.name || tr("已归类")} onDismiss={() => setSearchDetail(undefined)}
        onQuote={turn => quoteIntoChat(turn.id, turn.content)} onRestore={async turn => {
          if (!await mutate(`messages/${turn.id}`, { filed: false })) return false;
          setSearchDetail(undefined);
          go("主会话", turn.id);
          return true;
        }} />}
      {!locked && doctorOpen && <DoctorPanel api={api} onDismiss={() => setDoctorOpen(false)} onAction={followDoctorAction} />}
      <VersionDialog open={versionOpen} onDismiss={() => setVersionOpen(false)}
        build={newBuild} onRefresh={refreshBuild} update={versionUpdate} />
      <ModalDialog
        ref={drawer}
        className={panel === "子任务" ? "app-drawer subtask-board-drawer"
          : panel === "模型与额度" ? "app-drawer settings-drawer" : "app-drawer"}
        open={Boolean(panel)}
        sheet
        aria-label={panel && tr(panel)}
        onDismiss={() => {
          setPanel(undefined);
          setTaskFocus(undefined);
          setTaskComposerOpen(false);
          setQuickEntryError("");
        }}
      >
        <header data-sheet-header>
          <SheetHandle />
          <h2>{panel && tr(panel)}</h2>
          <div className="spacer" />
          {panel === "子任务" && <button type="button" className="board-new-task" aria-expanded={taskComposerOpen}
            aria-controls="board-task-composer" onClick={() => setTaskComposerOpen(open => !open)}>
            {taskComposerOpen ? tr("收起新建") : tr("新建任务")}
          </button>}
          {panel === "模型与额度" && <button type="button" className="pill batch-doctor-entry" aria-haspopup="dialog" onClick={() => setDoctorOpen(true)}>
            <Stethoscope aria-hidden="true" />{tr("系统一键体检")}
          </button>}
          <DialogClose />
        </header>
        {toastInDrawer && toastNotice}
        <section className="app-drawer-body" key={panel} ref={drawerBody}>
          {panel && !versionOpen && (newBuild || versionUpdate.restartNotice) &&
            <VersionNotice build={newBuild} onRefresh={refreshBuild} update={versionUpdate} onOpen={openVersion} />}
          {warning}
          {panel === "子任务" && (
            <>
              <div id="board-task-composer" hidden={!taskComposerOpen}>
                <form
                  className="card"
                  onSubmit={async (e) => {
                    e.preventDefault();
                    const prompt = newTaskPrompt.trim();
                    if (!prompt) return;
                    const payload: Record<string, any> = {
                      prompt,
                      target_provider: newTaskProvider,
                    };
                    if (newTaskTitle.trim()) payload.title = newTaskTitle.trim();
                    if (newTaskModel) payload.target_model = newTaskModel;
                    if (taskLevels?.length) {
                      payload.target_effort = taskLevels.includes(taskEffort) ? taskEffort : "";
                    }
                    const ok = await mutate("subtasks", payload, "POST");
                    if (ok) {
                      setNewTaskTitle("");
                      setNewTaskPrompt("");
                      setToast({ message: tr("已加入后台处理队列") });
                    }
                  }}
                >
                  <strong>{tr("新建后台任务")}</strong>
                  <div className="drawer-select-stack">
                    <CustomSelect
                      ariaLabel={tr("执行器")}
                      value={newTaskProvider}
                      options={[
                        {
                          value: "auto",
                          label: tr("智能自动"),
                          badge: tr("优先本机配置"),
                          badgeTone: "default",
                          description: tr("根据你的偏好自动选择可用的服务"),
                        },
                        ...Object.keys(allSubtaskRoutes).map((key) => {
                          const meta = resolveProviderMeta(key, stats?.providers);
                          return {
                            value: key,
                            label: meta.name,
                            dotColor: meta?.color,
                            description: allSubtaskRoutes[key]?.[0]
                              ? tr("默认模型：{0}", allSubtaskRoutes[key][0])
                              : undefined,
                          };
                        }),
                      ]}
                      onChange={(val) => {
                        setNewTaskProvider(val);
                        setNewTaskModel("");
                        setTaskEffort("");
                      }}
                    />
                    {activeSubtaskModels.length > 0 && (
                      <CustomSelect
                        ariaLabel={tr("子任务模型")}
                        value={newTaskModel}
                        options={[
                          {
                            ...modelOption(newTaskProvider, activeSubtaskModels[0]),
                            value: "",
                            label: tr("默认模型"),
                            badge: displayModel(newTaskProvider, activeSubtaskModels[0]).title,
                            badgeTone: "default",
                            description: tr("使用该服务的首选模型"),
                          },
                          ...activeSubtaskModels.map((m) => modelOption(newTaskProvider, m)),
                        ]}
                        onChange={(val) => {
                          if (val !== newTaskModel) setTaskEffort("");
                          setNewTaskModel(val);
                        }}
                      />
                    )}
                    <EffortSelector
                      options={taskLevels}
                      value={taskEffort}
                      onChange={setTaskEffort}
                    />
                  </div>
                  <input
                    type="text"
                    placeholder={tr("任务标题（可选）")}
                    maxLength={100}
                    value={newTaskTitle}
                    onChange={(e) => setNewTaskTitle(e.target.value)}
                  />
                  <textarea
                    rows={3}
                    className="drawer-textarea"
                    placeholder={tr("写下想交给后台深入调研或处理的事项…")}
                    value={newTaskPrompt}
                    onChange={(e) => setNewTaskPrompt(e.target.value)}
                    required
                  />
                  <button
                    className="primary"
                    type="submit"
                    disabled={
                      changing ||
                      !newTaskPrompt.trim() ||
                      !Object.keys(allSubtaskRoutes).length
                    }
                  >
                    <Send />
                    {tr("开始处理")}
                  </button>
                </form>
                <div className="card">
                  <small>{tr("或在对话框快捷填入：")}</small>
                  <div
                    className="filters"
                    style={{ marginTop: 8, marginBottom: 0 }}
                  >
                    {Object.entries(allSubtaskRoutes).map(
                      ([route, routeModels]) => (
                        <button
                          key={route}
                          className="pill"
                          disabled={busy || files.length > 0}
                          onClick={() => {
                            dismissDialog(drawer.current);
                            go("主会话");
                            setDraft(
                              "/dispatch " +
                                route +
                                " " +
                                draft.replace(
                                  dispatchPrefix,
                                  "",
                                ),
                            );
                            requestAnimationFrame(() => input.current?.focus({ preventScroll: true }));
                          }}
                        >
                          <Terminal />
                          {runnerLabels[route] || route} ({routeModels[0]})
                        </button>
                      ),
                    )}
                  </div>
                </div>
              </div>
              {queue.warning && <p role="alert">{queue.warning}</p>}
              <SubtaskBoard tasks={tasks} filter={taskFilter} setFilter={setTaskFilter} expansion={boardExpansion}
                setExpansion={(key, expanded) => setBoardExpansion(previous => ({ ...previous, [key]: expanded }))}
                renderTask={taskCard} />
            </>
          )}
          {panel === "模型与额度" && stats && (
            <>
              <LanguagePicker save={async patch => {
                const generation = authGeneration.current;
                const response = await api("settings", {
                  method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(patch),
                });
                const updated: LanguageSettings = await response.json();
                if (generation !== authGeneration.current) return;
                await setLanguages(updated);
              }} />
              <nav className="quota-nav" aria-label={tr("模型与额度快捷入口")}>
                <button type="button" onClick={() => revealSetting("usage")}>{tr("运行统计")}</button>
                <button type="button" onClick={() => revealSetting("main-model")}>{tr("主会话模型")}</button>
                <button type="button" onClick={() => revealSetting("routing")}>{tr("模型分配偏好")}</button>
                {stats.settings?.delivery_gate_enabled != null && <button type="button"
                  onClick={() => revealSetting("delivery-settings")}>{tr("推送防刷屏")}</button>}
                {stats.settings && <button type="button"
                  onClick={() => revealSetting("web-search")}>{tr("联网搜索")}</button>}
              </nav>
              <SettingsSection id="limits" label={tr("账号与额度")} value={accounts.error ? tr("查询异常")
                : quotasLoading || accounts.checking ? tr("正在加载…")
                : tr("{0} 个可用模型服务", Object.values(allSubtaskRoutes).filter(routes => routes.length).length)}>
                <div className="row section-head-row" id="limits">
                  <h3>{tr("账号与额度")}</h3>
                  <button
                    type="button"
                    className="pill refresh-pill"
                    disabled={quotasLoading || accounts.checking}
                    onClick={() => { setUsageRefreshKey((key) => key + 1); void accounts.check(); }}
                  >
                    <RefreshCw className={quotasLoading ? "spin" : ""} />
                    {tr("刷新")}
                  </button>
                </div>
                {accounts.error && <p role="alert">{accounts.error}</p>}
                {!window.isSecureContext && (
                  <p>
                    {tr("当前连接未加密。请在服务器本机或 HTTPS 页面输入密钥和授权码。")}
                  </p>
                )}
                <Gauges
                  accounts={accounts}
                  providers={stats.providers} models={stats.models} routes={allSubtaskRoutes}
                  ollama={stats.models.ollama}
                  data={quotas}
                  usage={stats.usage}
                />
              </SettingsSection>
              <RuntimeUsage api={api} refreshKey={usageRefreshKey} providers={stats.providers} />
              <SettingsSection id="main-model" label={tr("主会话模型")}
                value={model ? displayModel(provider, model).title : tr("未配置")}>
                <div className="row model-nav" id="main-model">
                  <h3>{tr("主会话模型")}</h3>
                  <button type="button"
                    className="pill"
                    onClick={() =>
                      revealSetting("limits")
                    }
                  >
                    {tr("账号与额度")}
                  </button>
                  <button type="button"
                    className="pill"
                    onClick={() =>
                      revealSetting("routing")
                    }
                  >
                    {tr("模型分配偏好")}
                  </button>
                </div>
                <div className="card">{models()}</div>
                {resolveProviderMeta(provider, stats?.providers)?.multiModel &&
                  stats.models[provider] && (
                    <div className="card drawer-field-card">
                      <div className="drawer-field-head">
                        <span
                          className="ui-dot"
                          style={{
                            background:
                              resolveProviderMeta(provider, stats?.providers)?.color,
                          }}
                        />
                        <b>{resolveProviderMeta(provider, stats.providers).name} {tr("主模型")}</b>
                      </div>
                      <CustomSelect
                        ariaLabel={tr("主模型")}
                        disabled={blocked}
                        value={stats.models[provider] || ""}
                        options={(selectableModels[provider] || []).map((m) => modelOption(provider, m))}
                        onChange={(val) => choose(provider as ProviderKey, val)}
                      />
                    </div>
                  )}
                <div className="card drawer-field-card">
                  <MainEffortControl {...mainEffort} />
                </div>
              </SettingsSection>
              <VoiceSettings api={api} configured={stats.settings?.stt_configured === true} onChange={stt_configured => {
                setStats(current => current?.settings ? { ...current, settings: { ...current.settings, stt_configured } } : current);
              }} />
              <SettingsSection id="routing" label={tr("模型分配偏好")}
                value={routingConfigured ? tr("已配置") : tr("智能自动")}>
                <div className="card">
                  <b>{tr("告诉 Neko 哪类任务用哪个模型")}</b>
                  <p>
                    {tr("Neko 会参考这里的偏好自动分配任务。你也可以在对话里为某个任务指定模型。")}
                  </p>
                  <MemorySetting kind="instructions" onConfigured={setRoutingConfigured} api={api} disabled={blocked} notify={setToast}
                    openConversation={(id) => go("主会话", id)} changed={() => {
                      memoryChanged();
                      const signal = workbenchSession.current.signal;
                      void json("chat/stats").then((next) => { if (!signal.aborted) setStats(next); }).catch(() => {});
                    }} />
                </div>
              </SettingsSection>
              <SettingsSection id="workers" label={tr("后台任务用的模型")}
                value={resolveProviderMeta(stats.settings?.default_subtask_provider || "auto", stats.providers).name}>
                <div className="card drawer-field-card">
                  <b>{tr("子任务默认使用")}</b>
                  <p>{tr("没有匹配到偏好时使用。为单个任务指定模型后，以该任务的选择为准。")}</p>
                  <CustomSelect
                    ariaLabel={tr("子任务默认使用")}
                    disabled={blocked}
                    value={stats.settings?.default_subtask_provider || "auto"}
                    options={[
                      {
                        value: "auto",
                        label: tr("自动 · 从可用模型中选"),
                        badge: tr("默认"),
                        badgeTone: "default",
                      },
                      ...Object.keys(allSubtaskRoutes).map((k) => {
                        const meta = resolveProviderMeta(k, stats?.providers);
                        return {
                          value: k,
                          label: meta.name,
                          dotColor: meta?.color,
                          description: allSubtaskRoutes[k]?.[0]
                            ? tr("默认：{0}", allSubtaskRoutes[k][0])
                            : undefined,
                        };
                      }),
                    ]}
                    onChange={(val) =>
                      mutate("settings", { default_subtask_provider: val }, "PUT")
                    }
                  />
                  <div className="engine-list">
                    {subtaskProviders(stats.providers).map(
                      (k) => {
                        const avail = Boolean(allSubtaskRoutes[k]?.length);
                        return (
                          <div key={k} className="row engine-row">
                            <span className={"dot " + (avail ? "ok" : "off")} />
                            <span>{resolveProviderMeta(k, stats.providers).name}</span>
                            <small style={{ marginLeft: "auto" }}>
                              {avail
                                ? tr("已就绪 · {0}", allSubtaskRoutes[k][0])
                                : stats?.provider_notices?.[k] || tr("未配置")}
                            </small>
                          </div>
                        );
                      },
                    )}
                  </div>
                </div>
              </SettingsSection>
              {stats.settings?.context_idle_rotate_hours != null && <RotationSettings
                settings={stats.settings} busy={busy || changing} save={saveContextSettings} />}
              {stats.settings && <BudgetSettings
                settings={stats.settings}
                busy={changing}
                save={(patch) => mutate("settings", patch, "PUT")}
              />}
              {stats.settings?.delivery_gate_enabled != null && <DeliveryGateSettings settings={stats.settings}
                morningEnabled={hasMorningSchedule} busy={changing} save={saveDeliverySettings} />}
              {stats.settings && <WebSearchSettings
                settings={stats.settings}
                busy={changing || composerPermissions?.busy === true}
                save={(patch) => mutate("settings", patch, "PUT")}
              />}
              {stats.settings && <EventReviewSettings api={api} />}
              <SettingsSection id="privacy" label={tr("对话内容与隐私")}
                value={stats.settings?.include_profile_in_cloud === "true" ? tr("云端资料已开启") : tr("云端资料已关闭")}>
                <div className="card">
                  <p>
                    {tr("AGY、Codex 和 DeepSeek 会接收最近多轮对话、核心记忆摘要及最近子任务状态，并通过工具调用执行你的指令。")}
                  </p>
                  <label className="row privacy-check-row">
                    <input
                      type="checkbox"
                      checked={
                        stats.settings?.include_profile_in_cloud === "true"
                      }
                      onChange={(e) =>
                        mutate(
                          "settings",
                          { include_profile_in_cloud: e.target.checked },
                          "PUT",
                        )
                      }
                    />
                    {tr("允许云端模型读取「关于我」")}
                  </label>
                </div>
              </SettingsSection>
              {remaining != null && <SettingsSection id="fallback" label={tr("DeepSeek 本地预算策略")} value={enabledText(fallback)}>
                <div className="card">
                  <b>{tr("DeepSeek 本地预算策略")}</b>
                  <label className="row">
                    <input
                      type="checkbox"
                      checked={fallback}
                      onChange={(e) => {
                        setFallback(e.target.checked);
                        localStorage.fallback = String(e.target.checked);
                      }}
                    />
                    {tr("用完时自动切回本机模型")}
                  </label>
                </div>
              </SettingsSection>}
            </>
          )}
          {diagnosticsOpen && <SystemHealth health={health} />}
          {panel === "模型与额度" && <SettingsSection id="version" label={tr("应用版本")}
            value={versionUpdate.latest ? tr("有新版本") : versionUpdate.info?.current_version || tr("正在加载…")}>
            <VersionPanel update={versionUpdate} />
          </SettingsSection>}
          {panel === "定时任务" && (
            <>
              <div className="schedule-tabs" role="group" aria-label={tr("定时任务分类")}>
                <button type="button" aria-pressed={scheduleView === "watches"} onClick={() => setScheduleView("watches")}>{tr("有变化才提醒")}</button>
                <button type="button" aria-pressed={scheduleView === "routines"} onClick={() => setScheduleView("routines")}>{tr("早报与定时整理")}</button>
              </div>
              <div hidden={scheduleView !== "watches"}>
                <WatchSchedulePanel jobs={jobs.filter(job => job.kind === "custom_watch")} loading={!schedulesLoaded}
                  loadFailed={schedulesFailed} disabled={changing} refresh={() => {
                    setError("");
                    setSchedulesFailed(false);
                    setSchedulesLoaded(false);
                    void refreshSchedules().catch(() => {});
                  }}
                  save={async (payload, id) => {
                    if (id == null) await changeWatch("schedules", "POST", { kind: "custom_watch", ...payload });
                    else await changeWatch(`schedules/${id}`, "PATCH", payload);
                  }}
                  run={async id => (await changeWatch(`schedules/${id}/run`, "POST")).result}
                  toggle={async (id, enabled) => { await changeWatch(`schedules/${id}`, "PATCH", { enabled }); }}
                  remove={removeWatch} history={watchHistory} />
              </div>
              <div hidden={scheduleView !== "routines"}>
                <p>{tr("按 Neko 所在设备的时间运行，错过时当天补跑。")}</p>
                {schedulesLoaded && !schedulesFailed && !firstMorningJob && (
                  <div className="card" ref={morningSchedule}>
                    <b>{tr("每日早报")}</b>
                    <ScheduleTimeEditor creating label={tr("早报时间")}
                      initialTime="09:00"
                      action={tr("启用每日早报")} disabled={blocked}
                      save={(at) => mutate("schedules", { kind: "morning", at }, "POST")} />
                  </div>
                )}
                <form
                  className="card"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const data = new FormData(e.currentTarget);
                    const payload: Record<string, unknown> = {
                      kind: newJobKind,
                      at: data.get("at"),
                    };
                    if (newJobKind === "weekly_briefing" || newJobKind === "weekly_maintenance") {
                      payload.weekday = newJobWeekday;
                    }
                    mutate("schedules", payload, "POST");
                  }}
                >
                  <CustomSelect
                    ariaLabel={tr("任务类型")}
                    value={newJobKind}
                    options={Object.entries(kinds).map(([k, v]) => ({
                      value: k,
                      label: v,
                    }))}
                    onChange={(val) => { setNewJobKind(val as JobKind); setNewJobWeekday(val === "weekly_maintenance" ? 6 : 0); }}
                  />
                  {(newJobKind === "weekly_briefing" || newJobKind === "weekly_maintenance") && (
                    <CustomSelect
                      ariaLabel={tr("周报星期")}
                      value={String(newJobWeekday)}
                      options={WEEKDAY_OPTIONS}
                      onChange={(val) => setNewJobWeekday(Number(val))}
                    />
                  )}
                  <input
                    type="time"
                    name="at"
                    aria-label={tr("执行时间")}
                    required
                    defaultValue="08:00"
                  />
                  <button className="primary" disabled={blocked}>
                    {tr("创建任务")}
                  </button>
                </form>
                {routineJobs.map((j) => (
                  <div className="card" key={j.id} ref={j.id === firstMorningJob?.id ? morningSchedule : undefined}>
                    <b>
                      {kinds[j.kind] || j.kind}
                      {(j.kind === "weekly_briefing" || j.kind === "weekly_maintenance") &&
                        ` · ${WEEKDAY_OPTIONS[j.weekday ?? 0]?.label || tr("每周一")}`}
                    </b>
                    {(j.kind === "weekly_briefing" || j.kind === "weekly_maintenance") && (
                      <CustomSelect
                        ariaLabel={tr("修改周报星期")}
                        value={String(j.weekday ?? 0)}
                        options={WEEKDAY_OPTIONS}
                        onChange={(val) =>
                          void mutate("schedules/" + j.id, { weekday: Number(val) })
                        }
                      />
                    )}
                    <ScheduleTimeEditor initialTime={j.at} label={(kinds[j.kind] || j.kind) + tr("执行时间")}
                      action={tr("保存时间")} disabled={blocked || runningJobId === j.id || (j.kind === "dreaming" && isDreaming)}
                      save={(at) => mutate("schedules/" + j.id, { at })} />
                    <p>{j.enabled ? tr("已开启") : tr("已暂停")}</p>
                    {jobButtons(j)}
                    {j.last_run ? (
                      <details>
                        <summary>{tr("最近结果 ·")} {stamp(j.last_run)}</summary>
                        <div className="text">
                          <Markdown text={j.result} />
                        </div>
                      </details>
                    ) : (
                      <p>{tr("尚未运行")}</p>
                    )}
                  </div>
                ))}
              </div>
            </>
          )}
          {panel === "Dreaming 记忆" && (
            <>
              {quickEntries.length > 0 && (
                <>
                  <div className="plugin-quick-entry-bar" role="group" aria-label={tr("插件看板快捷入口")}>
                    {quickEntries.map((entry) => (
                      <button
                        key={entry.key}
                        type="button"
                        className="plugin-quick-entry-btn"
                        disabled={Boolean(quickEntryBusy)}
                        onClick={() => void openQuickEntry(entry)}
                        title={`${entry.pluginName} · ${entry.label}`}
                      >
                        {quickEntryBusy === entry.key ? (
                          <Loader2 className="spin" aria-hidden="true" />
                        ) : (
                          <LayoutDashboard aria-hidden="true" />
                        )}
                        <span>{entry.label}</span>
                      </button>
                    ))}
                  </div>
                  {quickEntryError && <p className="pvc-error" role="alert">{quickEntryError}</p>}
                </>
              )}
              <Library
                spaces={spaces}
                request={request}
                dest={dest}
                visit={visit}
              >
                {(space, clearSpace) => {
                  function locateDreamEvidence(id: number) {
                    dismissDialog(drawer.current);
                    go("主会话", id);
                  }
                  const spaceTodos = todos.filter((item) => {
                    const slug = item.space_slug || item.domain;
                    return !space || !slug || slug === space;
                  });
                  const reviewingDay = dreamDetailsOpen && !space ? dest.dreamDay || dreams[0]?.day : undefined;
                  const summaryConflictDay = cards.find(c => c.memory_conflicts?.length)?.day;
                  return <>
                    <DreamReportView
                      entries={dreams}
                      day={dest.dreamDay}
                      requireDay={dest.focus === "conflicts"}
                      conflictActions={{ api, refresh: refreshDreams, edit: dreamJump.edit, ask: (prompt) => {
                        dismissDialog(drawer.current);
                        keepDraftOrFill(prompt);
                      } }}
                      space={space}
                      spaceName={space && scenes[space]?.name}
                      clearSpace={clearSpace}
                      expanded={dreamDetailsOpen}
                      toggleExpanded={() => setDreamDetailsOpen((open) => !open)}
                      select={(dreamDay) => {
                        requestedDreamDay.current = dreamDay;
                        setDreamDetailsOpen(false);
                        setDest({ tab: "记忆", dreamDay });
                      }}
                      locate={locateDreamEvidence}
                      enter={(space) => { dismissDialog(drawer.current); go(space); }}
                      toggle={(id, done) => mutate("tasks/" + id, { done })}
                      todoStates={new Map(todos.map((item) => [item.id, item.status === "done"]))}
                      resolveProposal={resolveProposal}
                      resolving={resolvingProposal}
                      updateTopic={updateTopic}
                      dismissTopicAction={dismissTopicAction}
                    />

                    {!!cards.length && (
                      <div ref={briefingDetails} tabIndex={-1}>
                        <BriefingDetails cards={cards} resolveProposal={resolveProposal}
                          resolving={resolvingProposal} visit={visit} locate={locateDreamEvidence}
                          reviewingDay={reviewingDay ?? (dest.history?.date === briefingDate ? summaryConflictDay : undefined)}
                          onNotify={(message) => setToast({ message })} />
                      </div>
                    )}
                    <div className={"dream" + (isDreaming ? " is-dreaming" : "")}>
                      <img className={isDreaming ? "thinking" : ""} src={resolveThemeAsset(isDreaming ? "dream_active" : "dream_idle")} alt="" />
                      <div className="dream-body">
                        <b>
                          {isDreaming
                            ? tr("正在做梦 💭 · 整理记忆中…")
                            : dreamJob
                              ? dreamJob.enabled
                                ? tr("每日 ") + dreamJob.at + tr(" Dreaming 整理")
                                : tr("Dreaming 夜间整理已暂停")
                              : tr("尚未开启 Dreaming 夜间整理")}
                        </b>
                        {lastDreamRun && (
                          <p>{tr("最近整理 ·")} {stamp(lastDreamRun)}</p>
                        )}
                        {dreamStatus.last_status === "skipped" && dreamStatus.skip_reason === "no_new_signals" && (
                          <p role="status">{tr("没有新信号，已跳过本次夜间整理")}
                            {dreamStatus.last_skipped_at && <> · {stamp(dreamStatus.last_skipped_at)}</>}
                          </p>
                        )}
                        {dreamJob ? (
                          jobButtons(dreamJob)
                        ) : (
                          <button
                            disabled={blocked}
                            className="pill"
                            onClick={() =>
                              mutate(
                                "schedules",
                                { kind: "dreaming", at: "03:00" },
                                "POST",
                              )
                            }
                          >
                            {tr("开启每日 03:00 整理")}
                          </button>
                        )}
                        {!isDreaming && dreamNotice && (
                          <div className={"dream-feedback " + dreamNotice.kind}>
                            {dreamNotice.kind === "done" ? (
                              <CheckCircle2 />
                            ) : (
                              <AlertCircle />
                            )}
                            <span>
                              {dreamNotice.kind === "done"
                                ? tr("刚刚完成 · ") + dreamNotice.text
                                : dreamNotice.text}
                            </span>
                            {dreamNotice.kind === "done" && dreams.length > 0 && (
                              <button
                                type="button"
                                className="dream-jump"
                                onClick={() => {
                                  clearSpace();
                                  visit({ tab: "记忆", dreamDay: dreams[0].day });
                                }}
                              >
                                {tr("查看结果")}
                              </button>
                            )}
                          </div>
                        )}
                      </div>
                    </div>

                    <h3>{tr("每日 / 每周简报回看")}</h3>
                    <BriefingHistoryPanel
                      todayIso={briefingDate}
                      actOnLooseEnd={actOnLooseEnd} locateLooseEnd={locateLooseEnd} subscribeEvents={subscribeEvents}
                      initial={dest.history} openMemoryConflicts={openMemoryConflicts}
                      reviewingDay={reviewingDay ?? (!dest.history ? summaryConflictDay : undefined)}
                      fetchJson={json}
                      postJson={postJson}
                      onAskPrompt={(prompt) => {
                        dismissDialog(drawer.current);
                        setDraft(prompt);
                        input.current?.focus();
                      }}
                      canOpenWorkbench={sec => !!workbenchLink(sec.plugin_id, sec.deep_link)}
                      onOpenWorkbench={sec => openWorkbenchLink(sec.plugin_id, sec.deep_link)}
                      onOpenDetail={(sec) => {
                        dismissDialog(drawer.current);
                        void openBriefingPluginDetail(sec);
                      }}
                    />

                    <h3>
                      <UserRound
                        style={{ width: 15, height: 15, verticalAlign: -2 }}
                      />{" "}
                      {tr("关于我")}
                    </h3>
                    <div className="card">
                      <MemorySetting highlightHashes={dreamJump.highlight?.kind === "profile" ? dreamJump.highlight.pair_hash : undefined} kind="profile" sessionSignal={workbenchSession.current.signal} refreshRevision={memoryRefreshRevision}
                        api={api} notify={notifyMemoryPreference} changed={() => { dreamJump.clearHighlight(); memoryChanged(); }} onEntryUndo={refreshMemoryPreferences} openConversation={(id) => go("主会话", id)} />
                    </div>

                    <h3>
                      <SlidersHorizontal
                        style={{ width: 15, height: 15, verticalAlign: -2 }}
                      />{" "}
                      {tr("回复风格与习惯")}
                    </h3>
                    <div className="card">
                      <p className="drawer-card-hint">
                        {tr("告诉 Neko 你喜欢的回复方式和提醒偏好，之后的对话都会参考。")}
                      </p>
                      <MemorySetting highlightHashes={dreamJump.highlight?.kind === "behavior" ? dreamJump.highlight.pair_hash : undefined} kind="behavior" sessionSignal={workbenchSession.current.signal} refreshRevision={memoryRefreshRevision}
                        api={api} notify={notifyMemoryPreference} changed={() => { dreamJump.clearHighlight(); memoryChanged(); }} onEntryUndo={refreshMemoryPreferences} openConversation={(id) => go("主会话", id)} />
                    </div>

                    <h3>
                      <Sparkles
                        style={{ width: 15, height: 15, verticalAlign: -2 }}
                      />{" "}
                      Skills
                      {skillsList.length > 0 && tr(" · {0} 项", skillsList.length)}
                    </h3>
                    <SkillsManager
                      skills={skillsList}
                      providers={stats?.providers}
                      loading={skillsLoading}
                      onLoadDetail={loadSkillDetail}
                      onSave={saveSkill}
                      onDelete={deleteSkill}
                      onTogglePluginSkill={togglePluginSkill}
                      onClonePluginSkill={clonePluginSkill}
                    />

                    <h3>
                      {tr("日常待办 ·")}{" "}
                      {spaceTodos.filter((t) => t.status === "todo").length} {tr("项未完成")}
                    </h3>
                    <div className="card">
                      {spaceTodos.length ? (
                        spaceTodos.map((item) => (
                          <div key={item.id} className="todo-row">
                            <button
                              className={
                                "todo-pill " +
                                (item.status === "done" ? "done" : "")
                              }
                              disabled={changing}
                              onClick={() =>
                                mutate("tasks/" + item.id, {
                                  done: item.status !== "done",
                                })
                              }
                            >
                              {item.status === "done" ? (
                                <CheckSquare />
                              ) : (
                                <SquareIcon />
                              )}
                            </button>
                            <span
                              className={
                                "todo-row-text " +
                                (item.status === "done" ? "todo-done-text" : "")
                              }
                              title={item.content}
                            >
                              <span>{todoDisplaySummary(item)}</span>
                              {todoDisplayDetail(item) && (
                                <small className="todo-row-detail">{todoDisplayDetail(item)}</small>
                              )}
                            </span>
                            {item.due_at && (
                              <time className="todo-reminder" dateTime={item.due_at}>
                                {todoReminderLabel(item.due_at)}
                              </time>
                            )}
                          </div>
                        ))
                      ) : (
                        <p>{tr("暂无待办事项")}</p>
                      )}
                    </div>

                  </>;
                }}
              </Library>
            </>
          )}
        </section>
      </ModalDialog>
      {ready && inboxOpen && <PendingInboxDrawer submitting={decisions.states}
        items={inbox.items} receipts={inbox.receipts} proposalCount={inbox.proposal_count}
        clientId={nekoClientId()}
        pluginNames={Object.fromEntries((pluginDirectory.catalog?.items ?? []).map(({ manifest }) => [manifest.id, manifest.name]))}
        focusApprovalId={inboxApproval}
        onClose={() => { setInboxApproval(undefined); setInboxOpen(false); }}
        onSubmit={submitInboxDecision} onDismissDecision={dismissInboxDecision}
        onApproval={(item, payload) => item.kind === "approval" ? resolveApproval(item.approval.id, payload, item) : Promise.resolve()}
        onLocate={(item, task) => {
          if (task && item.subtask_id) setInboxTask(item.subtask_id);
          else if (item.message_id) go("主会话", item.message_id);
        }}
        onProposals={() => {
          open("Dreaming 记忆");
          setProposalJump(true);
        }} />}
      {ready && inboxTask && <ExecutionDrawer key={inboxTask} id={inboxTask} source={queue.tasks[inboxTask]}
        json={json} api={api} subscribe={subscribeEvents} blocked={changing}
        close={() => setInboxTask(undefined)} routes={allSubtaskRoutes}
        approvals={approvals.filter(item => item.subtask_id === inboxTask)} onResolveApproval={resolveApproval}
        act={(action, body) => mutate(`subtasks/${inboxTask}/${action}`, body ?? {}, "POST")} />}
      {!locked && preview && (
        <ImageLightbox images={preview.images} initialIndex={preview.index} api={api}
          close={() => setPreview(undefined)} />
      )}
      {!locked && artifactPath && (
        <MarkdownArtifactPreview key={artifactPath} path={artifactPath}
          read={readMarkdownArtifact} close={() => openMarkdownArtifact("")} />
      )}
      </OpenMarkdownArtifact.Provider>
      </OpenTask.Provider>
    </div>
  );
}
const pwaInstall = createPwaInstall(window);
function updateStandaloneMode() {
  document.documentElement.classList.toggle("is-standalone", pwaInstall.isStandalone());
}
updateStandaloneMode();
pwaInstall.subscribe(updateStandaloneMode);

const disposeAppViewport = installAppViewport(window);
import.meta.hot?.dispose(pwaInstall.dispose);
import.meta.hot?.dispose(disposeAppViewport);
const root = createRoot(document.getElementById("root")!);
const pairCode = takePairCode(window.location, window.history);
const languages = listenLanguages();
import.meta.hot?.dispose(languages.dispose);
void languages.ready.then(() => {
  if (pairCode === null) {
    root.render(<App />);
  } else {
    root.render(<p className="pairing-boot" role="status" data-neko-protected="device-pairing">{tr("正在配对设备…")}</p>);
    void redeemDevicePairCode(pairCode).then(
      () => root.render(<App />),
      error => root.render(<App pairingError={
        error instanceof DevicePairError ? error.message : tr("设备配对失败，请重新扫码")
      } />),
    );
  }
});

if (import.meta.env.PROD && "serviceWorker" in navigator) {
  void navigator.serviceWorker.register("/sw.js").catch((error: unknown) => {
    console.warn("Service worker registration failed", error);
  });
}
