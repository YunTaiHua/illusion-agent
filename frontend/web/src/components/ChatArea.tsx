/**
 * @fileoverview 聊天区域组件
 *
 * Web 前端的主要对话显示区域，负责：
 * - 显示对话历史（按轮次分组）
 * - 显示待处理的工具调用
 * - 显示流式回复和思考过程
 * - 显示权限确认和问答模态框
 * - 自动滚动到底部
 *
 * @module ChatArea
 */

import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { t, type UiLanguage } from "../i18n";
import MessageBubble, {
  InterruptedToolBubble,
  PendingToolBubble,
  StreamingBuffer,
  StreamingReasoning,
  ThinkingBlock,
  useContentCollapse,
} from "./MessageBubble";
import {
  computeTurnFileStats,
  useStableTurns,
  useStableToolInputMap,
} from "../utils/turnGrouping";
import TurnFilesBar from "./TurnFilesBar";
import TurnNavigator, { type TurnNavItem } from "./TurnNavigator";
import WelcomeScreen from "./WelcomeScreen";
import { PermissionCard, QuestionCard } from "./ModalCard";
import type {
  PendingToolCall,
  TranscriptItem,
  TurnOutlineEntry,
} from "../types/protocol";

/** 消息列表收缩阈值：超过此轮次时折叠更早的消息 */
const COLLAPSE_TURN_THRESHOLD = 5;
/** 判定"已在底部附近"的像素容差（向下滚动到此范围内恢复跟随 */
const BOTTOM_THRESHOLD_PX = 80;
/** 平滑滚动保护窗：点击"回到底部"后此期间内跳过 instant 跟随滚动，避免打断动画 */
const SMOOTH_SCROLL_GUARD_MS = 420;
/** 平滑滚动事件忽略窗：平滑滚动进行中的 scroll 事件不参与跟随判定 */
const SMOOTH_EVENT_IGNORE_MS = 100;

function finalReplyIndex(items: TranscriptItem[]): number {
  for (let i = items.length - 1; i >= 0; i--) {
    const item = items[i]!;
    // 工具执行期间停止时，工具之前的说明仍属于过程。
    if (item.role === "tool" || item.role === "tool_result") break;
    if (item.role === "assistant" && item.text.trim()) return i;
  }
  return -1;
}

/**
 * 历史轮次是否「未正常完成」（用户停止/断线/错误）。
 *
 * 从轮尾向前扫描：最后一次工具调用之后必须存在助手最终正文才算完成；
 * 工具之后直接到轮首 → 中断。工具调用之前的助手前导文本不算最终回复
 * （恢复后的转录会保留它，不能用"任意 assistant 文本"判定）。
 *
 * 仅思考、无正文的尾部按中断处理（用户多在思考阶段停止；模型无正文
 * 直接结束的情况极少，两害相权取其常见者）。
 * plan 轮次由弹窗承载，不参与判定。
 *
 * @param items - 单轮转录项列表
 * @returns 是否未正常完成
 */
function isUnfinishedTurn(items: TranscriptItem[]): boolean {
  if (items.some((item) => item.role === "plan")) return false;
  for (let i = items.length - 1; i >= 0; i--) {
    const item = items[i]!;
    if (item.role === "tool" || item.role === "tool_result") return true;
    if (item.role === "assistant" && item.text.trim().length > 0) return false;
  }
  // 没有过程条目也没有最终输出（仅 user/system）：不判定为中断
  return false;
}

/**
 * 将一轮对话的 items 拆分为三部分：
 * - userItems：用户消息（始终可见）
 * - thinkingItems：工具调用 + 中间 assistant 消息（各自独立折叠）
 * - finalAssistant：最后一条含文本的 assistant 消息（始终可见，其 reasoning 独立折叠）
 *
 * 进行中的轮次里，所有 assistant 消息和流式正文都属于任务过程。
 * 整轮完成后才选出最终回复。
 *
 * @param items - 单轮转录项列表
 * @param streaming - 是否处于流式输出阶段
 * @returns 拆分结果
 */
function splitTurnItems(items: TranscriptItem[], streaming: boolean = false) {
  const userItems: TranscriptItem[] = [];
  const thinkingItems: TranscriptItem[] = [];
  let finalAssistant: TranscriptItem | null = null;

  const lastAssistantIdx = streaming ? -1 : finalReplyIndex(items);

  for (let i = 0; i < items.length; i++) {
    const item = items[i]!;
    if (item.role === "plan") {
      continue; // 跳过 plan 消息，由 ModalCard 处理
    }
    if (item.role === "user") {
      userItems.push(item);
    } else if (i === lastAssistantIdx) {
      finalAssistant = item;
    } else {
      thinkingItems.push(item);
    }
  }

  return { userItems, thinkingItems, finalAssistant };
}

interface LiveProcessProps {
  pendingToolCalls?: PendingToolCall[];
  assistantBuffer?: string;
  streamingReasoning?: string;
  reasoningStreaming?: boolean;
  liveContentRef?: (node: HTMLDivElement | null) => void;
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
  /** 模型请求重试进度（非空时思考指示器切换为重连进度文案） */
  retryStatus?: { attempt: number; max: number } | null;
}

/** 动态工具占用调用开始时的转录位置。折叠只隐藏已完成的条目。 */
export const TaskCompleteSection = memo(function TaskCompleteSection({
  streaming,
  lang,
  items,
  toolInputMap,
  finalReasoning,
  pendingToolCalls,
  assistantBuffer,
  streamingReasoning,
  reasoningStreaming,
  liveContentRef,
  onOpenExecution,
  terminated,
}: LiveProcessProps & {
  streaming: boolean;
  lang: UiLanguage;
  items: TranscriptItem[];
  toolInputMap: Map<string, Record<string, unknown>>;
  finalReasoning?: string;
  /** 本轮非正常完成（用户停止/流中断/错误）：过程块保持展开不自动折叠 */
  terminated?: boolean;
}) {
  const [openOverride, setOpenOverride] = useState<boolean | null>(null);
  const open = openOverride ?? (streaming || !!terminated);
  const [textVisible, setTextVisible] = useState(false);
  const liveReasoning = streamingReasoning?.trim() ? streamingReasoning : undefined;
  const liveText = assistantBuffer?.trim() ? assistantBuffer : undefined;
  const rows = useMemo(() => {
    const pending = new Map(pendingToolCalls?.map(call => [call.tool_use_id, call]));
    const completed = new Set(
      items.filter(item => item.role === "tool_result" && item.tool_use_id)
        .map(item => item.tool_use_id as string),
    );
    const nodes: ReactNode[] = [];
    let messageIndex = 0;
    for (const item of items) {
      const id = item.tool_use_id;
      if (item.role === "tool") {
        const call = id ? pending.get(id) : undefined;
        if (call) {
          nodes.push(<PendingToolBubble key={`tool:${id}`} call={call} lang={lang} onOpenExecution={onOpenExecution} />);
          pending.delete(call.tool_use_id);
        } else if (!id || (!completed.has(id) && !(item.sourceToolId && completed.has(item.sourceToolId)))) {
          nodes.push(<InterruptedToolBubble key={`tool:${id ?? messageIndex}`} item={item} lang={lang} />);
        }
      } else if (open && item.role !== "plan") {
        const key = item.role === "tool_result" && id ? `tool:${id}` : `message:${messageIndex++}`;
        nodes.push(<MessageBubble key={key} item={item} toolInputMap={toolInputMap} lang={lang} showActions={false} onOpenExecution={onOpenExecution} />);
      }
    }
    // 恢复或老快照可能只有在途工具数据，没有对应的开始条目。
    for (const call of pending.values()) {
      nodes.push(<PendingToolBubble key={`tool:${call.tool_use_id}`} call={call} lang={lang} onOpenExecution={onOpenExecution} />);
    }
    return nodes;
  }, [items, pendingToolCalls, open, toolInputMap, lang, onOpenExecution]);

  const { handleContextMenu: handleContentContextMenu } = useContentCollapse(
    () => setOpenOverride(false),
    "[data-thinking-block], [data-tool-row]",
  );

  return (
    <div className="my-1">
      {/* 三级标题：与最终回复 markdown 渲染的 h3（.prose h3 = 1.125em/700/主色）保持一致 */}
      <h3 className="text-lg font-bold text-content-primary">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpenOverride(!open)}
          className="flex items-center gap-2 transition-colors py-1 cursor-pointer"
        >
          <span>
            {t(lang, streaming ? "task_in_progress" : terminated ? "task_stopped" : "task_complete")}
          </span>
          <svg
            className={`w-4 h-4 transition-transform duration-150 ${open ? "rotate-90" : ""}`}
            viewBox="0 0 12 12"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M4.5 2.5L8 6L4.5 9.5" />
          </svg>
        </button>
      </h3>
      {/* 标题下方的分隔直线：浅色下 --border-medium 比 border-border-light 清晰可见 */}
      <div className="border-t border-border-medium" />
      {(rows.length > 0 || (open && finalReasoning) || liveReasoning || liveText) && (
        <div className="mt-1" ref={liveContentRef} onContextMenu={handleContentContextMenu}>
          {rows}
          {open && finalReasoning && <ThinkingBlock text={finalReasoning} lang={lang} />}
          {liveReasoning && (
            <StreamingReasoning
              text={liveReasoning}
              lang={lang}
              streaming={reasoningStreaming}
              autoCollapsed={!!liveText && textVisible}
            />
          )}
          {liveText && <StreamingBuffer text={liveText} lang={lang} onTextVisibleChange={setTextVisible} />}
        </div>
      )}
    </div>
  );
});

