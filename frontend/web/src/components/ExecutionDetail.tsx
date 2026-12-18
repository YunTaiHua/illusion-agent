/**
 * @fileoverview 执行详情面板
 *
 * 右栏中的子智能体执行过程：
 * - 身份头 + 与主聊天同构的只读对话流（复用 TaskCompleteSection）
 * - 按轮次组织：派发 prompt 与 send_message 追问各自开启一个可见轮次，
 *   该轮的思考/工具/回复归属于该轮，绝不并入上一轮的折叠过程
 * - 底部固定信息栏（状态 / 轮次 / 工具数 / 当前活动）
 *
 * 数据来自后端按工具调用保存的过程侧车，运行中由 tool_progress 增量补齐。
 * 视图只读，不承载发送、重试或审批操作。
 *
 * @module ExecutionDetail
 */

import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import MessageBubble from './MessageBubble';
import { TaskCompleteSection, ThinkingIndicator } from './ChatArea';
import type { ExecutionEvent, PendingToolCall, PreviewTab, TranscriptItem } from '../types/protocol';

interface ExecutionDetailProps {
  lang: UiLanguage;
  tab: PreviewTab;
  events: ExecutionEvent[];
  /** 关联任务状态（后台 Agent 完成态由任务列表提供） */
  taskStatus?: string;
  /** 请求刷新执行过程（运行中轮询侧车，兼容跨进程 Agent） */
  onRequestExecutionEvents?: (toolUseId: string) => void;
}

type AgentBlock =
  | { kind: 'assistant'; reasoning: string; text: string }
  | {
    kind: 'tool';
    name: string;
    toolId?: string;
    input?: Record<string, unknown>;
    output?: string;
    isError?: boolean;
  };

/** 单轮子智能体会话：用户消息 + 过程块 + 该轮最终结果。 */
interface AgentRound {
  /** 该轮用户消息（首轮为派发 prompt，后续为 send_message 追问） */
  prompt: string;
  blocks: AgentBlock[];
  /** 该轮 agent_final（result 事件）；运行中或缺省时为空 */
  result?: { output: string; isError: boolean };
}

/** 后台启动回执不是最终结果：不能当作一轮结束/完成状态。 */
const LAUNCH_RECEIPT_RE = /launched in background|automatically notified/i;

function isLaunchReceipt(event: ExecutionEvent): boolean {
  return event.structured_output?.background_launch === true
    || LAUNCH_RECEIPT_RE.test(event.output || '');
}

/** 解析结构化进度载荷（tool_start / tool_result）。 */
function parsePayload(message: string): {
  id?: string;
  name?: string;
  input?: Record<string, unknown>;
  output?: string;
  is_error?: boolean;
} | null {
  try {
    const parsed = JSON.parse(message) as Record<string, unknown>;
    if (!parsed || typeof parsed !== 'object') return null;
    return {
      id: typeof parsed.id === 'string' ? parsed.id : undefined,
      name: typeof parsed.name === 'string' ? parsed.name : undefined,
      input: parsed.input && typeof parsed.input === 'object'
        ? parsed.input as Record<string, unknown>
        : undefined,
      output: typeof parsed.output === 'string' ? parsed.output : undefined,
      is_error: parsed.is_error === true,
    };
  } catch {
    return null;
  }
}

/**
 * 把子智能体过程事件整理成按轮次分组的消息块。
 *
 * user_message 进度表示一次 send_message 续轮（后端在续轮真正开始时写入），
 * 它之前的全部块归上一轮，之后的思考/工具/回复归新的一轮；result 事件
 * 归属当前轮。这样追问消息始终是独立的用户可见轮次，后续过程不会塞进
 * 上一轮的「任务进行中/任务完成」折叠里。
 */
