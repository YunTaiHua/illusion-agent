/**
 * @fileoverview 执行详情面板
 *
 * 右栏中的子智能体与命令执行过程：
 * - 子智能体：身份头 + 与主聊天同构的只读对话流（复用 TaskCompleteSection）
 * - 命令：命令头 + 实时输出
 *
 * 数据来自后端按工具调用保存的过程侧车，运行中由 tool_progress 增量补齐。
 * 视图只读，不承载发送、重试或审批操作。
 *
 * @module ExecutionDetail
 */

import { useEffect, useMemo, useRef, useState } from 'react';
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

/** 把子智能体过程事件整理成与主聊天一致的消息块。 */
function buildAgentBlocks(events: ExecutionEvent[]): AgentBlock[] {
  const blocks: AgentBlock[] = [];
  let reasoningParts: string[] = [];
  let textParts: string[] = [];
  let hasAssistant = false;
  const hasStructuredStart = events.some((event) => event.progress_type === 'tool_start');

  const flush = () => {
    if (hasAssistant && (reasoningParts.length > 0 || textParts.length > 0)) {
      blocks.push({
        kind: 'assistant',
        reasoning: reasoningParts.join(''),
        text: textParts.join(''),
      });
    }
    reasoningParts = [];
    textParts = [];
    hasAssistant = false;
  };

  for (const event of events) {
    if (event.type !== 'progress' || !event.message) continue;
    const type = event.progress_type || 'status';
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
      const existing = [...blocks].reverse().find(
        (block): block is Extract<AgentBlock, { kind: 'tool' }> =>
          block.kind === 'tool'
          && block.name === parsed.name
          && (parsed.id ? block.toolId === parsed.id : block.toolId === undefined),
      );
      if (existing) {
        existing.toolId = parsed.id ?? existing.toolId;
        if (Object.keys(parsed.input ?? {}).length > 0) existing.input = parsed.input;
      } else {
        blocks.push({ kind: 'tool', name: parsed.name, toolId: parsed.id, input: parsed.input });
      }
      continue;
    }
    if (type === 'tool') {
      flush();
      if (!hasStructuredStart) {
        blocks.push({ kind: 'tool', name: event.message.replace(/^running\s+/, '') });
      }
      continue;
    }
    if (type === 'tool_result') {
      const parsed = parsePayload(event.message);
      if (!parsed) continue;
      const target = [...blocks].reverse().find(
        (block): block is Extract<AgentBlock, { kind: 'tool' }> =>
          block.kind === 'tool'
          && block.output === undefined
          && (parsed.id ? block.toolId === parsed.id : (!parsed.name || block.name === parsed.name)),
      );
      if (target) {
        target.output = parsed.output;
        target.isError = parsed.is_error;
        target.toolId = parsed.id ?? target.toolId;
      }
    }
  }
  flush();
  return blocks;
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
  const result = useMemo(
    () => [...events].reverse().find((event) => event.type === 'result'),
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
      result={result}
      taskStatus={taskStatus}
      toolUseId={tab.toolUseId}
      onRequestExecutionEvents={onRequestExecutionEvents}
    />
  );
}