/**
 * TurnView 组件属性接口
 */
interface TurnViewProps extends LiveProcessProps {
  /** 单轮转录项列表（引用稳定：useStableTurns 结构化共享） */
  turn: TranscriptItem[];
  /** 该轮的绝对轮号（1-based：firstLoadedTurn + 本地序号；分叉/导航的定位键） */
  turnNumber: number;
  /** 是否为最后一轮 */
  isLastTurn: boolean;
  /** 回退到该轮需回退的轮次数（= 轮数 - 轮序号） */
  turnsToRewind: number;
  /** 是否忙碌（用于禁用消息操作） */
  busy: boolean;
  /** 当前轮是否仍在流式输出 */
  turnStreaming: boolean;
  /** 该轮非正常完成（用户停止/流中断/错误）：过程块保持展开不自动折叠 */
  terminated?: boolean;
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 工具输入映射（引用稳定） */
  toolInputMap: Map<string, Record<string, unknown>>;
  /** 撤销到指定轮次回调（App 传入，ChatArea 稳定包装） */
  onRewindToTurn?: (turnsToRewind: number) => void;
  /** 重新生成回调（App 传入，ChatArea 经 ref 稳定包装） */
  onRegenerate?: () => void;
  /** 分叉会话到该轮（保留前 turnNumber 轮；ChatArea 经 ref 稳定包装） */
  onForkTurn?: (turnsToKeep: number) => void;
  /** 是否为列表首轮（控制轮间间距） */
  hasTopGap: boolean;
  /** 点击变更文件打开预览：added/modified 传 'diff'，否则 + 'content'（引用稳定） */
  onOpenSessionFile: (path: string, kind: "content" | "diff") => void;
  /** 打开右栏执行详情（仅子智能体与命令） */
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
}

/**
 * 单轮渲染单元（memo 化）
 *
 * 流式 token 更新时，历史轮的 turn / isLastTurn / turnsToRewind / busy /
 * toolInputMap / 回调引用稳定，实时内容的变化只影响当前轮。
 */
const TurnView = memo(function TurnView({
  turn,
  turnNumber,
  isLastTurn,
  turnsToRewind,
  busy,
  turnStreaming,
  terminated,
  lang,
  toolInputMap,
  onRewindToTurn,
  onRegenerate,
  onForkTurn,
  hasTopGap,
  onOpenSessionFile,
  retryStatus,
  ...liveProcess
}: TurnViewProps) {
  const { userItems, thinkingItems, finalAssistant } = useMemo(
    () => splitTurnItems(turn, turnStreaming),
    [turn, turnStreaming],
  );

  // 文件变更条只在整轮结束后出现在轮尾。轮内（含后台续轮）继续隐藏，
  // 避免卡片在工具执行/思考过程中提前出现。
  const turnFilesFooter = useMemo(() => {
    if (turnStreaming || (isLastTurn && busy)) return null;
    const stats = computeTurnFileStats(turn);
    return stats.size > 0 ? (
      <TurnFilesBar lang={lang} rawPaths={[...stats.values()].map(s => s.raw)}
        stats={stats} onOpenFile={onOpenSessionFile} />
    ) : null;
  }, [turn, lang, onOpenSessionFile, turnStreaming, isLastTurn, busy]);

  // 分叉回调引用稳定：turnNumber 变化时才重建
  const handleFork = useCallback(() => {
    onForkTurn?.(turnNumber);
  }, [onForkTurn, turnNumber]);

  // 回调引用稳定：turnsToRewind / onRewindToTurn 变化时才重建
  const handleRewind = useCallback(() => {
    onRewindToTurn?.(turnsToRewind);
  }, [onRewindToTurn, turnsToRewind]);

  const finalReasoning = finalAssistant?.reasoning?.trim() ? finalAssistant.reasoning : undefined;
  const hasProcessHistory = thinkingItems.length > 0 || !!finalReasoning;
  // 会话重新载入后 terminatedTurns 已丢失：从转录结构补判中断轮次，
  // 让历史里的中断任务与实时中断一致地保持过程展开（最后活跃轮执行中不判定）
  const derivedTerminated = useMemo(
    () => !turnStreaming && !(isLastTurn && busy) && isUnfinishedTurn(turn),
    [turn, turnStreaming, isLastTurn, busy],
  );

  return (
    <div className={hasTopGap ? "pt-12" : ""} data-turn={turnNumber}>
      {userItems.map((item, msgIdx) => (
        <MessageBubble
          key={`u-${msgIdx}`}
          item={item}
          lang={lang}
          onRewind={onRewindToTurn ? handleRewind : undefined}
          actionsDisabled={busy}
        />
      ))}
      {(turnStreaming || hasProcessHistory) && (
        <TaskCompleteSection
          streaming={turnStreaming}
          lang={lang}
          items={thinkingItems}
          toolInputMap={toolInputMap}
          finalReasoning={finalReasoning}
          terminated={terminated || derivedTerminated}
          {...liveProcess}
        />
      )}
      {finalAssistant && (
        <MessageBubble
          key="final"
          item={finalAssistant}
          toolInputMap={toolInputMap}
          lang={lang}
          hideReasoning
          onRegenerate={isLastTurn ? onRegenerate : undefined}
          onFork={onForkTurn ? handleFork : undefined}
          actionsDisabled={busy}
          footer={turnFilesFooter}
        />
      )}
      {!finalAssistant && turnFilesFooter}
    </div>
  );
});

/**
 * ChatArea 组件属性接口
 */
