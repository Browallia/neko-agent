import {
  Activity, BarChart3, BookOpen, Bookmark, Bot, Braces, Briefcase, BriefcaseBusiness,
  Bug, Calculator, CalendarCheck, Camera, CheckSquare, Clock, Code2, Coffee, Coins,
  Compass, Cpu, Database, Dumbbell, Feather, FileText, Film, Flag, Flame, FlaskConical,
  FolderKanban, Gamepad2, Globe, GraduationCap, HeartPulse, Home, Landmark, Layers,
  Library, Lightbulb, LineChart, Mail, MapPin, Microscope, Music, Newspaper, NotebookPen,
  Package, PawPrint, PieChart, Plane, Plug, Rocket, Search, ShoppingBag, Sparkles,
  Star, Target, Terminal, TrainFront, TrendingUp, Utensils, Wallet, Workflow,
  Wrench, ClipboardList, type LucideIcon,
} from "lucide-react";

import { tr } from "../i18n/index.ts";
import type { Message } from "../i18n/messages.ts";

type Tone = "tech" | "study" | "work" | "finance" | "life";

type SpaceIcon = {
  key: string;
  label: string;
  keywords: string;
  Icon: LucideIcon;
  tone: Tone;
};

function group(label: Message, tone: Tone, entries: [string, Message, string, LucideIcon][]) {
  return {
    get label() { return tr(label); },
    icons: entries.map(([key, label, keywords, Icon]): SpaceIcon => ({ key, get label() { return tr(label); }, keywords, Icon, tone })),
  };
}