function buildAgentRounds(events: ExecutionEvent[], initialPrompt: string): AgentRound[] {
  const rounds: AgentRound[] = [{ prompt: initialPrompt, blocks: [] }];
  let reasoningParts: string[] = [];
  let textParts: string[] = [];
  let hasAssistant = false;
  const hasStructuredStart = events.some((event) => event.progress_type === 'tool_start');

  const current = () => rounds[rounds.length - 1]!;
  const flush = () => {
    if (hasAssistant && (reasoningParts.length > 0 || textParts.length > 0)) {
      current().blocks.push({
        kind: 'assistant',
        reasoning: reasoningParts.join(''),
        text: textParts.join(''),
      });
    }
    reasoningParts = [];
    textParts = [];
    hasAssistant = false;
  };
  /** 反向查找最近的工具块（跨轮次：结果可能晚于下一轮的消息到达）。 */
  const findTool = (
    predicate: (block: Extract<AgentBlock, { kind: 'tool' }>) => boolean,
  ): Extract<AgentBlock, { kind: 'tool' }> | undefined => {
    for (let round = rounds.length - 1; round >= 0; round -= 1) {
      const blocks = rounds[round]!.blocks;
      for (let index = blocks.length - 1; index >= 0; index -= 1) {
        const block = blocks[index]!;
        if (block.kind === 'tool' && predicate(block)) return block;
      }
    }
    return undefined;
  };

  for (const event of events) {
    if (event.type === 'progress' && event.message) {
      const type = event.progress_type || 'status';
      if (type === 'user_message') {
        flush();
        if (event.message.trim()) {
          rounds.push({ prompt: event.message, blocks: [] });
        }
        continue;
      }
      if (type === 'thinking' || type === 'text') {
        hasAssistant = true;
        if (type === 'thinking') reasoningParts.push(event.message);
        else textParts.push(event.message);
        continue;
      }
      if (type === 'tool_start') {
        const parsed = parsePayload(event.message);
        if (!parsed?.name) continue;
        flush();
        const existing = findTool((block) => block.name === parsed.name
          && (parsed.id ? block.toolId === parsed.id : block.toolId === undefined));
        if (existing) {
          existing.toolId = parsed.id ?? existing.toolId;
          if (Object.keys(parsed.input ?? {}).length > 0) existing.input = parsed.input;
        } else {
          current().blocks.push({ kind: 'tool', name: parsed.name, toolId: parsed.id, input: parsed.input });
        }
        continue;
      }
      if (type === 'tool') {
        flush();
        if (!hasStructuredStart) {
          current().blocks.push({ kind: 'tool', name: event.message.replace(/^running\s+/, '') });
        }
        continue;
      }
      if (type === 'tool_result') {
        const parsed = parsePayload(event.message);
        if (!parsed) continue;
        const target = findTool((block) => block.output === undefined
          && (parsed.id ? block.toolId === parsed.id : (!parsed.name || block.name === parsed.name)));
        if (target) {
          target.output = parsed.output;
          target.isError = parsed.is_error;
          target.toolId = parsed.id ?? target.toolId;
        }
      }
      continue;
    }
    if (event.type === 'result') {
      if (isLaunchReceipt(event)) continue;
      flush();
      current().result = { output: event.output ?? '', isError: event.is_error === true };
    }
  }
  flush();
  return rounds;
}