interface ChatAreaProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 静态转录项列表 */
  staticItems: TranscriptItem[];
  /** 当前输入行的转录起点；从该位置起的内容均属于尚未结束的过程。 */
  liveTurnStartIndex: number | null;
  /** 助手回复缓冲区 */
  assistantBuffer: string;
  /** 流式推理文本 */
  streamingReasoning: string;
  /** 待处理的工具调用列表 */
  pendingToolCalls: PendingToolCall[];
  /** reasoning 是否正在流式（大脑脉冲动画跟随） */
  reasoningStreaming: boolean;
  /** 是否忙碌 */
  busy: boolean;
  /** Goal 完成验证中 */
  goalVerifying?: boolean;
  /** Goal 首轮工作开始中 */
  goalStarting?: boolean;
  /** 模型请求重试进度（非空时思考指示器显示"重连中...N/M"） */
  retryStatus?: { attempt: number; max: number } | null;
  /** 上下文压缩进行中文案（非空时思考指示器显示该文案） */
  compactionMessage?: string | null;
  /** 后台代理状态文案（非空时思考指示器显示该文案） */
  bgAgentLabel?: string | null;
  /** 非正常完成的轮次（绝对轮号）：思考块与工具流保持展开不自动折叠 */
  terminatedTurns?: number[];
  /** 是否已连接 */
  connected: boolean;
  /** 模态对话框配置 */
  modal: Record<string, unknown> | null;
  /** 权限响应回调 */
  onPermissionResponse: (
    requestId: string,
    allowed: boolean,
    sessionAllow: boolean,
    toolName: string,
  ) => void;
  /** 问答响应回调 */
  onQuestionResponse: (requestId: string, answer: string) => void;
  /** 在右栏文件预览打开计划文件（plan 文本兜底 planPath 缺失场景） */
  onOpenPlanPreview?: (plan: string, planPath?: string) => void;
  /** 底部悬浮输入区高度（px）：滚动内容底部留出同等空间，滚动条区域覆盖输入区 */
  bottomInset?: number;
  /** 正在恢复的会话 ID（可选，非空时显示居中加载卡片覆盖转录区） */
  restoringSessionId?: string | null;
  /** 撤销到指定轮次回调（参数为待回退轮次数） */
  onRewindToTurn?: (turnsToRewind: number) => void;
  /** 重新生成回调（回退最后一轮并重发 user 消息） */
  onRegenerate?: () => void;
  /** 分叉会话回调（参数为保留的前 N 轮；点击气泡底部 fork 按钮触发） */
  onForkTurn?: (turnsToKeep: number) => void;
  /** 全量轮次大纲（null = 无后端大纲，导航退化为本地已载入轮次） */
  turnOutline: TurnOutlineEntry[] | null;
  /** 已载入最小轮号（1-based；分页恢复的头部边界） */
  firstLoadedTurn: number;
  /** 历史轮次分页加载中 */
  loadingHistory: boolean;
  /** 加载更早的轮次分页（导航跳转未载入轮 / 加载更多按钮共用） */
  onRequestHistory: () => void;
  /** 转录整体替换信号（rewind/compact 时 bump）：收到后强制回到底部 */
  transcriptReplaceTick: number;
  /** 点击变更文件打开预览：added/modified 传 'diff'，否则 + 'content'（引用稳定） */
  onOpenSessionFile: (path: string, kind: "content" | "diff") => void;
  /** 打开右栏执行详情（仅子智能体与命令） */
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
  /** 欢迎态注入到标题下方的内容（输入框 + 工具栏卡片；非欢迎态不渲染） */
  children?: ReactNode;
}

/**
 * 聊天区域组件
 *
 * Web 前端的主要对话显示区域。
 *
 * @param props - 组件属性
 * @returns 返回聊天区域的 JSX 元素
 */