export const spaceIconGroups = [
  group("研发与 AI", "tech", [
    ["bot", "机器人", "人工智能 助手 agent robot", Bot],
    ["cpu", "芯片", "处理器 硬件 processor hardware", Cpu],
    ["terminal", "终端", "命令行 shell cli console", Terminal],
    ["code-2", "代码", "编程 开发 code2 programming", Code2],
    ["braces", "花括号", "源码 配置脚本 json syntax", Braces],
    ["sparkles", "星光", "生成 魔法 灵感 generation magic ai", Sparkles],
    ["workflow", "工作流", "编排 自动化 automation pipeline", Workflow],
    ["plug", "插头", "插件 接口 扩展 plugin integration", Plug],
    ["wrench", "扳手", "工具 维护 修复 tool repair", Wrench],
    ["bug", "缺陷", "错误 调试 debug issue", Bug],
    ["database", "数据库", "存储 SQL 表格 storage", Database],
    ["globe", "地球", "互联网 网页 世界 web network", Globe],
    ["rocket", "火箭", "发布 部署 上线 launch deploy", Rocket],
  ]),
  group("调研与学习", "study", [
    ["search", "搜索", "检索 查找 调研 discover research", Search],
    ["compass", "指南针", "探索 方向 explore direction", Compass],
    ["book-open", "书本", "阅读 读书 文档 read bookopen", BookOpen],
    ["library", "图书馆", "知识库 收藏 书架 wiki archive", Library],
    ["graduation-cap", "学士帽", "学习 教育 课程 education graduationcap", GraduationCap],
    ["microscope", "显微镜", "科学 观察 分析 science research", Microscope],
    ["flask-conical", "烧瓶", "实验 化学 化验 laboratory lab flaskconical", FlaskConical],
    ["lightbulb", "灯泡", "想法 创意 点子 idea inspiration", Lightbulb],
    ["file-text", "文档", "文件 报告 资料 document filetext", FileText],
    ["notebook-pen", "笔记本", "手记 日记 journal notebookpen", NotebookPen],
    ["newspaper", "报纸", "新闻 资讯 简报 news briefing", Newspaper],
    ["bookmark", "书签", "稍后阅读 标记 收藏 save favorite", Bookmark],
  ]),
  group("工作与项目", "work", [
    ["briefcase", "公文包", "工作 职业 办公 office career", Briefcase],
    ["briefcase-business", "商务包", "工作 商务 客户 work business briefcasebusiness", BriefcaseBusiness],
    ["folder-kanban", "项目看板", "协作 进度 任务项目 project folderkanban", FolderKanban],
    ["target", "靶心", "目标 计划 指标 objective goal", Target],
    ["flag", "旗帜", "里程碑 重点 milestone priority", Flag],
    ["check-square", "勾选框", "待办 清单 完成 todo task checksquare", CheckSquare],
    ["calendar-check", "日程", "日历 行程 签到 schedule calendarcheck", CalendarCheck],
    ["clock", "时钟", "时间 提醒 计时 time reminder timer", Clock],
    ["layers", "叠层", "分类 模块 组件 stack module", Layers],
    ["package", "包裹", "交付 快递 物流 delivery shipment", Package],
    ["clipboard-list", "记录板", "检查表 清单 表单 checklist clipboardlist", ClipboardList],
    ["mail", "邮件", "信箱 通知 邮箱 email inbox", Mail],
  ]),
  group("金融与数据", "finance", [
    ["trending-up", "上升趋势", "股票 行情 走势 股市 投资 stock trendingup", TrendingUp],
    ["line-chart", "折线图", "趋势 时序 指标 time series linechart", LineChart],
    ["bar-chart-3", "柱状图", "统计 对比 数据 analytics barchart3", BarChart3],
    ["pie-chart", "饼图", "比例 占比 分布 distribution piechart", PieChart],
    ["wallet", "钱包", "账单 预算 支出 记账 budget expense", Wallet],
    ["coins", "硬币", "收益 金钱 理财 money income", Coins],
    ["landmark", "银行", "机构 金融 账户 bank finance", Landmark],
    ["calculator", "计算器", "公式 算账 核算 math accounting", Calculator],
  ]),
  group("生活与出行", "life", [
    ["heart-pulse", "心率", "健康 医疗 心跳 health heartpulse", HeartPulse],
    ["activity", "脉冲", "活动 监测 运动 pulse monitor", Activity],
    ["dumbbell", "哑铃", "健身 训练 举重 gym fitness", Dumbbell],
    ["plane", "飞机", "旅行 机票 航班 travel flight", Plane],
    ["map-pin", "地图标记", "定位 景点 地点 location mappin", MapPin],
    ["train-front", "火车", "铁路 通勤 高铁 rail trainfront", TrainFront],
    ["utensils", "餐具", "美食 菜谱 吃饭 food recipe", Utensils],
    ["coffee", "咖啡", "生活 饮品 休息 茶 cafe break", Coffee],
    ["home", "房屋", "家庭 家居 住处 house family", Home],
    ["shopping-bag", "购物袋", "消费 商店 采购 shop shoppingbag", ShoppingBag],
    ["camera", "相机", "摄影 拍照 照片 photography photo", Camera],
    ["music", "音乐", "音频 乐器 歌单 audio playlist", Music],
    ["gamepad-2", "游戏手柄", "娱乐 游戏 电子游戏 gamepad2 gaming", Gamepad2],
    ["film", "胶片", "电影 影视 视频 movie video", Film],
    ["paw-print", "爪印", "宠物 猫狗 动物 pet pawprint", PawPrint],
    ["feather", "羽毛", "随笔 自由 写作 灵活 writing", Feather],
    ["star", "星星", "喜欢 重要 精选 favorite featured", Star],
    ["flame", "火焰", "热门 热度 打卡 hot fire streak", Flame],
  ]),
];

const icons = new Map(spaceIconGroups.flatMap(({ icons }) => icons.map((icon) => [icon.key, icon])));
const builtinIcons = new Map([
  ["life", "coffee"],
  ["daily", "calendar-check"],
  ["work", "briefcase-business"],
  ["stock", "trending-up"],
]);

export function resolveSpaceIcon({ slug, icon }: { slug?: string; icon?: string | null }): SpaceIcon {
  return icons.get(icon ?? "") ?? icons.get(builtinIcons.get(slug ?? "") ?? "") ?? icons.get("feather")!;
}

export function searchSpaceIcons(query: string) {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return spaceIconGroups;

  return spaceIconGroups.map(({ label, icons }) => ({
    label,
    icons: icons.filter((icon) => {
      const text = `${label} ${icon.label} ${icon.key} ${icon.key.replaceAll("-", " ")} ${icon.keywords}`.toLowerCase();
      return words.every((word) => text.includes(word));
    }),
  })).filter(({ icons }) => icons.length > 0);
}