/** 单轮视图：把块拆成过程条目/在途工具，并选出该轮最终回复。 */
function buildRoundView(round: AgentRound, live: boolean) {
  const blocks = round.blocks;
  const lastBlock = blocks[blocks.length - 1];
  // 运行中的最后一段助手内容走 StreamingReasoning/StreamingBuffer，由它们
  // 负责「思考先展开、正文到达后自动折叠」；完成后才落入静态条目。
  const liveBlock = live && lastBlock?.kind === 'assistant' ? lastBlock : null;
  const finalBlockText = !live && lastBlock?.kind === 'assistant' ? lastBlock.text : '';
  // 已渲染的最终回复从折叠过程中排除，避免重复显示。
  const processBlocks = (liveBlock || finalBlockText) ? blocks.slice(0, -1) : blocks;
  const items: TranscriptItem[] = [];
  const pending: PendingToolCall[] = [];
  const inputs = new Map<string, Record<string, unknown>>();
  processBlocks.forEach((block, index) => {
    if (block.kind === 'assistant') {
      items.push({
        role: 'assistant', text: block.text,
        reasoning: block.reasoning || undefined,
      });
      return;
    }
    if (block.output !== undefined) {
      items.push({
        role: 'tool_result', text: block.output, tool_name: block.name,
        tool_use_id: block.toolId, is_error: block.isError,
      });
      if (block.toolId && block.input) inputs.set(block.toolId, block.input);
      return;
    }
    // 空字符串 id 一并兜底：TaskCompleteSection 用 falsy 判断锚点，
    // 否则会出现「中断气泡 + 末尾 pending」同 key 重复行。
    const toolId = block.toolId || `agent-tool-${index}`;
    // 在途工具必须保留调用位置的锚点条目：只放进 pending 会被
    // TaskCompleteSection 追加到已完成工具之后，并行调用时（后发起的先完成）
    // 工具行会在各自完成瞬间上下跳动。
    items.push({
      role: 'tool', text: block.name, tool_name: block.name,
      tool_use_id: toolId, tool_input: block.input,
    });
    pending.push({ tool_name: block.name, tool_use_id: toolId, tool_input: block.input });
    if (block.input) inputs.set(toolId, block.input);
  });
  const resultText = (round.result?.output ?? '')
    .replace(/^Agent '[^\n]*\n+/, '')
    .trim();
  // 运行中且存在实时助手块时只走流式展示：result 事件可能先于任务完成态
  // 到达（后台 Agent 的完成态依赖任务列表轮询），若此时同时渲染最终回复，
  // 会与流式正文重复出现一瞬间。末块不是助手块（停在工具调用）时不存在
  // 流式正文，可先行展示 result，避免等待状态落定
  const finalText = live && liveBlock ? '' : (resultText || finalBlockText.trim());
  // 最终回复的思考过程：完成后仍保留在折叠区内（与主聊天一致，展开可见）
  const finalReasoning = live ? undefined : (lastBlock?.kind === 'assistant'
    ? lastBlock.reasoning.trim() || undefined
    : undefined);
  return { liveBlock, items, pending, inputs, finalText, finalReasoning };
}

/**
 * 执行详情面板
 *
 * @param props - 组件属性
 * @returns 执行详情 JSX 元素
 */
export default function ExecutionDetail({ lang, tab, events, taskStatus, onRequestExecutionEvents }: ExecutionDetailProps) {
  const start = useMemo(
    () => [...events].reverse().find((event) => event.type === 'start' && event.tool_input),
    [events],
  );
  const input = start?.tool_input ?? {};
  const toolName = String(start?.tool_name || tab.toolName || 'tool');
  // 命令与文件工具不再提供右栏执行详情
  if (toolName !== 'agent') return null;

  return (
    <AgentDetail
      lang={lang}
      events={events}
      input={input}
      taskStatus={taskStatus}
      toolUseId={tab.toolUseId}
      onRequestExecutionEvents={onRequestExecutionEvents}
    />
  );
}

/** 子智能体详情：头 + 按轮次复用的过程折叠与消息组件 + 固定底栏。 */
function AgentDetail({ lang, events, input, taskStatus, toolUseId, onRequestExecutionEvents }: {
  lang: UiLanguage;
  events: ExecutionEvent[];
  input: Record<string, unknown>;
  taskStatus?: string;
  toolUseId?: string;
  onRequestExecutionEvents?: (toolUseId: string) => void;
}) {
  const subagent = String(input.subagent_type || 'general-purpose')
    .replace(/_/g, '-')
    .split('-')
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join('');
  const prompt = String(input.prompt || '');
  const description = String(input.description || '');
  const lastResult = useMemo(
    () => [...events].reverse().find((event) => event.type === 'result' && !isLaunchReceipt(event)),
    [events],
  );
  // 任务列表是后台 Agent 完成态的唯一来源（启动回执不是最终结果）
  const externalStatus = normalizeTaskStatus(taskStatus);
  // 无任何过程事件（侧车过期/尚未写入）时不能冒充运行中
  const status = externalStatus ?? (lastResult
    ? (lastResult.is_error ? 'failed' : 'completed')
    : events.length > 0 ? 'running' : 'unknown');
  const running = status === 'running';
  const finished = status === 'completed' || status === 'failed';

  // 运行中轮询侧车：不设次数上限（跨进程 Agent 没有实时事件，长任务必须
  // 持续刷新）；长时间运行降低频率，避免高频轮询压垮宿主。任务结束后
  // 停止；send_message 续轮使任务重新 running 时本 effect 自动重启。
  useEffect(() => {
    if (!toolUseId || !onRequestExecutionEvents || finished) return;
    let cancelled = false;
    let timer: number | undefined;
    let count = 0;
    const tick = () => {
      if (cancelled) return;
      count += 1;
      onRequestExecutionEvents(toolUseId);
      timer = window.setTimeout(tick, count < 160 ? 750 : 2000);
    };
    onRequestExecutionEvents(toolUseId);
    timer = window.setTimeout(tick, 750);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [toolUseId, onRequestExecutionEvents, finished]);

  const rounds = useMemo(() => buildAgentRounds(events, prompt), [events, prompt]);
  const views = useMemo(
    () => rounds.map((round, index) => buildRoundView(round, running && index === rounds.length - 1)),
    [rounds, running],
  );
  const lastView = views[views.length - 1];
  // 与主聊天一致：只有没有在途工具、也没有实时内容时才等待模型
  const showThinking = running && !!lastView
    && !lastView.liveBlock && lastView.pending.length === 0;

  // === 滚动跟随 ===
  // 内容增长触发（ResizeObserver）而不是按事件条数：连续思考/正文增量会被
  // 合并进同一条事件，按条数触发会在长思考期间完全失去跟随。
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const followRef = useRef(status === 'running');
  // 程序滚动标记：自动贴底赋值 scrollTop 后派生的 scroll 事件用此忽略。
  // 流式逐帧增高时事件与增长交错到达，陈旧的滚动事件会把跟随状态误判为
  // 「用户脱离底部」，随后内容收缩（思考块自动折叠）触发钳制回跳——
  // 视口在贴底与脱底之间反复横跳（自动跟随中的上下抖动来源之一）
  const programmaticScrollRef = useRef(false);
  // 仅平滑「回到底部」动画期间忽略滚动事件（动画中段 scrollTop 介于起点
  // 与底部之间，会被误判为用户上滑）。即时自动贴底不需要抑制：它产生的
  // 滚动事件 distance≈0，本就会维持跟随；用户上滑的滚动事件则立即打断。
  const smoothScrollUntilRef = useRef(0);
  const lastScrollTopRef = useRef(0);
  const [showJump, setShowJump] = useState(false);

  const scrollToBottom = useCallback((smooth: boolean) => {
    const el = scrollRef.current;
    if (!el) return;
    if (smooth) {
      el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
      return;
    }
    const prevTop = el.scrollTop;
    el.scrollTop = el.scrollHeight;
    lastScrollTopRef.current = el.scrollTop;
    if (el.scrollTop !== prevTop) programmaticScrollRef.current = true;
  }, []);
  // RO 回调仅挂载时建立，用 ref 读取最新运行态（避免闭包捕获旧值）
  const runningRef = useRef(running);
  runningRef.current = running;
  useLayoutEffect(() => {
    if (!running) return;
    // 进入运行态（含打开时状态尚未解析、后续恢复运行）：恢复跟随并贴底
    followRef.current = true;
    setShowJump(false);
    scrollToBottom(false);
  }, [running, scrollToBottom]);

  useEffect(() => {
    const content = contentRef.current;
    const el = scrollRef.current;
    if (!content || !el) return;
    let prevScrollHeight = el.scrollHeight;
    let prevClientWidth = el.clientWidth;
    const observer = new ResizeObserver(() => {
      const scrollHeight = el.scrollHeight;
      const clientWidth = el.clientWidth;
      const shrank = scrollHeight < prevScrollHeight;
      const widthChanged = clientWidth !== prevClientWidth;
      prevScrollHeight = scrollHeight;
      prevClientWidth = clientWidth;
      const distance = scrollHeight - el.scrollTop - el.clientHeight;
      if (distance <= 80) {
        if (followRef.current || shrank) {
          // 触底（含内容折叠/视口钳制回落）：恢复跟随并隐藏按钮
          followRef.current = true;
          setShowJump(false);
          // 运行中单次增量常小于阈值：阈值内也立即贴底，避免积压到超过阈值才追赶
          if (!shrank && runningRef.current && distance > 1) scrollToBottom(false);
        } else {
          // 用户主动上滑后停在阈值内：保持脱离跟随，不把视口拉回
          setShowJump(true);
        }
        return;
      }
      if (!followRef.current) {
        // 未跟随态内容展开/折叠（点击「任务完成」、工具行开合）不一定
        // 派生 scroll 事件：远离底部即显示按钮
        setShowJump(true);
        return;
      }
      if (runningRef.current || shrank || widthChanged) {
        // RO 回调运行于重排后、绘制前：直接贴底，消除「先绘制旧位置、
        // 下一帧经 rAF 再吸附」的一帧滞后——流式逐帧增高时表现为视口
        // 上下抖动。贴底只改 scrollTop，不改变被观察元素尺寸，不会
        // 引发观察循环。
        scrollToBottom(false);
        setShowJump(false);
        return;
      }
      // 已结束态内容增高来自用户展开过程块：不强行贴底，停止跟随并显示
      // 按钮，避免把正在阅读的展开内容顶出视口
      followRef.current = false;
      setShowJump(true);
    });
    observer.observe(content);
    observer.observe(el);
    return () => {
      observer.disconnect();
    };
  }, [scrollToBottom]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const top = el.scrollTop;
    // 平滑滚动动画期间的事件不参与「用户脱离底部」判定，但保持位置基线更新
    if (performance.now() < smoothScrollUntilRef.current) {
      lastScrollTopRef.current = top;
      return;
    }
    // 程序滚动（自动贴底）派生的事件不参与跟随状态判定
    if (programmaticScrollRef.current) {
      programmaticScrollRef.current = false;
      lastScrollTopRef.current = top;
      return;
    }
    const distance = el.scrollHeight - top - el.clientHeight;
    // 用户上滑即使仍在阈值内也视为脱离跟随，避免流式增量把视口立刻吸回
    const scrolledUp = top < lastScrollTopRef.current - 1 && distance > 1;
    lastScrollTopRef.current = top;
    const following = !scrolledUp && distance <= 80;
    followRef.current = following;
    setShowJump(!following);
  };

  const jumpToBottom = () => {
    followRef.current = true;
    setShowJump(false);
    smoothScrollUntilRef.current = performance.now() + 500;
    scrollToBottom(true);
  };

  // === 底栏摘要 ===
  const toolCount = useMemo(() => rounds.reduce(
    (total, round) => total + round.blocks.filter((block) => block.kind === 'tool').length,
    0,
  ), [rounds]);
  const lastToolName = useMemo(() => {
    for (let round = rounds.length - 1; round >= 0; round -= 1) {
      const blocks = rounds[round]!.blocks;
      for (let index = blocks.length - 1; index >= 0; index -= 1) {
        const block = blocks[index]!;
        if (block.kind === 'tool') return block.name;
      }
    }
    return '';
  }, [rounds]);
  const activity = running
    ? (lastView?.liveBlock?.text
      ? t(lang, 'agent_footer_replying')
      : lastView?.liveBlock?.reasoning
        ? t(lang, 'agent_footer_thinking')
        : lastView?.pending.length
          ? t(lang, 'agent_footer_running_tool').replace('{name}', lastView.pending[lastView.pending.length - 1]!.tool_name)
          : t(lang, 'agent_footer_waiting'))
    : (lastToolName ? t(lang, 'agent_footer_latest').replace('{name}', lastToolName) : '');
  const statusLabel = status === 'completed'
    ? t(lang, 'agent_footer_completed')
    : status === 'failed'
      ? t(lang, 'agent_footer_failed')
      : status === 'unknown'
        ? t(lang, 'agent_footer_unknown')
        : t(lang, 'agent_footer_running');

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 border-b border-border-light px-5 py-4">
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="truncate text-base font-semibold text-content-primary">
              {description || t(lang, 'execution_detail')}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-content-disabled">
              <span className="text-primary">{subagent}</span>
              <span>{t(lang, 'task_execution_background')}</span>
            </div>
          </div>
          <StatusBadge status={status} />
        </div>
      </div>
      <div className="relative min-h-0 flex-1 flex flex-col">
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="agent-detail-scroll min-h-0 flex-1 overflow-y-auto px-5 py-4 [scrollbar-gutter:stable]"
        >
          <div ref={contentRef} className="flex flex-col gap-1">
            {rounds.map((round, index) => {
              const view = views[index]!;
              const live = running && index === rounds.length - 1;
              return (
                <Fragment key={index}>
                  {round.prompt && (
                    <div className={index > 0 ? "pt-4" : undefined}>
                      {/* 追问轮次与前一轮回复之间留出顶隙，避免用户消息和
                          上一轮 LLM 回复挤在一块 */}
                      <MessageBubble
                        item={{ role: 'user', text: round.prompt }}
                        lang={lang}
                        showActions={false}
                      />
                    </div>
                  )}
                  {(view.items.length > 0 || view.pending.length > 0 || live || !!view.finalReasoning) && (
                    <TaskCompleteSection
                      streaming={live}
                      lang={lang}
                      items={view.items}
                      toolInputMap={view.inputs}
                      pendingToolCalls={view.pending}
                      finalReasoning={view.finalReasoning}
                      terminated={!live && index === rounds.length - 1 && status === 'failed'}
                      streamingReasoning={live ? view.liveBlock?.reasoning || undefined : undefined}
                      assistantBuffer={live ? view.liveBlock?.text || undefined : undefined}
                      reasoningStreaming={live
                        ? !!view.liveBlock?.reasoning && !view.liveBlock?.text
                        : undefined}
                    />
                  )}
                  {live && showThinking && <div className="mt-2"><ThinkingIndicator lang={lang} /></div>}
                  {view.finalText && (
                    <MessageBubble
                      item={{ role: 'assistant', text: view.finalText }}
                      lang={lang}
                      showActions={false}
                    />
                  )}
                </Fragment>
              );
            })}
            {events.length === 0 && status !== 'running' && (
              <div className="py-10 text-center text-xs text-content-disabled">
                {t(lang, 'no_process_events')}
              </div>
            )}
          </div>
        </div>
        {showJump && (
          <button
            type="button"
            onClick={jumpToBottom}
            title={t(lang, 'scroll_to_bottom')}
            aria-label={t(lang, 'scroll_to_bottom')}
            className="absolute bottom-3 left-1/2 -translate-x-1/2 z-10 w-9 h-9 flex items-center justify-center rounded-full bg-surface-card border border-border-medium shadow-card text-content-secondary hover:text-primary hover:border-primary/50 transition-colors duration-200 cursor-pointer"
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 4v16m-6-6 6 6 6-6" />
            </svg>
          </button>
        )}
      </div>
      {/* 固定底栏：过程区下方常驻，顶部细边框。运行中显示当前活动，
          结束后显示最近工具；轮次/工具数始终可见。 */}
      <footer className="shrink-0 border-t border-border-light px-5 py-2 flex items-center gap-2 text-[11px] text-content-secondary select-none">
        <span className="shrink-0 font-medium">{statusLabel}</span>
        {rounds.length > 1 && (
          <>
            <span className="shrink-0 text-content-disabled">·</span>
            <span className="shrink-0">{t(lang, 'agent_footer_round').replace('{n}', String(rounds.length))}</span>
          </>
        )}
        <span className="shrink-0 text-content-disabled">·</span>
        <span className="shrink-0 tabular-nums">{t(lang, 'agent_footer_tools').replace('{n}', String(toolCount))}</span>
        {activity && (
          <span className="ml-auto min-w-0 truncate text-right text-content-disabled" title={activity}>{activity}</span>
        )}
      </footer>
    </div>
  );
}

/** 将后端任务状态映射为执行详情展示状态。 */
function normalizeTaskStatus(status?: string): 'running' | 'completed' | 'failed' | undefined {
  if (!status) return undefined;
  if (['pending', 'running', 'queued', 'starting'].includes(status)) return 'running';
  if (['failed', 'error', 'interrupted', 'killed', 'cancelled'].includes(status)) return 'failed';
  if (['completed', 'done', 'success', 'stopped'].includes(status)) return 'completed';
  return undefined;
}

/** 语义状态徽标：身份颜色不参与状态表达。 */
function StatusBadge({ status }: { status: string }) {
  const cls = status === 'completed'
    ? 'border-border-light text-content-secondary'
    : status === 'failed'
      ? 'border-danger/30 text-danger'
      : status === 'unknown'
        ? 'border-border-light text-content-disabled'
        : 'border-primary/30 text-primary';
  return (
    <span className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-medium ${cls}`}>
      {status === 'completed' ? '✓' : status === 'failed' ? '!' : status === 'unknown' ? '?' : '●'}
    </span>
  );
}