export default function ChatArea({
  lang,
  staticItems,
  liveTurnStartIndex,
  assistantBuffer,
  streamingReasoning,
  pendingToolCalls,
  reasoningStreaming,
  busy,
  goalVerifying,
  goalStarting,
  retryStatus,
  compactionMessage,
  bgAgentLabel,
  terminatedTurns,
  connected,
  modal,
  onPermissionResponse,
  onQuestionResponse,
  onOpenPlanPreview,
  bottomInset = 0,
  restoringSessionId,
  onRewindToTurn,
  onRegenerate,
  onForkTurn,
  turnOutline,
  firstLoadedTurn,
  loadingHistory,
  onRequestHistory,
  transcriptReplaceTick,
  onOpenSessionFile,
  onOpenExecution,
  children,
}: ChatAreaProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const [showScrollDown, setShowScrollDown] = useState(false);
  // 本地折叠：除最新 COLLAPSE_TURN_THRESHOLD 轮外，点"加载更多"每次多显示
  // LOCAL_REVEAL_TURNS 轮；与服务端分页（加载更多）共用同一个按钮
  const [expandedCount, setExpandedCount] = useState(0);
  // 是否跟随底部：用户向上滚动即停止跟随，恢复仅通过回到底部附近或按钮
  const followingRef = useRef(true);
  const lastScrollTopRef = useRef(0);
  // 平滑滚动保护：平滑滚动期间跳过 instant 跟随与滚动事件判定
  const lastSmoothScrollAtRef = useRef(0);
  const smoothScrollGuardUntilRef = useRef(0);
  // 程序滚动标记：auto-scroll 赋值 scrollTop 后派生的 scroll 事件用此忽略
  const programmaticScrollRef = useRef(false);

  // 流式内容长出新行时贴底跟随，与普通增量更新遵守同一滚动保护。
  const followBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el || !followingRef.current) return;
    if (performance.now() < smoothScrollGuardUntilRef.current) return;
    const prevTop = el.scrollTop;
    el.scrollTop = el.scrollHeight;
    if (el.scrollTop !== prevTop) programmaticScrollRef.current = true;
  }, []);

  // 实时内容容器随当前轮的工具或思考出现，只在节点实际挂载时建立观察。
  const liveContentObserverRef = useRef<ResizeObserver | null>(null);
  const observeLiveContent = useCallback(
    (node: HTMLDivElement | null) => {
      liveContentObserverRef.current?.disconnect();
      liveContentObserverRef.current = null;
      if (!node) return;
      const observer = new ResizeObserver(followBottom);
      observer.observe(node);
      liveContentObserverRef.current = observer;
    },
    [followBottom],
  );

  // 后台续轮没有新的用户消息：活动项仍归入当前用户轮，避免同一轮被切成
  // 两个过程块（文件变更条会被夹在中间）。liveTurnStartIndex 只表达"仍在活动"。
  const turns = useStableTurns(staticItems);
  const hasStreamingTurn = liveTurnStartIndex !== null;

  // 本地折叠裁剪：始终显示最新 (阈值 + expandedCount) 轮；本地全部显示后
  // 由服务端分页（加载更多）继续向前取数
  const visibleTurns = useMemo(() => {
    const visibleCount = COLLAPSE_TURN_THRESHOLD + expandedCount;
    return turns.length <= visibleCount
      ? turns
      : turns.slice(turns.length - visibleCount);
  }, [turns, expandedCount]);
  const localHidden = Math.max(
    0,
    turns.length - (COLLAPSE_TURN_THRESHOLD + expandedCount),
  );

  // 计算可见轮次在原 turns 中的起始偏移
  const turnOffset = turns.length - visibleTurns.length;

  // rewind 步数按"产生 checkpoint 的轮"加权：命令开头的轮（斜杠指令，
  // 后端不产生 checkpoint）不计入回退步数。当前所有摄入点都会过滤
  // is_command 消息（useWebSocketSession 三处 pushStatic 前置过滤），
  // 本计算实际恒等于 turns.length - turnIdx——作为纵深防御保留：
  // 若未来命令消息开始进入转录，此处自动保证与后端 checkpoint 对齐。
  // 「回退第一条消息需两次」的活跃修复在后端（query_engine 移除 goal
  // 快照的额外 checkpoint + checkpoint_store.align_checkpoint_id 对齐
  // runtime 重建场景的重复 id 行）。
  const turnRewindCounts = useMemo(() => {
    const weights = turns.map((turn) => (turn[0]?.is_command ? 0 : 1));
    const prefixSums: number[] = [];
    let acc = 0;
    for (const w of weights) {
      acc += w;
      prefixSums.push(acc);
    }
    const total = acc;
    return turns.map((_, i) => total - (i > 0 ? prefixSums[i - 1]! : 0));
  }, [turns]);
  const turnIsCommand = useMemo(
    () => turns.map((turn) => !!turn[0]?.is_command),
    [turns],
  );

  // tool_use_id → tool_input 映射（增量缓存：追加期间 Map 引用稳定）
  const toolInputMap = useStableToolInputMap(staticItems);

  // 此判断只用于等待指示器；模型的一次 assistant_complete 可以接着调用工具或继续输出。
  // 上一行结尾的 assistant 不属于当前行（后端发起的自动续行由 line_started
  // 把 liveTurnStartIndex 置为历史末尾），不得抑制本行的等待指示器。
  const lastIndex = staticItems.length - 1;
  const lastReplyDone = lastIndex >= 0
    && staticItems[lastIndex]?.role === "assistant"
    && (liveTurnStartIndex === null || lastIndex >= liveTurnStartIndex);
  const waitingForModel = busy && !assistantBuffer && !streamingReasoning
    && pendingToolCalls.length === 0 && !lastReplyDone;
  // 模型请求重连中：指示器在等待与流式两种状态下都显示重连进度
  const retryActive = busy && !!retryStatus;
  // 上下文压缩进行中：优先于 Goal/重试文案，结束事件会清空该状态
  const compacting = busy && !!compactionMessage;
  // 唯一的思考指示器判定：压缩优先，其次 Goal 启动/验证、普通等待模型/重连
  const showThinkingIndicator =
    compacting
    || goalStarting
    || goalVerifying
    || waitingForModel
    || retryActive;
  // 非正常完成的轮次集合：过程块保持展开不自动折叠
  const terminatedTurnSet = useMemo(
    () => new Set(terminatedTurns ?? []),
    [terminatedTurns],
  );

  // onRegenerate / onRewindToTurn 经 ref 稳定包装：App 传入的 onRegenerate
  // 依赖 session 对象（每次 patchView 重建），直接透传会导致所有 TurnView
  // 的 memo 失效；经 ref 转发后回调引用恒定，始终调用最新实现。
  const onRegenerateRef = useRef(onRegenerate);
  onRegenerateRef.current = onRegenerate;
  const stableOnRegenerate = useCallback(() => {
    onRegenerateRef.current?.();
  }, []);
  const onRewindToTurnRef = useRef(onRewindToTurn);
  onRewindToTurnRef.current = onRewindToTurn;
  const stableOnRewindToTurn = useCallback((turnsToRewind: number) => {
    onRewindToTurnRef.current?.(turnsToRewind);
  }, []);
  const onForkTurnRef = useRef(onForkTurn);
  onForkTurnRef.current = onForkTurn;
  const stableOnForkTurn = useCallback((turnsToKeep: number) => {
    onForkTurnRef.current?.(turnsToKeep);
  }, []);
  const onRequestHistoryRef = useRef(onRequestHistory);
  onRequestHistoryRef.current = onRequestHistory;

  // === 左侧轮次导航（预览 + 跳转未载入轮次）===

  // 导航条目 = 后端全量大纲的未载入前缀 + 本地已载入轮次（按轮号对齐：
  // 本地 turns[i] 的绝对轮号 = firstLoadedTurn + i）。流式新增的轮次天然
  // 进入 loaded 侧（prompt/response 实时派生），无需回写大纲。
  const navItems = useMemo<TurnNavItem[]>(() => {
    const outline = turnOutline ?? [];
    const unloaded: TurnNavItem[] = outline
      .slice(0, Math.max(0, firstLoadedTurn - 1))
      .map((o) => ({
        turn: o.turn,
        prompt: o.prompt,
        response: o.response,
        loaded: false,
      }));
    const loaded: TurnNavItem[] = turns.map((turn, i) => {
      const prompt = turn.find(item => item.role === "user")?.text.slice(0, 80) ?? "";
      const reply = hasStreamingTurn && i === turns.length - 1 ? -1 : finalReplyIndex(turn);
      const response = turn[reply]?.text.trim().slice(0, 120) ?? "";
      return { turn: firstLoadedTurn + i, prompt, response, loaded: true };
    });
    return [...unloaded, ...loaded];
  }, [turnOutline, firstLoadedTurn, turns, hasStreamingTurn]);

  // 当前阅读位置所在轮（视口顶部阅读线命中的 data-turn 行）
  const [activeTurn, setActiveTurn] = useState<number | null>(null);
  const syncActiveTurn = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const rows = el.querySelectorAll<HTMLElement>("[data-turn]");
    if (rows.length === 0) {
      setActiveTurn(null);
      return;
    }
    // 已滚动到（接近）底部：最后两轮常同屏，顶部阅读线会命中倒数第二
    // 轮——底部即视为阅读最后一轮（回到底部按钮/自动跟随都走此分支）
    if (
      el.scrollHeight - el.scrollTop - el.clientHeight <=
      BOTTOM_THRESHOLD_PX
    ) {
      setActiveTurn(firstLoadedTurn + turns.length - 1);
      return;
    }
    const readingLine =
      el.getBoundingClientRect().top + Math.min(96, el.clientHeight * 0.2);
    let current = Number(rows[0]!.dataset.turn);
    for (const row of rows) {
      if (row.getBoundingClientRect().top <= readingLine) {
        current = Number(row.dataset.turn);
      } else {
        break;
      }
    }
    setActiveTurn(current);
  }, [firstLoadedTurn, turns.length]);

  // === 宽度重排时的视口再适应（手动滚动锚点）===
  // 右栏展开/收起、拖拽改宽、预览列最大化、侧栏折叠等都会瞬时改写聊天列
  // 宽度：全部文本按新宽度重新换行、scrollHeight 随之增减，而 scrollTop 是
  // 像素值不会随重排自动校正——视口内容整体漂移（底部跟随脱底、阅读位置
  // 窜上窜下）。容器上的原生 overflow-anchor 已显式关闭（会与底部跟随、
  // 历史前插的补偿逻辑互相打架），这里手动实现：
  // - 持续记录「视口顶缘锚点」（顶缘命中的屏幕尺度最深块级内容 + 距顶缘
  //   的偏移 + 捕获时的容器宽度）；
  // - 容器尺寸变化后（RO 回调运行于重排后、绘制前，无闪烁）：底部跟随态
  //   直接重新贴底；阅读态把锚点块拉回原视口偏移处。仅高度变化（输入框
  //   增高等，不引起换行）不干预，交由浏览器 scrollTop 钳制兜底。
  // 关键不变量：锚点必须反映「重排前」的视口几何。宽度变化常随 React 提交
  // 而来（面板挂载/卸载、拖拽 setState），提交内的无依赖捕获 effect 会在
  // 重排之后量取几何——若照常覆盖锚点，RO 恢复会空转（目标==当前位置）。
  // 因此锚点带宽度戳：捕获发现宽度不一致即跳过，旧锚点留给 RO 消费。
  const viewportAnchorRef = useRef<{
    el: Element;
    offset: number;
    width: number;
  } | null>(null);

  /** 记录当前视口顶缘锚点：自内容包裹层向下，取首个底缘越过容器顶缘的
   *  子级；若其横跨顶缘（阅读线穿块而过）且比视口还高、仍有非 inline 子级
   *  则继续下沉——长轮次内阅读时锚点落在消息级而非整轮级，重排后视口漂移
   *  最小（选点规则近似浏览器原生滚动锚定；inline 元素跨行时是联合矩形，
   *  不作锚点）。
   *  默认带宽度戳守卫：锚点宽度与当前容器宽度不一致（宽度变化的重排在即）
   *  时跳过，保留重排前的真锚点给 RO 消费；RO 消费完毕经 force 重建。 */
  const captureScrollAnchor = useCallback((force = false) => {
    const el = scrollRef.current;
    const wrapper = el?.firstElementChild ?? null;
    if (!el || !wrapper) {
      viewportAnchorRef.current = null;
      return;
    }
    if (
      !force &&
      viewportAnchorRef.current &&
      viewportAnchorRef.current.width !== el.clientWidth
    ) {
      return;
    }
    const contTop = el.getBoundingClientRect().top;
    let node: Element | null = null;
    let current: Element = wrapper;
    for (;;) {
      let next: Element | null = null;
      const children = current.children;
      for (let i = 0; i < children.length; i++) {
        const child = children[i]!;
        if (child.getBoundingClientRect().bottom > contTop) {
          next = child;
          break;
        }
      }
      if (!next) {
        // 全部子级都在顶缘之上（内容矮于视口等）：以包裹层自身为锚
        node = current === wrapper ? wrapper : current;
        break;
      }
      if (
        next.getBoundingClientRect().top > contTop ||
        next.children.length === 0 ||
        getComputedStyle(next).display === "inline" ||
        next.getBoundingClientRect().height <= el.clientHeight
      ) {
        // 完全位于顶缘之下（顶缘即阅读线）、叶子块、inline 元素，或高度
        // 不超过视口的块：定锚。只对"比视口还高的块"继续下沉——锚点停在
        // 屏幕尺度的块上，选点跨重排稳定（深入段内会抓到随换行漂移的
        // inline 碎片，恢复后同一位置的重新选点会换成别的节点）。
        node = next;
        break;
      }
      current = next; // 横跨顶缘且比视口还高：继续下沉
    }
    viewportAnchorRef.current = {
      el: node,
      offset: node.getBoundingClientRect().top - contTop,
      width: el.clientWidth,
    };
  }, []);

  // 未载入轮跳转的挂起目标：分页加载循环逐页向前，目标载入后滚动落地
  const pendingJumpRef = useRef<number | null>(null);
  const [busyJumpTurn, setBusyJumpTurn] = useState<number | null>(null);

  /** 滚动到指定轮（data-turn 锚点）；轮不存在（未载入/被折叠）返回 false */
  const scrollToTurn = useCallback((turn: number): boolean => {
    const el = scrollRef.current;
    if (!el) return false;
    const row = el.querySelector<HTMLElement>(`[data-turn="${turn}"]`);
    if (!row) return false;
    // 离开 live tail：跳转后不恢复底部跟随（用户向上浏览历史）
    followingRef.current = false;
    setShowScrollDown(true);
    const top =
      row.getBoundingClientRect().top -
      el.getBoundingClientRect().top +
      el.scrollTop -
      8;
    el.scrollTo({ top: Math.max(0, top) });
    setActiveTurn(turn);
    return true;
  }, []);

  const handleNavigate = useCallback(
    (item: TurnNavItem) => {
      if (item.loaded) {
        // 已载入：直接滚动（可能在折叠区，先全部展开保证行存在）
        setExpandedCount(9999);
        requestAnimationFrame(() => scrollToTurn(item.turn));
        return;
      }
      // 未载入：挂起目标并逐页向前加载，落地由下方 effect 编排
      pendingJumpRef.current = item.turn;
      setBusyJumpTurn(item.turn);
      setExpandedCount(9999);
      onRequestHistoryRef.current?.();
    },
    [scrollToTurn],
  );

  // 挂起跳转的落地循环：目标已载入 → 滚动并清除；仍未载入 → 继续翻页
  useEffect(() => {
    const target = pendingJumpRef.current;
    if (target == null) return;
    if (target >= firstLoadedTurn) {
      if (scrollToTurn(target)) {
        pendingJumpRef.current = null;
        setBusyJumpTurn(null);
      }
    } else if (!loadingHistory) {
      // 还有更早页未到：继续请求（loadingHistory 防重，每页到达后重跑本 effect）
      onRequestHistoryRef.current?.();
    }
  }, [firstLoadedTurn, loadingHistory, staticItems, scrollToTurn]);

  /** 未载入的更早轮次数（导航刻度 + 加载更多按钮的依据） */
  const unloadedTurns = Math.max(0, firstLoadedTurn - 1);

  // === "加载更多"统一入口：服务端分页（每次 5 轮）优先，本地折叠其次 ===

  /** 每次点击多显示的本地轮数 */
  const LOCAL_REVEAL_TURNS = 5;
  /** 视口稳定锚点：点击时记录滚动高度，内容增长（前插/展开）后补偿 scrollTop */
  const scrollAnchorRef = useRef<number | null>(null);

  /** 统一"加载更多"：不指定目标，向前加载一页（服务端或本地展开） */
  const handleLoadMore = useCallback(() => {
    const el = scrollRef.current;
    if (el) {
      // 记录锚点：新内容渲染后按高度差补偿 scrollTop，保持视口不跳动
      scrollAnchorRef.current = el.scrollHeight;
      scrollAnchorAtRef.current = Date.now();
    }
    // 按钮在顶部可见即说明用户已向上浏览，停止底部跟随
    followingRef.current = false;
    if (unloadedTurns > 0) {
      onRequestHistoryRef.current?.();
    } else if (localHidden > 0) {
      setExpandedCount((c) => c + LOCAL_REVEAL_TURNS);
    } else {
      scrollAnchorRef.current = null;
    }
  }, [unloadedTurns, localHidden]);

  // 转录变更的统一布局编排（单 effect 内区分两类变更，避免相互打架）：
  // - 整体替换（rewind/compact，transcriptReplaceTick 变化）：重置本地
  //   可见窗口到默认折叠态，并无视跟随状态强制回到底部——用户往往停在
  //   被回退消息处且已停止跟随，不强制会留在错误的相对位置。
  // - 历史前插（加载更多，firstLoadedTurn 前移）：同帧扩大本地可见窗口
  //   （新载入轮次立即可见），并按高度锚点补偿 scrollTop——用户当前阅读
  //   的内容保持在原视口位置（不跳动）；锚点 5s 未消费自动作废。
  // expandedCount 的重置/扩大在本 effect 内同步触发，随下一次布局提交
  // 一起完成高度变化，浏览器对收缩的 scrollTop 钳制天然落在新列表底部。
  const prevFirstLoadedRef = useRef(firstLoadedTurn);
  const scrollAnchorAtRef = useRef(0);
  const prevReplaceTickRef = useRef(transcriptReplaceTick);
  useLayoutEffect(() => {
    const el = scrollRef.current;
    const isReplace = transcriptReplaceTick !== prevReplaceTickRef.current;
    prevReplaceTickRef.current = transcriptReplaceTick;
    if (isReplace) {
      prevFirstLoadedRef.current = firstLoadedTurn;
      scrollAnchorRef.current = null;
      // 挂起的未载入轮跳转一并取消：目标轮已随回退消失或处于折叠区，
      // 不清除会让该刻度脉冲永久滞留、行出现时中途拽走视口
      pendingJumpRef.current = null;
      setBusyJumpTurn(null);
      setExpandedCount(0);
      followingRef.current = true;
      setShowScrollDown(false);
      setActiveTurn(firstLoadedTurn + turns.length - 1);
      if (el) {
        programmaticScrollRef.current = true;
        el.scrollTop = el.scrollHeight;
        lastScrollTopRef.current = el.scrollHeight;
      }
      return;
    }
    const deltaTurns = prevFirstLoadedRef.current - firstLoadedTurn;
    prevFirstLoadedRef.current = firstLoadedTurn;
    if (deltaTurns > 0) {
      setExpandedCount((c) => c + deltaTurns);
    }
    const anchor = scrollAnchorRef.current;
    if (el == null || anchor == null) return;
    if (Date.now() - scrollAnchorAtRef.current > 5000) {
      scrollAnchorRef.current = null;
      return;
    }
    const grew = el.scrollHeight - anchor;
    if (grew > 0) {
      // 标记程序滚动：补偿引发的 scroll 事件不走跟随判定（否则内容
      // 刚好接近底部时会被误判为"用户滚回底部"而重新开启跟随）
      programmaticScrollRef.current = true;
      el.scrollTop += grew;
      scrollAnchorRef.current = null;
    }
  }, [
    staticItems,
    firstLoadedTurn,
    expandedCount,
    transcriptReplaceTick,
    turns.length,
  ]);

  // 转录变化（恢复/历史前插/新轮）后同步一次阅读线轮次
  // （无滚动事件时导航高亮也要对齐）
  useEffect(() => {
    syncActiveTurn();
  }, [staticItems, syncActiveTurn]);

  /** 滚动事件处理：
   *  向上滚动 → 停止跟随并立即显示"回到底部"按钮（跟随消失即显现）；
   *  向下滚动到接近底部（≤ BOTTOM_THRESHOLD_PX）→ 恢复跟随并隐藏按钮。
   *  程序滚动（auto-scroll 赋值）与平滑滚动（按钮触发）派生的事件不参与
   *  跟随状态判定，但轮次导航高亮在所有路径下都同步刷新——否则点
   *  "回到底部"后导航高亮停留在旧轮次。 */
  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    // 刷新视口顶缘锚点：无论何种滚动路径（用户/程序/平滑动画中段），
    // 锚点必须始终对应最新视口状态，供宽度重排后的再适应消费
    captureScrollAnchor();
    if (
      performance.now() - lastSmoothScrollAtRef.current <
      SMOOTH_EVENT_IGNORE_MS
    ) {
      // 平滑滚动动画早期事件：只刷新导航高亮
      lastScrollTopRef.current = el.scrollTop;
      syncActiveTurn();
      return;
    }
    if (programmaticScrollRef.current) {
      programmaticScrollRef.current = false;
      lastScrollTopRef.current = el.scrollTop;
      syncActiveTurn();
      return;
    }
    // 用户滚动：跟随状态判定 + 导航高亮刷新
    const top = el.scrollTop;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (top < lastScrollTopRef.current - 1 && dist > 1) {
      // 用户向上滚动：停止跟随，显示回到底部按钮
      followingRef.current = false;
      setShowScrollDown(true);
    } else if (dist <= BOTTOM_THRESHOLD_PX) {
      // 回到触底附近（向下滚动，或内容收起/容器变矮导致 scrollTop 钳制回落）：
      // 恢复跟随。不能要求 top 增大——内容折叠时 scrollTop 变小，方向条件
      // 会让按钮在已经触底后残留
      followingRef.current = true;
      setShowScrollDown(false);
    }
    lastScrollTopRef.current = top;
    syncActiveTurn();
  }, [syncActiveTurn, captureScrollAnchor]);

  /** 一键回到底部：恢复自动跟随 + 平滑滚动（同时收起"显示更多"展开的历史轮次）。
   *  导航高亮立即指到最后一轮（平滑滚动动画中的 scroll 事件只覆盖中段，
   *  结束事件可能被忽略窗吞掉——不直接设置会停留在中间轮次）。 */
  const scrollToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    setExpandedCount(0);
    followingRef.current = true;
    setShowScrollDown(false);
    setActiveTurn(firstLoadedTurn + turns.length - 1);
    lastSmoothScrollAtRef.current = performance.now();
    smoothScrollGuardUntilRef.current =
      performance.now() + SMOOTH_SCROLL_GUARD_MS;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    lastScrollTopRef.current = el.scrollHeight;
  }, [firstLoadedTurn, turns.length]);

  // 内容区域或底部输入覆盖层高度变化时自动滚动到底部：
  // 仅当 following 时才跟随（用户向上滚过即不打扰，不会因内容更新被拉回）；
  // 恢复跟随只能通过用户向下滚回底部附近或点击"回到底部"按钮。
  // bottomInset 变化（输入框增行、待发送队列出现/收起）会改变内容区底部留白，
  // 必须一并重新贴底，否则最后一条流式输出会被抬高的输入覆盖层遮住。
  // 卡片弹出时强制回到底部：模态卡片是交互元素，必须保证卡片可见。
  const prevModalRef = useRef<boolean | null>(null);
  useLayoutEffect(() => {
    // 先更新状态机再取容器：restore 分支（无滚动容器）下 ref 保持最新，
    // 避免恢复会话后首个 modal 的"出现"检测被陈旧值干扰
    const modalAppeared = prevModalRef.current === false && !!modal;
    prevModalRef.current = !!modal;
    const el = scrollRef.current;
    if (!el) return;
    if (modalAppeared) {
      followingRef.current = true;
      const prevTop = el.scrollTop;
      el.scrollTop = el.scrollHeight;
      if (el.scrollTop !== prevTop) programmaticScrollRef.current = true;
      setShowScrollDown(false);
      return;
    }
    if (!followingRef.current) return; // 用户已停止跟随：不打扰
    // 平滑滚动动画中（刚点击回到底部按钮）跳过 instant 跟随，避免打断动画
    if (performance.now() < smoothScrollGuardUntilRef.current) return;
    const prevTop = el.scrollTop;
    // useLayoutEffect + 直接贴底：在 paint 前完成跟随，流式揭示增长时不会闪一帧旧位置
    el.scrollTop = el.scrollHeight;
    if (el.scrollTop !== prevTop) programmaticScrollRef.current = true;
    setShowScrollDown(false); // 跟随到底后隐藏"回到底部"按钮
  }, [
    staticItems,
    liveTurnStartIndex,
    assistantBuffer,
    streamingReasoning,
    pendingToolCalls,
    modal,
    bottomInset,
  ]);

  // 每次提交后刷新视口锚点（声明在两个滚动编排 effect 之后，量取的是编排
  // 后的最终视口状态）：内容增删（工具行出现、折叠区收起、流式追加）会
  // 移动锚点块而不触发 scroll 事件（scrollTop 未变），仅靠 scroll 事件记录
  // 会留下陈旧锚点；布局效应在绘制前同步量取，随下次宽度变化一起消费。
  // 宽度戳守卫（见 captureScrollAnchor）：宽度变化的重排发生在本提交内时
  // 跳过，保留重排前的真锚点给 RO 消费。
  useLayoutEffect(() => {
    captureScrollAnchor();
  });

  // 容器尺寸变化 → 视口再适应（顶部注释见锚点一节）。restoringSessionId
  // 期间滚动容器整体卸载（恢复加载卡分支），依赖该 prop 重挂观察器。
  const lastContainerSizeRef = useRef({ w: 0, h: 0 });
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    lastContainerSizeRef.current = { w: 0, h: 0 };
    const ro = new ResizeObserver(() => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      const prev = lastContainerSizeRef.current;
      lastContainerSizeRef.current = { w, h };
      // 初次回调仅建立基线；尺寸未变（RO 也可因其他源触发）不干预
      if (prev.w === 0 && prev.h === 0) return;
      if (prev.w === w && prev.h === h) return;
      // 平滑滚动动画中无法恢复（会拽断动画）：把锚点刷新到当前几何，
      // 保证动画结束后的下一次宽度变化仍有可用锚点
      if (performance.now() < smoothScrollGuardUntilRef.current) {
        captureScrollAnchor(true);
        return;
      }
      if (followingRef.current) {
        // 底部跟随态：重排后重新贴底——右栏展开后“原本位于底部的视口
        // 上移、换行新增内容落在视口下方”的主场景
        const prevTop = el.scrollTop;
        el.scrollTop = el.scrollHeight;
        if (el.scrollTop !== prevTop) programmaticScrollRef.current = true;
        captureScrollAnchor(true);
        return;
      }
      // 仅高度变化（不引起换行重排）不干预：阅读线本就稳定
      if (prev.w === w) return;
      // 阅读态：把锚点块拉回原视口偏移（RO 回调在重排后、绘制前执行，
      // 无闪烁）；目标越界由浏览器 scrollTop 钳制兜底
      const anchor = viewportAnchorRef.current;
      if (!anchor || !anchor.el.isConnected) {
        // 锚点失效（块被卸载等）：以当前几何重建，保证后续宽度变化可用
        captureScrollAnchor(true);
        return;
      }
      const anchorTop =
        anchor.el.getBoundingClientRect().top -
        el.getBoundingClientRect().top +
        el.scrollTop;
      const target = Math.max(0, anchorTop - anchor.offset);
      if (Math.abs(target - el.scrollTop) >= 0.5) {
        programmaticScrollRef.current = true;
        el.scrollTop = target;
      }
      // 恢复完成（或本就到位）：以新宽度重建锚点，供下一次宽度变化消费
      captureScrollAnchor(true);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [restoringSessionId]);

  // 用户发送新消息时强制回到底部（忽略用户是否已停止跟随）。
  // 判据必须是"新 user 消息追加在末尾"而非数量增加：加载更早轮次会把
  // 历史 user 消息前插进转录，数量同样增长——若只看数量，每次加载更多
  // 都会把视口强行拽回底部（与视口稳定锚点相互打架）
  const userMsgCount = useMemo(
    () => staticItems.filter((i) => i.role === "user").length,
    [staticItems],
  );
  const lastItemIsUser =
    staticItems.length > 0 &&
    staticItems[staticItems.length - 1]!.role === "user";
  const prevUserMsgCountRef = useRef(0);
  useEffect(() => {
    if (userMsgCount > prevUserMsgCountRef.current && lastItemIsUser) {
      followingRef.current = true;
      const el = scrollRef.current;
      if (el) {
        el.scrollTop = el.scrollHeight;
        lastScrollTopRef.current = el.scrollHeight;
      }
      setShowScrollDown(false);
    }
    prevUserMsgCountRef.current = userMsgCount;
  }, [userMsgCount, lastItemIsUser]);

  // 新会话或恢复后重置展开状态与跟随
  useEffect(() => {
    setExpandedCount(0);
    scrollAnchorRef.current = null;
    followingRef.current = true;
    // 回到空会话（欢迎界面）时无可滚动内容，收起"回到底部"按钮
    setShowScrollDown(false);
  }, [staticItems.length === 0]);

  const hasContent =
    staticItems.length > 0 ||
    assistantBuffer ||
    streamingReasoning ||
    pendingToolCalls.length > 0 ||
    !!modal;

  // 内容尺寸变化（工具块/思考块展开折叠、历史前插等）不一定派生 scroll 事件：
  // 按与底部的距离同步按钮与跟随状态——内容收起回到触底时隐藏按钮并恢复
  // 跟随；跟随态内容增高时继续贴底（沿用 followBottom 的平滑滚动保护）；非
  // 跟随态远离底部时显示按钮
  useEffect(() => {
    const el = scrollRef.current;
    const content = contentRef.current;
    if (!el || !content) return;
    let prevScrollHeight = el.scrollHeight;
    let prevClientWidth = el.clientWidth;
    const ro = new ResizeObserver(() => {
      const scrollHeight = el.scrollHeight;
      const clientWidth = el.clientWidth;
      // 内容收起（折叠工具块/思考块）会减少 scrollHeight 并可能把视口
      // 钳制回触底；内容增高则不改变用户当前阅读位置
      const shrank = scrollHeight < prevScrollHeight;
      const widthChanged = clientWidth !== prevClientWidth;
      prevScrollHeight = scrollHeight;
      prevClientWidth = clientWidth;
      // 宽度变化引起的重排由容器尺寸观察器负责（底部跟随重贴底 /
      // 阅读态锚点恢复），这里不重复干预
      if (widthChanged) return;
      const dist = scrollHeight - el.scrollTop - el.clientHeight;
      if (dist <= BOTTOM_THRESHOLD_PX) {
        // 已触底，或内容收起后回到触底：隐藏按钮并恢复跟随。
        // 未跟随时只在内容收起路径恢复，避免把"仅上滑一小段（小于阈值）"
        // 的阅读态在内容增高时误拉回跟随
        if (followingRef.current || shrank) {
          followingRef.current = true;
          setShowScrollDown(false);
          // 运行中内容小幅增高（如队列面板出现）：阈值内也要补一次贴底
          if (!shrank && busy && dist > 1) followBottom();
        }
        return;
      }
      if (!followingRef.current) {
        setShowScrollDown(true);
        return;
      }
      if (busy) {
        // 运行中内容增高（流式揭示）：继续贴底（沿用平滑滚动保护）
        followBottom();
      } else {
        // 空闲态内容增高来自用户展开过程块（任务完成 / 工具行）：不强行
        // 贴底，停止跟随并显示按钮，避免把正在阅读的展开内容顶出视口
        followingRef.current = false;
        setShowScrollDown(true);
      }
    });
    ro.observe(content);
    return () => ro.disconnect();
  }, [hasContent, busy, restoringSessionId, followBottom]);

  // 会话恢复中 / 新建会话等待中：显示居中加载卡片，覆盖正常转录区
  // （'__pending_new__' 为新建会话等待态的哨兵值，文案区分创建/恢复）
  // 此条件返回在所有 hooks 之后，不违反 React Rules of Hooks
  if (restoringSessionId) {
    return (
      <div className="flex-1 flex items-center justify-center">
        <div className="flex flex-col items-center gap-3">
          <svg
            className="animate-spin w-8 h-8 text-primary"
            viewBox="0 0 24 24"
            fill="none"
          >
            <circle
              className="opacity-25"
              cx="12"
              cy="12"
              r="10"
              stroke="currentColor"
              strokeWidth="4"
            />
            <path
              className="opacity-75"
              fill="currentColor"
              d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"
            />
          </svg>
          <span className="text-sm text-content-secondary">
            {t(
              lang,
              restoringSessionId === "__pending_new__"
                ? "creating_session"
                : "restoring_session",
            )}
          </span>
        </div>
      </div>
    );
  }

  return (
    <div className="flex-1 min-h-0 relative flex">
      {/* 左侧轮次导航：全量轮次刻度（未载入轮次可预览 + 点击加载跳转） */}
      <TurnNavigator
        lang={lang}
        items={navItems}
        activeTurn={activeTurn}
        busyTurn={busyJumpTurn}
        loading={loadingHistory}
        onNavigate={handleNavigate}
        bottomInset={bottomInset}
      />
      <div className="flex-1 min-w-0 min-h-0 relative flex flex-col">
        {/* 右侧预留与左侧轮次导航等宽的位置（sm+ 下导航条恒占 40px）：内容列
            与输入框卡片必须共享同一中轴——输入框容器比内容列每边宽 17px（两个
            圆角宽度，--composer-card-max-width = 内容宽 + 34px）的错位设计依赖
            两列同轴居中；此前右侧仅留 ~14px，导航条插入后内容轴右偏 ~13px 无法
            与输入框对齐。40px 预留拆为 4px 外边距（滚动条贴列缘、留一点空隙）
            + 10px 滚动条槽 + 26px 右内边距，内容盒与 32px 外边距方案完全一致。
            px 任意值取整（rem 受 15px 根字号影响产生小数像素），sm 断点与导航条
            显隐保持一致 */}
        <div
          className="flex-1 min-w-0 min-h-0 overflow-y-auto mr-1.5 sm:mr-[4px] sm:pr-[26px] scrollbar-chat"
          ref={scrollRef}
          onScroll={handleScroll}
          style={{ scrollbarGutter: "stable" }}
        >
          {!connected && !hasContent && (
            <div className="flex items-center justify-center h-full text-content-disabled text-sm font-medium">
              {t(lang, "connecting")}
            </div>
          )}
          {connected && !hasContent && !busy && (
            <WelcomeScreen>{children}</WelcomeScreen>
          )}

          {(hasContent || busy) && (
            <div
              ref={contentRef}
              className="mx-auto max-w-[var(--chat-content-width)] px-6 md:px-10 lg:px-16 pt-6"
              style={{ paddingBottom: 32 + bottomInset }}
            >
              {/* "加载更多"统一入口：服务端未载入轮次优先（每次 5 轮），
            本地折叠轮次其次（每次 5 轮）；点击后按高度锚点补偿滚动，
            新内容在上方展开而用户当前视口不跳动 */}
              {(unloadedTurns > 0 || localHidden > 0) && (
                <div className="flex justify-center mb-4">
                  <button
                    onClick={handleLoadMore}
                    disabled={loadingHistory}
                    className="px-4 py-2 text-sm text-content-secondary hover:text-content-primary glass-surface rounded-full transition-colors cursor-pointer hover:scale-105 active:scale-95 disabled:opacity-60 disabled:cursor-default"
                  >
                    {loadingHistory
                      ? t(lang, "turn_nav_loading")
                      : t(lang, "load_more")}
                  </button>
                </div>
              )}

              {visibleTurns.map((turn, visIdx) => {
                const turnIdx = turnOffset + visIdx;
                const isCommandTurn = turnIsCommand[turnIdx] ?? false;
                const isLastTurn = turnIdx === turns.length - 1;
                const turnStreaming = isLastTurn && hasStreamingTurn;
                return (
                  <TurnView
                    key={firstLoadedTurn + turnIdx}
                    turn={turn}
                    turnNumber={firstLoadedTurn + turnIdx}
                    isLastTurn={isLastTurn}
                    turnsToRewind={
                      turnRewindCounts[turnIdx] ?? turns.length - turnIdx
                    }
                    busy={busy}
                    turnStreaming={turnStreaming}
                    terminated={terminatedTurnSet.has(firstLoadedTurn + turnIdx)}
                    lang={lang}
                    toolInputMap={toolInputMap}
                    pendingToolCalls={turnStreaming ? pendingToolCalls : undefined}
                    assistantBuffer={turnStreaming ? assistantBuffer : undefined}
                    streamingReasoning={turnStreaming ? streamingReasoning : undefined}
                    reasoningStreaming={turnStreaming ? reasoningStreaming : undefined}
                    retryStatus={turnStreaming ? retryStatus : undefined}
                    liveContentRef={turnStreaming ? observeLiveContent : undefined}
                    onRewindToTurn={
                      !isCommandTurn ? stableOnRewindToTurn : undefined
                    }
                    onRegenerate={stableOnRegenerate}
                    onForkTurn={!isCommandTurn ? stableOnForkTurn : undefined}
                    hasTopGap={visIdx > 0}
                    onOpenSessionFile={onOpenSessionFile}
                    onOpenExecution={onOpenExecution}
                  />
                );
              })}
              {showThinkingIndicator && (
                <div className="mt-4">
                  <ThinkingIndicator
                    lang={lang}
                    retry={compacting ? undefined : retryActive ? (retryStatus ?? undefined) : undefined}
                    label={
                      compacting
                        ? (compactionMessage ?? undefined)
                        : goalVerifying
                          ? t(lang, "goal_verifying")
                          : goalStarting
                            ? t(lang, "goal_starting")
                            : (bgAgentLabel ?? undefined)
                    }
                  />
                </div>
              )}
              {modal?.kind === "permission" && (
                <PermissionCard
                  modal={modal}
                  lang={lang}
                  onRespond={onPermissionResponse}
                />
              )}
              {/* key 绑定 request_id：新模态框（新问题）到来时整体重置 QuestionCard 内部状态；
            多问题切题时由 QuestionCard 回调 onTabChange 复用本组件的回到底部滚动 */}
              {modal?.kind === "question" && (
                <QuestionCard
                  key={modal?.request_id ? String(modal.request_id) : "q"}
                  modal={modal}
                  lang={lang}
                  onRespond={onQuestionResponse}
                  onTabChange={scrollToBottom}
                  onOpenPlan={onOpenPlanPreview}
                />
              )}
            </div>
          )}
        </div>
        {/* 一键回到底部浮动按钮：绝对定位于内层列容器（非滚动）底部，紧贴输入框上方，
          随输入框高度自动调整；不硬编码视口 bottom 偏移。
          水平对齐内容列中轴而非内层列中轴：左侧导航条(40px)与右侧预留带(40px)
          对称抵消后内容轴位于内层列 50%-20px（sm+）；移动端无导航条，右侧仅
          5.6px 边距 + 8px 滚动条槽，取 50%-7px */}
        {showScrollDown && (
          <button
            onClick={scrollToBottom}
            style={{ bottom: bottomInset + 12 }}
            className="absolute left-[calc(50%-7px)] sm:left-[calc(50%-20px)] -translate-x-1/2 z-30 w-9 h-9 flex items-center justify-center rounded-full bg-surface-card border border-border-medium shadow-card text-content-secondary hover:text-primary hover:border-primary/50 transition-colors duration-200 cursor-pointer animate-fade-in-up"
            title={t(lang, "scroll_to_bottom")}
          >
            <svg
              width="16"
              height="16"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M12 5v14M5 12l7 7 7-7" />
            </svg>
          </button>
        )}
      </div>
    </div>
  );
}

export function ThinkingIndicator({
  lang,
  retry,
  label,
}: {
  lang: UiLanguage;
  /** 模型请求重试进度：非空时文案切换为"重连中...N/M" */
  retry?: { attempt: number; max: number };
  /** 自定义等待文案（如"正在验证目标..."） */
  label?: string;
}) {
  return (
    <div className="flex items-center gap-2.5 py-1">
      <span className="flex gap-1">
        <span
          className="w-1.5 h-1.5 rounded-full bg-primary animate-bounce"
          style={{ animationDelay: "0ms" }}
        />
        <span
          className="w-1.5 h-1.5 rounded-full bg-primary animate-bounce"
          style={{ animationDelay: "150ms" }}
        />
        <span
          className="w-1.5 h-1.5 rounded-full bg-primary animate-bounce"
          style={{ animationDelay: "300ms" }}
        />
      </span>
      <span className="text-xs text-content-secondary animate-pulse">
        {retry
          ? t(lang, "reconnecting_attempt")
              .replace("{n}", String(retry.attempt))
              .replace("{total}", String(retry.max))
          : label ?? t(lang, "thinking")}
      </span>
    </div>
  );
}