/** 子智能体详情：头 + 复用主聊天的过程折叠与消息组件。 */
function AgentDetail({ lang, events, input, result, taskStatus, toolUseId, onRequestExecutionEvents }: {
  lang: UiLanguage;
  events: ExecutionEvent[];
  input: Record<string, unknown>;
  result?: ExecutionEvent;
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
  const background = input.run_in_background === true;
  // 后台 agent 的“工具结果”只是启动回执，不应当作最终回复或完成状态
  const launchReceipt = background && (
    result?.structured_output?.background_launch === true
    || (!!result?.output && /launched in background|automatically notified/i.test(result.output))
  );
  const effectiveResult = launchReceipt ? undefined : result;
  // 跨进程运行时实时事件无法到达 Web 宿主，运行中通过侧车轮询刷新；
  // 已有真正最终结果后停止。
  const hasFinalResult = events.some((event) => event.type === 'result'
    && event.structured_output?.background_launch !== true
    && !/launched in background|automatically notified/i.test(event.output || ''));
  useEffect(() => {
    if (!toolUseId || !onRequestExecutionEvents || hasFinalResult) return;
    let count = 0;
    let timer: number | undefined;
    const refresh = () => {
      count += 1;
      if (count > 160) {
        if (timer !== undefined) window.clearInterval(timer);
        return;
      }
      onRequestExecutionEvents(toolUseId);
    };
    refresh();
    timer = window.setInterval(refresh, 750);
    return () => { if (timer !== undefined) window.clearInterval(timer); };
  }, [toolUseId, onRequestExecutionEvents, hasFinalResult]);
  // 任务列表是后台 Agent 完成态的唯一来源（启动回执不是最终结果）
  const externalStatus = normalizeTaskStatus(taskStatus);
  // 无任何过程事件（侧车过期/尚未写入）时不能冒充运行中
  const status = externalStatus ?? (effectiveResult
    ? (effectiveResult.is_error ? 'failed' : 'completed')
    : events.length > 0 ? 'running' : 'unknown');
  const blocks = useMemo(() => buildAgentBlocks(events), [events]);
  const promptItem = useMemo<TranscriptItem>(() => ({ role: 'user', text: prompt }), [prompt]);

  const lastBlock = blocks[blocks.length - 1];
  // 运行中最后一段助手内容走 StreamingReasoning/StreamingBuffer，由它们
  // 负责“思考先展开、正文到达后自动折叠”；完成后才落入静态条目。
  const liveBlock = status === 'running' && lastBlock?.kind === 'assistant' ? lastBlock : null;
  const completedFinal = !liveBlock && lastBlock?.kind === 'assistant' ? lastBlock.text : '';
  const finalText = (
    (effectiveResult?.output || '').replace(/^Agent '[^\n]*\n+/, '').trim()
    || completedFinal.trim()
  );
  // 运行中的最后一段助手内容已通过 streamingReasoning/assistantBuffer
  // 单独渲染，静态条目必须排除它，避免每个 token 重复显示。
  const processBlocks = useMemo(
    () => ((liveBlock || completedFinal) ? blocks.slice(0, -1) : blocks),
    [blocks, liveBlock, completedFinal],
  );
  const { items, pending, toolInputMap } = useMemo(() => {
    const processItems: TranscriptItem[] = [];
    const pendingCalls: PendingToolCall[] = [];
    const inputs = new Map<string, Record<string, unknown>>();
    processBlocks.forEach((block, index) => {
      if (block.kind === 'assistant') {
        processItems.push({
          role: 'assistant', text: block.text,
          reasoning: block.reasoning || undefined,
        });
        return;
      }
      if (block.output !== undefined) {
        processItems.push({
          role: 'tool_result', text: block.output, tool_name: block.name,
          tool_use_id: block.toolId, is_error: block.isError,
        });
        if (block.toolId && block.input) inputs.set(block.toolId, block.input);
        return;
      }
      const toolUseId = block.toolId ?? `agent-tool-${index}`;
      pendingCalls.push({
        tool_name: block.name, tool_use_id: toolUseId, tool_input: block.input,
      });
      if (block.input) inputs.set(toolUseId, block.input);
    });
    return { items: processItems, pending: pendingCalls, toolInputMap: inputs };
  }, [processBlocks]);
  // 与主聊天一致：只有没有在途工具、也没有实时内容时才等待模型
  const showThinking = status === 'running' && !liveBlock && pending.length === 0;
  const scrollRef = useRef<HTMLDivElement>(null);
  // 已完成的执行从顶部开始阅读；运行中默认跟随最新过程
  const followingRef = useRef(status === 'running');
  const initializedRef = useRef(false);
  const programmaticRef = useRef(false);
  const smoothUntilRef = useRef(0);
  const scrollFrameRef = useRef(0);
  const [showJump, setShowJump] = useState(false);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (!initializedRef.current) {
      initializedRef.current = true;
      if (followingRef.current) el.scrollTop = el.scrollHeight;
      return;
    }
    // 用户已上滑、或离底部很远时，绝不被新事件强制拉回底部
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (performance.now() < smoothUntilRef.current) return;
    if (!followingRef.current || distance > 200) {
      if (distance > 80) {
        followingRef.current = false;
        setShowJump(true);
      }
      return;
    }
    if (scrollFrameRef.current) return;
    programmaticRef.current = true;
    // 每帧最多触底一次，避免逐 token 触底造成抖动
    scrollFrameRef.current = requestAnimationFrame(() => {
      scrollFrameRef.current = 0;
      el.scrollTop = el.scrollHeight;
      programmaticRef.current = false;
    });
  }, [events.length]);
  const streamingReasoning = liveBlock?.reasoning || undefined;
  const assistantBuffer = liveBlock?.text || undefined;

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
              <span>{background ? t(lang, 'task_execution_background') : t(lang, 'task_execution_foreground')}</span>
            </div>
          </div>
          <StatusBadge status={status} />
        </div>
      </div>
      <div className="relative min-h-0 flex-1 overflow-hidden flex flex-col">
        <div
          ref={scrollRef}
          onScroll={(event) => {
            if (programmaticRef.current) return;
            if (performance.now() < smoothUntilRef.current) return;
            const el = event.currentTarget;
            // 与主聊天一致：距底部 80px 内恢复跟随，超出则显示回到底部
            const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
            followingRef.current = distance <= 80;
            setShowJump(distance > 80);
          }}
          className="min-h-0 flex-1 overflow-y-auto px-5 py-4 [scrollbar-gutter:stable]"
        >
        <div className="flex flex-col gap-1">
          {prompt && <MessageBubble item={promptItem} lang={lang} showActions={false} />}
          {(items.length > 0 || pending.length > 0 || status === 'running') && (
            <TaskCompleteSection
              streaming={status === 'running'}
              lang={lang}
              items={items}
              toolInputMap={toolInputMap}
              pendingToolCalls={pending}
              streamingReasoning={streamingReasoning}
              assistantBuffer={assistantBuffer}
              reasoningStreaming={!!streamingReasoning && !assistantBuffer}
            />
          )}
          {showThinking && <div className="mt-2"><ThinkingIndicator lang={lang} /></div>}
          {items.length === 0 && pending.length === 0 && !finalText && status !== 'running' && (
            <div className="py-10 text-center text-xs text-content-disabled">
              {t(lang, 'no_process_events')}
            </div>
          )}
          {finalText && (
            <MessageBubble item={{ role: 'assistant', text: finalText }} lang={lang} showActions={false} />
          )}
        </div>
        </div>
        {showJump && (
          <button
            type="button"
            onClick={() => {
              const el = scrollRef.current;
              if (!el) return;
              followingRef.current = true;
              setShowJump(false);
              smoothUntilRef.current = performance.now() + 500;
              el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
            }}
            title={t(lang, 'scroll_to_bottom')}
            aria-label={t(lang, 'scroll_to_bottom')}
            className="absolute bottom-3 left-1/2 -translate-x-1/2 z-10 w-9 h-9 flex items-center justify-center rounded-full glass-surface text-content-secondary hover:text-content-primary shadow-lg transition-all duration-200 hover:scale-110 active:scale-95 cursor-pointer"
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 4v16m-6-6 6 6 6-6" />
            </svg>
          </button>
        )}
      </div>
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
