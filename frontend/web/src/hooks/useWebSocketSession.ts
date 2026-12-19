/**
 * @fileoverview WebSocket 会话管理 Hook（多会话并发）
 *
 * 本模块提供 useWebSocketSession Hook，用于管理与后端的 WebSocket 通信。
 *
 * 多会话架构：
 * - 后端为每个会话维护独立运行时（独立引擎），行任务并发执行互不阻塞。
 * - 前端为每个会话维护独立视图（SessionView）：转录、流式缓冲、工具调用、
 *   模态框、busy 状态等全部按会话隔离。
 * - 后端事件携带 session_id 字段，本 hook 按会话路由到对应视图；
 *   全局事件（设置/任务/资源/模型）保持全局。
 * - 切换会话为纯本地切换（视图已就绪时），无需请求后端；
 *   首次打开/页面刷新后的会话通过 web_restore_session 惰性恢复。
 * - 对外暴露的 API 表面保持单会话语义：staticItems / assistantBuffer /
 *   busy / modal 等均读取"活跃会话"视图，上层组件无需感知多会话。
 *
 * @module useWebSocketSession
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { createBrowserFrameStore, type BrowserFrameStore } from '../lib/browserFrameStore';

import { attachAuthHeaders } from '../utils/launchToken';
import { fileMentionChoices } from '../utils/mention';

import type {
  AgentCatalog,
  AgentModelOption,
  AgentTaskItem,
  ImageAttachment,
  BackendEvent,
  FileContentPayload,
  FileTreeNode,
  FileMentionCandidate,
  GitStatusSnapshot,
  GoalStatus,
  McpServerSnapshot,
  BrowserState,
  BrowserFrame,
  BrowserPickResult,
  ExecutionEvent,
  PendingToolCall,
  PluginSnapshot,
  HookEntry,
  PreviewTab,
  QueueAction,
  QueuedInputItem,
  RuleSnapshot,
  SessionFileItem,
  SkillSnapshot,
  SlashCommandEntry,
  SwarmNotificationSnapshot,
  SwarmTeammateSnapshot,
  TaskSnapshot,
  TaskOutputPayload,
  TodoItemSnapshot,
  ToastPayload,
  TranscriptItem,
  TurnOutlineEntry,
  WebWorkspaceItem,
} from '../types/protocol';

import {
  BROWSER_PLACEHOLDER_KEY as browserPreviewPlaceholderKey,
  reconcileBrowserPreviewTabs,
} from '../lib/browserPreviewTabs';

/**
 * 助手流式回复刷新间隔（毫秒）
 * 控制助手回复文本/思考文本在屏幕上的更新频率（约 60fps）
 */
const ASSISTANT_DELTA_FLUSH_MS = 16;
const EMPTY_SLASH_COMMANDS: SlashCommandEntry[] = [];

/**
 * 助手流式回复刷新字符阈值
 * 当缓冲的字符数达到此值时立即刷新
 */
const ASSISTANT_DELTA_FLUSH_CHARS = 16;

/**
 * 会话级上下文/用量字段（随 web_sessions 推送，行任务结束时刷新）
 *
 * 多会话模式下这些数据按会话推送（后端全局 state_snapshot 已剔除），
 * web_sessions 到达时合并进对应会话视图的 status，供右栏展示。
 */
const SESSION_STATUS_FIELDS = [
  'context_tokens',
  'context_trigger',
  'context_confidence',
  'context_breakdown',
  'context_media_count',
  'context_media_bytes',
  'input_tokens',
  'output_tokens',
  'cache_read_input_tokens',
  'cache_creation_input_tokens',
  'context_cache_read',
  'context_cache_creation',
  'context_input',
  'context_output',
  'goal',
] as const;

/**
 * 去掉命令层追加的用法行（`Usage: /agent ...` / `用法：/agent ...`）
 *
 * `/agent <id>` 输出已标记 raw_output，新后端不再追加/本地化；此处兼容旧后端
 * 与处理器自带 Usage 的情况。只剥末尾一条，不能复用 App.tsx 的 stripUsageHint
 * （它在首个 Usage 行整段截断，会把任务输出里更早的 Usage 行之后全部吃掉）。
 */
function stripTrailingCommandUsage(text: string): string {
  return text.replace(/\n{2,}(?:Usage|用法)\s*[:：]\s*\/agent\b[^\n]*\s*$/i, '').trimEnd();
}

/** 智能体摘要合成标签页的稳定键（身份与展示文案解耦，切换语言不产生新标签页） */
function agentSummaryTabKey(id: string): string {
  return `content|agent-summary|${id}`;
}

/**
 * restore_completed 的 state 载荷中属于会话的键
 *
 * 后端 _session_state_payload 基于全局 app_state 生成，包含全局键
 * （model/effort/permission_mode/ui_language 等）。这些全局键必须由
 * 全局 state_snapshot / web_setting_changed 驱动，若存入 view.status
 * 会用恢复时的旧值影子化后续全局更新（工具栏下拉显示过期）。
 */
const SESSION_STATUS_KEYS = new Set<string>([
  ...SESSION_STATUS_FIELDS,
  'session_id',
  'phase',
  // 注意：context_window 是全局设置，由 state_snapshot 权威驱动，
  // 不放入会话键——否则恢复快照会影子化用户后续的窗口调整
]);

/**
 * 遮罩层连接错误分类。
 * - auth：认证失败（凭据缺失 / 无效 / 后端重启后 token 过期且 cookie 失效）；
 * - unreachable：后端不可达（未启动 / 崩溃 / 网络中断）。
 */
export interface WebConnectionError {
  kind: 'auth' | 'unreachable';
}

/**
 * 连接失败时探测后端可达性（REST 轻量探测，携带 launch token）。
 *
 * WS 握手失败拿不到状态码（浏览器规范所限），只能靠 REST 旁路区分
 * 「认证失败」与「服务不可达」，遮罩据此展示不同的解决方式。
 *
 * @returns 认证失败 / 不可达；后端实际可达（瞬间抖动）时为 null
 */
async function probeBackendError(): Promise<WebConnectionError | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 4000);
  let res: Response;
  try {
    res = await fetch('/api/envs', {
      headers: attachAuthHeaders({}),
      signal: controller.signal,
    });
  } catch {
    return { kind: 'unreachable' };
  } finally {
    clearTimeout(timer);
  }
  if (res.status === 401 || res.status === 403) return { kind: 'auth' };
  if (res.ok) return null; // 后端可达：可能是瞬断，遮罩继续等待重连
  return { kind: 'unreachable' };
}

/**
 * 工具调用行匹配正则表达式
 *
 * 匹配模型可能嵌入在助手文本中的工具调用预览行。
 * 例如："  bash (git add ...)" 或 "read (file_path: ...)"
 */
const TOOL_CALL_LINE_RE = /^\s{2,}\w[\w-]*\s*\(.*\)\s*$/;

/**
 * 变更类工具集合
 *
 * 这些工具执行完成后可能改动工作区（文件/目录/配置），右栏数据
 * （文件树 / Git 状态 / 资源快照）需要随之无感刷新。触发后经统一
 * 刷新函数（refreshRightPanel）防抖合并，避免工具链内连续变更时
 * 重复请求。
 */
const CHANGE_TOOLS = new Set(['edit_file', 'write_file', 'bash', 'powershell', 'agent']);

/**
 * 从助手文本中移除工具调用预览行
 *
 * @param text - 原始助手文本
 * @returns 移除工具调用行后的文本
 */
function stripToolCallLines(text: string): string {
  const lines = text.split('\n');
  const filtered = lines.filter((line) => !TOOL_CALL_LINE_RE.test(line));
  return filtered.length > 0 ? filtered.join('\n') : text;
}

/**
 * 重放/恢复的 assistant 消息剥离工具调用预览行
 *
 * 直播路径（assistant_complete / tool_started flush）pushStatic 前都会
 * stripToolCallLines，而 rewind/restore 重放的 msg.text 是未清洗的原始文本，
 * 此处统一清洗，保证与直播显示一致。
 */
function stripReplayItems(items: TranscriptItem[]): TranscriptItem[] {
  return items.map((item) =>
    item.role === 'assistant' && item.text
      ? { ...item, text: stripToolCallLines(item.text) }
      : item,
  );
}

/**
 * 计算转录头部前 nTurns 轮消耗的条目数（去掉前 nTurns 轮的起始下标）
 *
 * web_history 前插时用于截掉与新页重叠的头部轮次。
 *
 * @param items - 转录项列表（user 条目开轮）
 * @param turns - 要跳过的轮数（<= 0 返回 0）
 * @returns 截掉前 turns 轮后的起始下标（不足时为 items.length）
 */
function countLeadingTurnItems(items: TranscriptItem[], turns: number): number {
  if (turns <= 0) return 0;
  let seen = 0;
  for (let i = 0; i < items.length; i++) {
    if (items[i]!.role === 'user') {
      seen += 1;
      if (seen > turns) return i;
    }
  }
  return items.length;
}

/**
 * 选项类型
 */
type Option = { value: string; label: string; active?: boolean };

/**
 * 选择请求载荷类型
 *
 * 后端发送到前端的选择请求，用于显示选择模态对话框。
 */
export type SelectRequestPayload = {
  /** 关联的命令名称 */
  command: string;
  /** 对话框标题 */
  title: string;
  /** 可选项列表 */
  options: Array<{ value: string; label: string; description?: string; active?: boolean }>;
};

/**
 * 会话视图状态接口
 *
 * 前端为每个会话维护的独立状态。所有会话级事件按 session_id 路由到
 * 对应视图，未 materialized 的视图在恢复完成后填充。
 */
interface SessionViewState {
  /** 会话 ID */
  id: string;
  /** 会话显示标签 */
  label: string;
  /** 会话所属工作区目录（多目录空间，侧边栏分组与目录按钮展示依据） */
  cwd: string;
  /** 当前行在转录中的起点；可指向 items.length（首段尚在流式缓冲中）。 */
  liveTurnStartIndex: number | null;
  /** 未物化视图收到真实 user 时记下其绝对轮号，用于和分页恢复边界对齐。 */
  liveUserTurn?: number;
  /** dispatching 连接 setBusyTrue 与紧随的 sendRequest；查询回执只释放自己的请求。 */
  busy: false | 'dispatching' | 'line' | { queryId: string };
  /** 会话阶段：idle/thinking/tool_executing/awaiting_input */
  phase: string;
  /** 是否已加载转录（恢复完成） */
  materialized: boolean;
  /** 是否正在恢复中（列表项显示加载动画） */
  restoring: boolean;
  /** 后端是否持有该会话的内存运行时 */
  inMemory: boolean;
  /** 转录项列表；仅无 ID 预启动后补发真实 ID 时需在工具锚上保留路由别名。 */
  items: Array<TranscriptItem & { sourceToolId?: string }>;
  /** 助手流式缓冲 */
  assistantBuffer: string;
  /** 流式思考文本 */
  streamingReasoning: string;
  /** 待处理工具调用 */
  pendingToolCalls: PendingToolCall[];
  /** 会话级状态（restore_completed 携带，覆盖全局状态的部分字段） */
  status: Record<string, unknown>;
  /** 会话级模态框（权限/问答/计划审批） */
  modal: Record<string, unknown> | null;
  /** 会话级待办事项 */
  todoItems: TodoItemSnapshot[];
  /** 待发送队列（任务运行中提交的消息） */
  queue: QueuedInputItem[];
  /** 会话级内联选项（B 通道多步选择） */
  inlineOptions: SelectRequestPayload | null;
  /** reasoning 是否正在流式（大脑脉冲动画跟随：流完即停，text 继续流不影响） */
  reasoningStreaming: boolean;
  /** 停止请求已发送、等待后端确认 */
  stopping: boolean;
  /** 模型请求重试进度（web_retry_status；null 表示未在重连，思考指示器据此切换文案） */
  retryStatus: { attempt: number; max: number } | null;
  /** 上下文压缩进行中文案（web_compaction_status；null 表示未在压缩） */
  compactionMessage: string | null;
  /** 后台代理状态文案（bg_agent_status；思考指示器展示，随行结束清空） */
  bgAgentLabel: string | null;
  /** 后端行任务是否在途（line_started 置位，line_complete / finishLine 清除） */
  lineRunning: boolean;
  /** Goal 完成验证进行中（无流式输出的空白窗口，届时显示目标验证指示器） */
  goalVerifying: boolean;
  /** Goal 首轮工作开始中（尚未验证） */
  goalStarting: boolean;
  /** 非正常完成的轮次（用户停止/流中断/错误，绝对轮号）：过程块保持展开不自动折叠 */
  terminatedTurns: number[];
  /** 全量轮次大纲（web_restore_completed 携带；null 表示无后端大纲，导航退化为本地轮次） */
  turnOutline: TurnOutlineEntry[] | null;
  /** 转录整体替换信号（rewind/compact，Date.now()）；ChatArea 据此强制回底部 */
  transcriptReplaceTick: number;
  /** 已载入最小轮号（1-based；分页恢复的头部边界） */
  firstLoadedTurn: number;
  /** 历史分页加载中（导航跳转/加载更早按钮的防重标记） */
  loadingHistory: boolean;
}

/**
 * 会话级流式缓冲
 *
 * assistant_delta 等流式事件按会话分桶缓冲，避免并发会话互相串扰。
 * 正文与思考增量共用同一刷帧节奏（时间阈值 + 字符阈值），思考增量
 * 不再逐条触发视图更新，与正文同帧到达。
 */
interface StreamBuffer {
  /** 待刷帧的正文增量 */
  pending: string;
  /** 已刷入视图的正文累计值 */
  raw: string;
  /** 已刷入视图的思考累计值 */
  reasoning: string;
  /** 待刷帧的思考增量 */
  reasoningPending: string;
  /** 此模型消息已封存的片段。仅用它们核对 assistant_complete 的整条快照。 */
  committed: TranscriptItem[];
  firstToolId?: string;
  /** 终稿到达后仍按动态时序展示。line_complete 时收成一条可复制的完整回复。 */
  final?: { parts: TranscriptItem[]; item: TranscriptItem };
  timer: ReturnType<typeof setTimeout> | null;
}

type AssistantField = 'text' | 'reasoning';

function assistantValue(snapshot: string | undefined, live: string): string {
  if (!snapshot?.trim()) return live;
  // 部分兼容端只回传本次尾段，或在取消时只回传前缀。保留已经收到的完整增量。
  const shorter = snapshot.trim();
  if (live.trim().length > shorter.length && (live.trimStart().startsWith(shorter) || live.trimEnd().endsWith(shorter))) return live;
  return snapshot;
}

/** 从整条快照中消费已封存的前缀。后端会 trim 文本、在 thinking 块间补换行。 */
function assistantTail(snapshot: string | undefined, committed: TranscriptItem[], field: AssistantField, live: string,
  corrections: Map<TranscriptItem, TranscriptItem>): string {
  if (!snapshot?.trim()) return live;
  const parts = committed.filter((item) => item[field]?.trim());
  const offsets: number[] = [];
  let cursor = 0;
  for (const item of parts) {
    const part = item[field]!;
    if (snapshot.startsWith(part, cursor)) {
      offsets.push(cursor);
      cursor += part.length;
      continue;
    }
    // 供应商快照可能补入片段内部漏发的字符。游标只向前，不跨过下一已知片段。
    let at = -1;
    for (const char of part.trim()) {
      const match = snapshot.indexOf(char, cursor);
      if (match < 0) { at = -1; break; }
      if (at < 0) at = match;
      cursor = match + char.length;
    }
    if (at < 0) {
      if (snapshot.trim() === live.trim()) return live;
      // 无法按顺序定位原有片段（如 AC → ABC）时，保住可对齐的实时尾部，
      // 其余快照只替换此字段的首个位置，不复制到工具之后。
      const keepTail = live && snapshot.endsWith(live) ? live : '';
      const corrected = keepTail ? snapshot.slice(0, -keepTail.length) : snapshot;
      for (const [index, entry] of parts.entries()) {
        corrections.set(entry, { ...(corrections.get(entry) ?? entry), [field]: index === 0 ? corrected : '' });
      }
      return keepTail;
    }
    offsets.push(at);
  }
  // 例如 A → 工具 → B 的快照 A!B，把漏掉的 ! 补给 A，B 仍在该工具之后。
  for (const [i, item] of parts.entries()) {
    const value = snapshot.slice(i === 0 ? 0 : offsets[i], offsets[i + 1] ?? cursor);
    if (value !== item[field]) corrections.set(item, { ...(corrections.get(item) ?? item), [field]: value });
  }
  return assistantValue(snapshot.slice(cursor), live);
}

function displayAssistantText(raw: string): string {
  return raw
    .replace(/<think\b[^>]*>[\s\S]*?<\/think\b[^>]*>/gi, '')
    .replace(/<\/?think\b[^>]*>/gi, '')
    .replace(/<th(?:i(?:n(?:k)?)?)?\s*$/i, '');
}

/** 当前行内按 wire ID 定位工具。旧事件无 ID 时，仅在仍在途的同名调用中按开始顺序匹配。 */
function findToolAnchor(view: SessionViewState, evt: BackendEvent): number {
  const id = evt.item?.tool_use_id || evt.tool_use_id;
  const name = evt.item?.tool_name || evt.tool_name;
  const input = evt.item?.tool_input ?? evt.tool_input;
  let fallback = -1;
  for (let i = view.liveTurnStartIndex ?? view.items.length; i < view.items.length; i++) {
    const item = view.items[i]!;
    if (item.role !== 'tool') continue;
    if (id && (item.tool_use_id === id || item.sourceToolId === id)) return i;
    if (fallback !== -1 || (name && item.tool_name !== name) || (id && item.sourceToolId !== '')) continue;
    const pending = view.pendingToolCalls.find((p) => p.tool_use_id === item.tool_use_id);
    if (!pending || (!name && view.pendingToolCalls.length !== 1)) continue;
    if (evt.type === 'tool_started' && !id && (pending.tool_input || !input || !Object.keys(input).length)) continue;
    fallback = i;
  }
  return fallback;
}

/**
 * WebSocket 会话状态接口
 *
 * 定义了 useWebSocketSession Hook 返回的所有状态和操作方法。
 * 会话级字段（staticItems/assistantBuffer/busy/modal 等）均指向
 * 当前活跃会话的视图；全局字段（tasks/modelOptions/connected 等）
 * 与具体会话无关。
 */
export interface WebSocketSessionState {
  // === 活跃会话视图（单会话语义，兼容既有组件）===
  staticItems: TranscriptItem[];
  /** 当前模型活动在 staticItems 中的起点；无活动或仅执行指令时为 null。 */
  liveTurnStartIndex: number | null;
  assistantBuffer: string;
  streamingReasoning: string;
  status: Record<string, unknown>;
  busy: boolean;
  /** Goal 完成验证中（等待验证器返回，无流式输出） */
  goalVerifying: boolean;
  /** Goal 首轮工作开始中（尚未验证） */
  goalStarting: boolean;
  modal: Record<string, unknown> | null;
  todoItems: TodoItemSnapshot[];
  /** 待发送队列（任务运行中提交的消息；活跃视图） */
  queue: QueuedInputItem[];
  /** 待发送队列操作：移除队列项或立即发送指定队列项 */
  sendQueueAction: (action: QueueAction, queueItemId: string) => void;
  pendingToolCalls: PendingToolCall[];
  /** reasoning 是否正在流式（大脑脉冲动画跟随） */
  reasoningStreaming: boolean;
  /** 模型请求重试进度（null = 未在重连；思考指示器据此显示"重连中...N/M"） */
  retryStatus: { attempt: number; max: number } | null;
  /** 上下文压缩进行中文案（null = 未在压缩；思考指示器据此切换文案） */
  compactionMessage: string | null;
  /** 非正常完成的轮次（绝对轮号）：思考块与工具流保持展开不自动折叠 */
  terminatedTurns: number[];
  /** 正在恢复的会话 ID（null 表示无恢复进行中，活跃视图） */
  restoringSessionId: string | null;
  /** 设置正在恢复的会话 ID */
  setRestoringSessionId: (id: string | null) => void;
  // === 全局状态 ===
  tasks: TaskSnapshot[];
  builtinCommands: string[];
  slashCommands: SlashCommandEntry[];
  mcpServers: McpServerSnapshot[];
  skills: SkillSnapshot[];
  plugins: PluginSnapshot[];
  rules: RuleSnapshot[];
  /** 钩子声明全量清单（web_resources，随目录联动；设置页钩子 Tab 数据源） */
  hookEntries: HookEntry[];
  /** 智能体与后台任务列表（web_agent_tasks，随会话隔离；右栏 Agents 区块数据源） */
  agentTasks: AgentTaskItem[];
  /** 文件树缓存：目录相对路径 → 子条目（'' 为根；懒加载，右栏 Files 区块数据源） */
  fileTree: Record<string, FileTreeNode[]>;
  /** 文件树正在加载的目录路径列表（行内加载态） */
  fileTreeLoadingPaths: string[];
  /** 会话内修改文件列表（web_session_files，随会话隔离；右栏会话文件区块数据源） */
  sessionFiles: SessionFileItem[];
  /** 会话文件拉取中（右栏会话文件区块加载态） */
  sessionFilesLoading: boolean;
  /** 内置浏览器状态（browser_state；右栏浏览器区块数据源） */
  browserState: BrowserState | null;
  /** 浏览器画面帧外部 store。高频帧不进入会话 Hook 的 React state。 */
  browserFrameStore: BrowserFrameStore;
  /** agent 是否正在操作浏览器（呼吸指示，工具启动后亮 5s） */
  browserOpActive: boolean;
  /** 浏览器启动中（openBrowserPreview 发出后到首个 open 状态间；启动指示器依据） */
  browserStarting: boolean;
  /** 元素拾取结果（seq 递增；null = 无新结果） */
  browserPick: { seq: number; pick: BrowserPickResult | null; error: string } | null;
  /** 全量轮次大纲（null = 无后端大纲，导航退化为本地已载入轮次） */
  turnOutline: TurnOutlineEntry[] | null;
  /** 已载入最小轮号（1-based；分页恢复的头部边界） */
  firstLoadedTurn: number;
  /** 历史轮次分页加载中（导航跳转/加载更早按钮防重标记） */
  loadingHistory: boolean;
  /** 转录整体替换信号（rewind/compact，Date.now()）；ChatArea 据此强制回底部 */
  transcriptReplaceTick: number;
  /** 加载更早的轮次分页（在途/已全载入时自动跳过） */
  requestHistory: () => void;
  /** 分叉当前会话（turns = 保留前 N 轮；后端完成后经 web_restore_completed 自动切换） */
  forkSession: (turns?: number) => void;
  /** @ 提及补全候选订阅：返回取消订阅函数。响应直通订阅方（PromptInput 本地持有缓存），
      不进入 hook 状态，避免每次补全响应触发整页重渲染 */
  subscribeFileMentions: (cb: (result: { requestId: string; query: string; candidates: FileMentionCandidate[] }) => void) => () => void;
  /** 拉取 @ 提及补全候选（web_request_file_mentions，绑定当前活跃会话工作区） */
  requestFileMentions: (query: string, requestId: string) => void;
  /** Git 状态快照（null = 未拉取；is_repo=false 前端隐藏区块） */
  gitStatus: GitStatusSnapshot | null;
  /** Git 状态加载中 */
  gitLoading: boolean;
  /** 执行过程事件（键 `${sessionId}|${toolUseId}`） */
  executionEvents: Record<string, ExecutionEvent[]>;
  /** 打开子智能体执行详情（命令与文件工具不走执行详情） */
  openExecutionTab: (toolUseId: string, title: string, toolName?: string) => void;
  requestExecutionEvents: (toolUseId: string) => void;
  /** 后台任务详情（task_id → 载荷；undefined=未拉取，null=任务不存在/非本会话） */
  taskOutputs: Record<string, TaskOutputPayload | null>;
  /** 打开后台任务输出卡片（独立任务视图，不复用文件预览） */
  openTaskOutput: (taskId: string, title: string) => void;
  /** 预览标签页列表（多文件同时打开；随会话隔离，切换会话/目录时清空） */
  previewTabs: PreviewTab[];
  /** 当前激活标签页键（null = 无激活 tab） */
  activePreviewKey: string | null;
  /** 当前激活标签页（无 tab 时为 null） */
  activePreviewTab: PreviewTab | null;
  /** 激活指定标签页 */
  activatePreviewTab: (key: string) => void;
  /** 关闭指定标签页（关闭激活 tab 时自动激活相邻 tab） */
  closePreviewTab: (key: string) => void;
  /** 关闭除指定 tab 外的全部标签页 */
  closeOtherPreviewTabs: (key: string) => void;
  /** 关闭全部标签页（含浏览器整体关闭；顶栏右端关闭按钮） */
  closeAllPreviewTabs: () => void;
  /** 原地切换指定 tab 的视图类型（content ↔ diff；目标视图 tab 已存在时直接激活它） */
  switchPreviewTabKind: (key: string, kind: 'content' | 'diff') => void;
  /** 关闭全部标签页 */
  closeFilePreview: () => void;
  modelOptions: Option[];
  ready: boolean;
  /** 首帧引导中：ready 后首个会话内容（web_restore_completed）尚未呈现 */
  bootstrapping: boolean;
  /** 新建会话等待中（newSession 发出后、restore_completed 到达前；聊天区局部加载反馈） */
  awaitingNewSession: boolean;
  /** 首次登录标识（后端 ready 事件携带，无 env_N 且无 working_directory 时为 true） */
  firstLogin: boolean;
  showThinking: boolean;
  swarmTeammates: SwarmTeammateSnapshot[];
  swarmNotifications: SwarmNotificationSnapshot[];
  bgAgentLabel: string | null;
  connected: boolean;
  /** 遮罩层连接错误（认证失败 / 后端不可达），连接后自动清空 */
  connectionError: WebConnectionError | null;
  /** 模型是否正在切换中 */
  modelSwitching: boolean;
  /** 设置模型切换状态 */
  setModelSwitching: (v: boolean) => void;
  // === 多会话管理 ===
  /** 会话列表（含 busy/phase/active/cwd 状态，供侧边栏按目录分组渲染） */
  sessions: { value: string; label: string; busy: boolean; phase: string; active: boolean; cwd: string; createdAt: number; turnCount: number; summary: string; title: string }[];
  /** 注册的工作区列表（默认目录恒在首位，web_workspaces 事件驱动） */
  workspaces: WebWorkspaceItem[];
  /** 当前资源快照所属的工作区目录（null 表示尚未收到） */
  resourcesCwd: string | null;
  /** 活跃会话所属工作区目录（无活跃会话时为 null） */
  activeWorkspaceCwd: string | null;
  /** 当前活跃会话 ID（null 表示尚未建立） */
  activeSessionId: string | null;
  /** 切换活跃会话：视图已就绪时纯本地切换；未恢复的会话自动请求恢复；cwd 为会话所属目录（恢复请求携带） */
  activateSession: (id: string, cwd?: string) => void;
  /** 新建会话（后端创建后自动切换为活跃）；cwd 指定目标工作区（缺省 = 默认工作区） */
  newSession: (cwd?: string) => void;
  /** 拉取工作区列表（web_request_workspaces） */
  requestWorkspaces: () => void;
  /** 注册新目录空间（web_add_workspace） */
  addWorkspace: (path: string) => void;
  /** 移除已注册目录空间（web_remove_workspace） */
  removeWorkspace: (path: string) => void;
  /** 拉取资源快照（web_request_resources，可指定会话/工作区；缺省 = 活跃会话） */
  requestResources: (sessionId?: string, cwd?: string) => void;
  /** 拉取文件树单层条目（web_request_file_tree；path 为工作区相对目录，缺省根；
   *  已有缓存且非 force 时跳过） */
  requestFileTree: (path?: string, force?: boolean) => void;
  /** 拉取 Git 状态快照（web_request_git_status） */
  requestGitStatus: () => void;
  /** 打开文件预览（web_read_file，内容视图；已打开同键 tab 时仅激活不重读） */
  openFilePreview: (path: string) => void;
  /** 在预览列打开计划文件（优先按 planPath 读取真实文件，缺失时合成 Markdown 预览） */
  openPlanPreview: (plan: string, planPath?: string) => void;
  /** 在预览卡片中打开/激活内置浏览器 Tab（未运行则启动） */
  openBrowserPreview: (options?: { activateNewestBrowserTab?: boolean }) => void;
  /** 打开文件 diff 预览（web_file_diff，相对 HEAD 的变更视图） */
  openFileDiff: (path: string) => void;
  /** 拉取智能体与后台任务（web_request_agent_tasks，随活跃会话） */
  requestAgentTasks: () => void;
  stopAgentTask: (taskId: string) => void;
  /** 读取 Markdown 内嵌媒体（相对文档目录解析） */
  readMedia: (path: string, docDir?: string) => Promise<{ mime: string; data: string } | null>;
  /** 查看智能体摘要（复用 /agent 指令，结果在预览面板展示）；label 为本地化标签文案 */
  viewAgentSummary: (id: string, label: string) => void;
  /** 拉取会话内修改文件列表（web_request_session_files，随活跃会话） */
  requestSessionFiles: () => void;
  /** 打开会话内修改文件预览（web_read_session_file；支持工作区外/非 Git 追踪的文件） */
  openSessionFile: (path: string) => void;
  /** 会话级内联选项（活跃视图） */
  inlineOptions: SelectRequestPayload | null;
  /** 设置活跃会话的内联选项（/rename 等前端本地弹出的选择框） */
  setInlineOptions: (payload: SelectRequestPayload | null) => void;
  // ---- agent 向导相关（全局）----
  /** agent 向导可选工具列表（来自 agent_wizard_init_response） */
  agentWizardTools: { name: string; description: string }[] | null;
  /** agent 向导可选模型列表（来自 agent_wizard_init_response，name 为 env_N.model_M 引用或 'inherit'） */
  agentWizardModels: AgentModelOption[] | null;
  /** LLM 生成的 agent 草稿（来自 agent_generate_response） */
  agentGenerated: { identifier: string; when_to_use: string; system_prompt: string } | null;
  /** agent 生成中标志 */
  agentGenerateLoading: boolean;
  /** agent 生成错误文本 */
  agentGenerateError: string | null;
  /** agent 向导提交结果（来自 agent_wizard_result） */
  agentWizardResult: { success: boolean; path?: string; errors?: Record<string, string>; error?: string } | null;
  /** 请求初始化 agent 向导：发 agent_wizard_init */
  sendAgentWizardInit: () => void;
  /** 请求 LLM 生成 agent 草稿：生成 request_id，发 agent_generate_request，置 loading */
  sendAgentGenerateRequest: (prompt: string, model: string) => void;
  /** 提交 agent 向导表单：发 agent_wizard_submit（项目级 cwd 指定目标工作区） */
  sendAgentWizardSubmit: (fields: Record<string, unknown>, scope: 'user' | 'project', cwd?: string) => void;
  /** 清空所有 agent 向导状态（关闭表单时调用） */
  clearAgentWizardState: () => void;
  // ---- agent 管理相关（设置表单 AgentsTab，全局）----
  /** 代理分组目录（来自 web_agents 推送） */
  agentCatalog: AgentCatalog | null;
  /** 代理目录拉取中 */
  agentCatalogLoading: boolean;
  /** 最近一次代理操作结果（来自 web_agent_op_result） */
  agentOpResult: { op: string; success: boolean; error?: string } | null;
  /** 拉取代理目录：发 web_request_agents */
  requestAgents: () => void;
  /** 更新代理配置（内置改 settings，用户级改 .md）：发 web_update_agent */
  updateAgent: (fields: Record<string, unknown>) => void;
  /** 删除用户创建的代理：发 web_delete_agent */
  deleteAgent: (fields: Record<string, unknown>) => void;
  /** 清除代理操作结果（UI 消费后调用） */
  clearAgentOpResult: () => void;
  /** 首次登录配置保存后清除 firstLogin 状态 */
  clearFirstLogin: () => void;
  deleteSessions: (sessionIds: string[], deleteAll?: boolean, cwd?: string) => void;
  clearModal: () => void;
  setBusyTrue: () => void;
  /** 立即标记 goal 首轮启动等待（发送 /goal 后、后端事件到达前） */
  setGoalStarting: (value: boolean) => void;
  /** 乐观提交用户文本：立即渲染 user 消息（后端回执按文本去重），杜绝消息被吞/卡住 */
  optimisticSubmit: (line: string, images?: ImageAttachment[]) => void;
  requestSelectCommand: (command: string) => void;
  setEffortValue: (value: string) => void;
  setModelValue: (value: string) => void;
  /** 发送请求（自动附带当前活跃会话 ID，无需调用方填写） */
  sendRequest: (payload: Record<string, unknown>) => void;
  // ---- Goal 状态栏相关（活跃视图）----
  /** goal_action 最近一次失败（GoalBar 行内显示；成功/新操作时清除） */
  goalActionError: { code: string; message: string } | null;
  /** 发送 GoalBar 操作（pause/resume/edit/clear）：CAS ref 从当前 goal 状态调用时读取 */
  sendGoalAction: (action: 'pause' | 'resume' | 'edit' | 'clear', objective?: string) => void;
  /** 清除 goal 操作错误（GoalBar 关闭错误提示时调用） */
  clearGoalActionError: () => void;
  /** 停止请求已发送、等待后端确认（按钮旋转动画），line_complete 后清除 */
  stopping: boolean;
  /** 发送停止请求（针对活跃会话，自动管理 stopping 状态与超时兜底） */
  sendStop: () => void;
  clearStaticItems: () => void;
  setOnSelectRequest: (fn: ((payload: SelectRequestPayload) => void) | null) => void;
  setOnCommandResult: (fn: ((text: string, type: string, requestId?: string) => void) | null) => void;
  /** 注册版本更新提醒回调（update_available 事件触发，参数为最新版本号） */
  setOnUpdateAvailable: (fn: ((latestVersion: string) => void) | null) => void;
  /** 注册 rewind 回填回调（session_rewind 事件触发，参数为被回退的 user 消息） */
  setOnRewindRestored: (fn: ((text: string, images: ImageAttachment[]) => void) | null) => void;
  /** 注册 toast 通知回调（toast 事件触发：监管判定 / 音效 / 系统级通知透传由 App 决策） */
  setOnToast: (fn: ((payload: ToastPayload) => void) | null) => void;
  /** 注册模型请求重试耗尽回调（web_retry_failed 事件触发：失败原因常驻 toast 展示） */
  setOnRetryFailed: (fn: ((message: string) => void) | null) => void;
}

/**
 * 创建空会话视图
 *
 * @param id - 会话 ID
 * @returns 初始会话视图
 */
function createSessionView(id: string, cwd: string = ''): SessionViewState {
  return {
    id,
    label: '',
    cwd,
    liveTurnStartIndex: null,
    busy: false,
    phase: 'idle',
    materialized: false,
    restoring: false,
    inMemory: true,
    items: [],
    assistantBuffer: '',
    streamingReasoning: '',
    pendingToolCalls: [],
    status: {},
    modal: null,
    todoItems: [],
    queue: [],
    inlineOptions: null,
    reasoningStreaming: false,
    stopping: false,
    retryStatus: null,
    compactionMessage: null,
    bgAgentLabel: null,
    lineRunning: false,
    goalVerifying: false,
    goalStarting: false,
    terminatedTurns: [],
    turnOutline: null,
    firstLoadedTurn: 1,
    loadingHistory: false,
    transcriptReplaceTick: 0,
  };
}

/**
 * 生成唯一请求 ID（agent generate 用）
 *
 * 优先使用 crypto.randomUUID，不可用时回退到时间戳+随机串兜底。
 */
function genRequestId(prefix: string): string {
  return (typeof crypto !== 'undefined' && 'randomUUID' in crypto)
    ? crypto.randomUUID()
    : `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

export function useWebSocketSession(url: string): WebSocketSessionState {
  // === 全局状态 ===
  const [status, setStatus] = useState<Record<string, unknown>>({});
  // status 的 ref 镜像：handleEvent 闭包内读取最新语言等字段（不随状态重建监听）
  const statusRef = useRef<Record<string, unknown>>({});
  useEffect(() => {
    statusRef.current = status;
  }, [status]);
  const [tasks, setTasks] = useState<TaskSnapshot[]>([]);
  // ready 是 GUI 内置名称，slash_commands 是当前工作区的完整动态条目。
  const [builtinCommands, setBuiltinCommands] = useState<string[]>([]);
  const [slashCommands, setSlashCommands] = useState<SlashCommandEntry[]>([]);
  const [mcpServers, setMcpServers] = useState<McpServerSnapshot[]>([]);
  const [skills, setSkills] = useState<SkillSnapshot[]>([]);
  const [plugins, setPlugins] = useState<PluginSnapshot[]>([]);
  const [rules, setRules] = useState<RuleSnapshot[]>([]);
  const [hookEntries, setHookEntries] = useState<HookEntry[]>([]);
  // === 右栏扩展：智能体与任务 / 文件树 / Git 状态 / 文件预览 ===
  const [agentTasks, setAgentTasks] = useState<AgentTaskItem[]>([]);
  const [fileTree, setFileTree] = useState<Record<string, FileTreeNode[]>>({});
  const [fileTreeLoadingPaths, setFileTreeLoadingPaths] = useState<string[]>([]);
  // 会话内修改文件列表（会话文件区块；随会话隔离，切会话清空后重拉）
  const [sessionFiles, setSessionFiles] = useState<SessionFileItem[]>([]);
  /** 会话文件拉取中（区块加载态） */
  const [sessionFilesLoading, setSessionFilesLoading] = useState(false);
  const mediaRequestsRef = useRef(new Map<string, (value: { mime: string; data: string } | null) => void>());
  // @ 提及补全：响应直通订阅方（PromptInput 持有缓存），不设状态避免整页重渲染
  const fileMentionListenersRef = useRef<Set<(r: { requestId: string; query: string; candidates: FileMentionCandidate[] }) => void>>(new Set());
  const subscribeFileMentions = useCallback((cb: (r: { requestId: string; query: string; candidates: FileMentionCandidate[] }) => void): (() => void) => {
    fileMentionListenersRef.current.add(cb);
    return () => { fileMentionListenersRef.current.delete(cb); };
  }, []);
  const [gitStatus, setGitStatus] = useState<GitStatusSnapshot | null>(null);
  const [gitLoading, setGitLoading] = useState(false);
  // === 内置浏览器（右栏浏览器区块数据源）===
  const [browserState, setBrowserState] = useState<BrowserState | null>(null);
  // 浏览器截图帧是高频数据。保持 store 身份稳定，让帧只通知
  // BrowserPreviewBody 这个叶子订阅者，不把整棵 App 树拖进同步重渲染。
  const browserFrameStoreRef = useRef<BrowserFrameStore | null>(null);
  if (browserFrameStoreRef.current === null) {
    browserFrameStoreRef.current = createBrowserFrameStore();
  }
  const browserFrameStore = browserFrameStoreRef.current;
  // 最新浏览器状态 ref：事件回调内做顶栏标签页对账/切换判定（不经渲染闭包）
  const browserStateRef = useRef<BrowserState | null>(null);
  browserStateRef.current = browserState;
  /** 元素拾取结果（选择器模式；seq 递增供消费方去重） */
  const [browserPick, setBrowserPick] = useState<{ seq: number; pick: BrowserPickResult | null; error: string } | null>(null);
  const browserPickSeqRef = useRef(0);
  /** agent 正在操作浏览器的呼吸指示（browser_* 工具启动后亮 5s） */
  const [browserOpActive, setBrowserOpActive] = useState(false);
  /** 浏览器启动中：openBrowserPreview 到首个 open 状态之间（预热后通常 <1s，冷启 2-5s） */
  const [browserStarting, setBrowserStarting] = useState(false);
  // 对账用同步读（reconcile 需要"启动中"判定占位页是否保留）
  const browserStartingRef = useRef(false);
  const browserStartingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearBrowserStarting = useCallback((): void => {
    if (browserStartingTimerRef.current) {
      clearTimeout(browserStartingTimerRef.current);
      browserStartingTimerRef.current = null;
    }
    browserStartingRef.current = false;
    setBrowserStarting(false);
  }, []);
  const browserOpTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const markBrowserOpActive = useCallback((): void => {
    setBrowserOpActive(true);
    if (browserOpTimerRef.current) clearTimeout(browserOpTimerRef.current);
    browserOpTimerRef.current = setTimeout(() => setBrowserOpActive(false), 5000);
  }, []);
  // 执行过程事件与后台任务输出：只服务右栏，不进入模型上下文
  const [executionEvents, setExecutionEvents] = useState<Record<string, ExecutionEvent[]>>({});
  const executionEventsRef = useRef<Record<string, ExecutionEvent[]>>({});
  const executionPublishFrameRef = useRef(0);
  const executionDirtyKeysRef = useRef<Set<string>>(new Set());
  const appendExecutionEvent = useCallback((sid: string | null | undefined, toolUseId: string | null | undefined, event: ExecutionEvent): void => {
    if (!sid || !toolUseId) return;
    const key = `${sid}|${toolUseId}`;
    const current = executionEventsRef.current[key] ?? [];
    // 直接在 ref 数组上合并，按动画帧批量发布，避免逐 token 复制整表。
    // 后到的完整开始参数只替换开始事件，绝不能清空已产生的过程。
    if (event.type === 'start') {
      const index = current.findIndex((item) => item.type === 'start');
      if (index >= 0) current[index] = event;
      else current.unshift(event);
    } else {
      const last = current[current.length - 1];
      // 连续思考/正文增量合并为一条，保留完整文本且减少条目数量
      if ((event.progress_type === 'thinking' || event.progress_type === 'text')
        && last?.type === 'progress'
        && last.progress_type === event.progress_type) {
        last.message = `${last.message ?? ''}${event.message ?? ''}`;
      } else {
        current.push(event);
      }
    }
    executionEventsRef.current[key] = current;
    executionDirtyKeysRef.current.add(key);
    if (executionPublishFrameRef.current) return;
    executionPublishFrameRef.current = requestAnimationFrame(() => {
      executionPublishFrameRef.current = 0;
      const next = { ...executionEventsRef.current };
      for (const dirtyKey of executionDirtyKeysRef.current) {
        next[dirtyKey] = [...(executionEventsRef.current[dirtyKey] ?? [])];
      }
      executionDirtyKeysRef.current.clear();
      setExecutionEvents(next);
    });
  }, []);
  // 预览标签页（多文件同时打开；随会话隔离，激活会话切换时统一清空）
  const [previewTabs, setPreviewTabs] = useState<PreviewTab[]>([]);
  const [activePreviewKey, setActivePreviewKey] = useState<string | null>(null);
  // 后台任务详情（task_id → 载荷；undefined=尚未拉取，null=任务不存在/非本会话）。
  // 与文件预览载荷分离：任务卡片是独立视图，不参与文件读取/高亮链路。
  const [taskOutputs, setTaskOutputs] = useState<Record<string, TaskOutputPayload | null>>({});
  // 最新激活键 ref：浏览器标签页对账（事件回调内）读取当前激活态
  const activePreviewKeyRef = useRef<string | null>(null);
  activePreviewKeyRef.current = activePreviewKey;
  const [modelOptions, setModelOptions] = useState<Option[]>([]);
  const [ready, setReady] = useState(false);
  /** 首帧引导中：ready 后首个会话内容（web_restore_completed）尚未呈现。
      期间用全屏遮罩覆盖，避免"连接→欢迎→恢复→欢迎"的时序翻转闪烁。 */
  const [bootstrapping, setBootstrapping] = useState(true);
  /** 新建会话等待中：newSession 发出后、后端 web_restore_completed 到达前，
      聊天区显示局部加载卡（跨目录首建需后端懒构建工作区 bundle，秒级耗时） */
  const [awaitingNewSession, setAwaitingNewSession] = useState(false);
  const [showThinking, setShowThinking] = useState(true);
  const [swarmTeammates, setSwarmTeammates] = useState<SwarmTeammateSnapshot[]>([]);
  const [swarmNotifications, setSwarmNotifications] = useState<SwarmNotificationSnapshot[]>([]);
  const [connected, setConnected] = useState(false);
  /** 遮罩层连接错误（认证失败 / 后端不可达），onopen 与探测到可达时清空 */
  const [connectionError, setConnectionError] = useState<WebConnectionError | null>(null);
  /** 共享在途探测：onerror/onclose 双触发只发一次请求，结果供双方消费 */
  const connectionProbeRef = useRef<Promise<WebConnectionError | null> | null>(null);
  /** 探测后端可达性并写入 connectionError；返回探测结果供重连决策使用 */
  const probeConnectionError = useCallback((): Promise<WebConnectionError | null> => {
    let probe = connectionProbeRef.current;
    if (!probe) {
      probe = probeBackendError();
      connectionProbeRef.current = probe;
      void probe.then((err) => setConnectionError(err));
      void probe.finally(() => { connectionProbeRef.current = null; });
    }
    return probe;
  }, []);
  /** 首次登录标识（后端 ready 事件携带，无 env_N 且无 working_directory 时为 true） */
  const [firstLogin, setFirstLogin] = useState(false);
  // 模型切换中（用于 Toolbar 显示加载动画）
  const [modelSwitching, setModelSwitching] = useState(false);

  // === 会话视图状态 ===
  const [sessionViews, setSessionViews] = useState<Record<string, SessionViewState>>({});
  const [sessionList, setSessionList] = useState<
    { value: string; label: string; busy: boolean; phase: string; active: boolean; cwd: string; createdAt: number; turnCount: number; summary: string; title: string }[]
  >([]);
  const sessionListRef = useRef(sessionList);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  // === 工作区（目录空间）状态 ===
  const [workspaces, setWorkspaces] = useState<WebWorkspaceItem[]>([]);
  const [resourcesCwd, setResourcesCwd] = useState<string | null>(null);
  // resourcesCwd 的 ref 镜像：事件处理器闭包内判断树/Git 快照归属工作区
  const resourcesCwdRef = useRef<string | null>(null);
  // 文件树正在加载的目录集合（ref 镜像，防同目录并发重复请求）
  const fileTreeLoadingRef = useRef<Set<string>>(new Set());
  // 预览标签页 ref 镜像：事件处理器（WS 闭包）与回调中同步读写，避免陈旧闭包
  const previewTabsRef = useRef<PreviewTab[]>([]);
  // 预览标签页状态统一应用入口：ref 镜像与 state 同步更新
  const applyPreviewTabs = useCallback((next: PreviewTab[]): void => {
    previewTabsRef.current = next;
    setPreviewTabs(next);
  }, []);
  // 待展示的智能体摘要请求（web_query request_id → {条目 id, 标签文案}）。
  // 用 Map 而非单槽：并发点击多个条目时先发的响应仍能路由回自己的标签页，
  // 不会落空进通用分支（原始输出被当 toast 弹出、标签页永久 loading）。
  const agentViewRef = useRef<Map<string, { id: string; label: string }>>(new Map());
  // 视图最新引用：事件处理器（WS 闭包）与回调中读取，避免陈旧闭包
  const viewsRef = useRef<Record<string, SessionViewState>>({});
  const activeSessionIdRef = useRef<string | null>(null);
  // 会话级流式缓冲（assistant_delta 分桶）
  const buffersRef = useRef<Record<string, StreamBuffer>>({});
  // line_complete 没有请求 ID。同会话所有已发送的 submit_line 各消费一次回执或拒绝。
  const submittedLinesRef = useRef<Record<string, number>>({});
  // 本端入队消息的 request_id → 队列项 id 映射：跨客户端移除时只扣减本端提交项
  const ownQueueRequestIdsRef = useRef<Record<string, Set<string>>>({});
  const ownQueueItemIdsRef = useRef<Record<string, Set<string>>>({});
  const showThinkingRef = useRef(true);
  // 会话级 stop 超时定时器（sendStop 15s 兜底，line_complete 时清理）
  const stopTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  // 行任务期间是否发生过错误（error / web_retry_failed）：收尾时判定终止轮
  const lineHadErrorRef = useRef<Record<string, boolean>>({});
  // 右栏统一刷新防抖定时器（工具链内连续变更工具只刷一次）
  const rightPanelRefreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 会话级恢复超时定时器（activateSession 10s 兜底，restore_completed 时清理）
  const restoreTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  // 新建会话等待超时定时器（newSession 10s 兜底，restore_completed 时清理）
  const awaitingNewTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // === agent 向导状态（全局）===
  const [agentWizardTools, setAgentWizardTools] = useState<{ name: string; description: string }[] | null>(null);
  const [agentWizardModels, setAgentWizardModels] = useState<AgentModelOption[] | null>(null);
  const [agentGenerated, setAgentGenerated] = useState<{ identifier: string; when_to_use: string; system_prompt: string } | null>(null);
  const [agentGenerateLoading, setAgentGenerateLoading] = useState(false);
  const [agentGenerateError, setAgentGenerateError] = useState<string | null>(null);
  const [agentWizardResult, setAgentWizardResult] = useState<{ success: boolean; path?: string; errors?: Record<string, string>; error?: string } | null>(null);
  // === agent 管理状态（设置表单 AgentsTab，全局）===
  const [agentCatalog, setAgentCatalog] = useState<AgentCatalog | null>(null);
  const [agentCatalogLoading, setAgentCatalogLoading] = useState(false);
  const [agentOpResult, setAgentOpResult] = useState<{ op: string; success: boolean; error?: string } | null>(null);
  // GoalBar 操作结果（失败行内显示；成功/新操作时清除）
  const [goalActionError, setGoalActionError] = useState<{ code: string; message: string } | null>(null);
  /** agent generate 请求 ID 的 ref：handleEvent 闭包中读取当前活跃 ID，避免过期响应覆盖新请求状态 */
  const agentGenerateRequestIdRef = useRef<string | null>(null);

  const wsRef = useRef<WebSocket | null>(null);

  // 回调 refs：App 注入，用于 select_request 和 command_result 事件
  const onSelectRequestRef = useRef<((payload: SelectRequestPayload) => void) | null>(null);
  const onCommandResultRef = useRef<((text: string, type: string, requestId?: string) => void) | null>(null);
  /** rewind 被回退的 user 消息回调（App 注册，回填输入框） */
  const onRewindRestoredRef = useRef<((text: string, images: ImageAttachment[]) => void) | null>(null);
  const onUpdateAvailableRef = useRef<((latestVersion: string) => void) | null>(null);
  /** toast 事件回调（App 注册：监管判定 + 音效 + 系统级通知透传） */
  const onToastRef = useRef<((payload: ToastPayload) => void) | null>(null);
  /** 模型请求重试耗尽回调（App 注册：失败原因以常驻 toast 展示） */
  const onRetryFailedRef = useRef<((message: string) => void) | null>(null);
  const suppressCommandResultCountRef = useRef(0);
  /** 新会话视图创建前的 goal 首轮等待标记 */
  const pendingGoalStartingRef = useRef(false);
  const suppressTranscriptRef = useRef(false);
  // 乐观渲染的用户消息（按会话记录最近一次待确认文本，用于回执去重）。
  // 前端提交普通文本时立即本地渲染该 user 消息，杜绝"用户消息被吞/卡住"偶发问题；
  // 后端回执 transcript_item 时按文本精确去重，避免重复渲染。
  const optimisticUserRef = useRef<Record<string, TranscriptItem | null>>({});

  const setOnSelectRequest = useCallback((fn: ((payload: SelectRequestPayload) => void) | null) => { onSelectRequestRef.current = fn; }, []);
  const setOnCommandResult = useCallback((fn: ((text: string, type: string) => void) | null) => { onCommandResultRef.current = fn; }, []);
  const setOnRewindRestored = useCallback((fn: ((text: string, images: ImageAttachment[]) => void) | null) => { onRewindRestoredRef.current = fn; }, []);
  const setOnUpdateAvailable = useCallback((fn: ((latestVersion: string) => void) | null) => { onUpdateAvailableRef.current = fn; }, []);
  const setOnToast = useCallback((fn: ((payload: ToastPayload) => void) | null) => { onToastRef.current = fn; }, []);
  const setOnRetryFailed = useCallback((fn: ((message: string) => void) | null) => { onRetryFailedRef.current = fn; }, []);

  /**
   * 同步视图状态到 state 与 ref（双写，事件处理器经 ref 读取最新值）
   *
   * @param sid - 会话 ID
   * @param patch - 视图字段补丁
   */
  const patchView = useCallback((sid: string, patch: Partial<SessionViewState>) => {
    const current = viewsRef.current[sid];
    if (!current) return;
    const next = { ...current, ...patch };
    viewsRef.current = { ...viewsRef.current, [sid]: next };
    setSessionViews(viewsRef.current);
  }, []);

  /**
   * 确保会话视图存在（未知会话 ID 惰性创建）
   *
   * @param sid - 会话 ID
   * @returns 会话视图（ref 中的最新值）
   */
  const ensureView = useCallback((sid: string): SessionViewState => {
    let view = viewsRef.current[sid];
    if (!view) {
      view = createSessionView(sid);
      if (pendingGoalStartingRef.current) view.goalStarting = true;
      viewsRef.current = { ...viewsRef.current, [sid]: view };
      setSessionViews(viewsRef.current);
    }
    return view;
  }, []);

  /**
   * 获取事件归属会话 ID（事件携带时用事件值，否则回退到活跃会话）
   *
   * @param evt - 后端事件
   * @returns 会话 ID
   */
  const routeSessionId = useCallback((evt: BackendEvent): string | null => {
    return evt.session_id ?? activeSessionIdRef.current;
  }, []);

  // === 流式缓冲（按会话分桶）===

  const getBuffer = useCallback((sid: string): StreamBuffer => {
    let buf = buffersRef.current[sid];
    if (!buf) {
      buf = { pending: '', raw: '', reasoning: '', reasoningPending: '', committed: [], timer: null };
      buffersRef.current[sid] = buf;
    }
    return buf;
  }, []);

  const flushAssistantDelta = useCallback((sid: string): void => {
    const buf = getBuffer(sid);
    if (!buf.pending && !buf.reasoningPending) return;
    const hasText = !!buf.pending;
    const hasReasoning = !!buf.reasoningPending;
    if (buf.pending) {
      buf.raw += buf.pending;
      buf.pending = '';
    }
    if (buf.reasoningPending) {
      buf.reasoning += buf.reasoningPending;
      buf.reasoningPending = '';
    }
    // 正文与思考同帧刷入：一次 patchView 承载两类增量，避免思考流
    // 逐 delta 触发整树重渲染
    patchView(sid, {
      ...(hasText ? { assistantBuffer: displayAssistantText(buf.raw) } : {}),
      ...(hasReasoning ? { streamingReasoning: buf.reasoning } : {}),
    });
  }, [getBuffer, patchView]);

  /** 整体替换和行结束会使该会话的定时刷新与前缀核对同时失效。 */
  const discardBuffer = useCallback((sid: string): void => {
    const buf = buffersRef.current[sid];
    if (buf?.timer != null) clearTimeout(buf.timer);
    delete buffersRef.current[sid];
  }, []);

  /** 封存一个按到达顺序连续的片段，包括尚未到刷帧阈值的 pending（正文与思考）。 */
  const commitAssistant = useCallback((sid: string, complete?: BackendEvent): void => {
    const view = viewsRef.current[sid];
    if (!view) return;
    const buf = getBuffer(sid);
    if (buf.timer != null) clearTimeout(buf.timer);
    buf.timer = null;
    const raw = stripToolCallLines(displayAssistantText(buf.raw + buf.pending));
    const snapshot = complete?.message ?? complete?.item?.text;
    const fullText = snapshot == null ? undefined : stripToolCallLines(snapshot);
    const fullReasoning = complete?.reasoning ?? complete?.item?.reasoning;
    const reasoningLive = buf.reasoning + buf.reasoningPending;
    const corrections = new Map<TranscriptItem, TranscriptItem>();
    let text = assistantTail(fullText, buf.committed, 'text', raw, corrections);
    let reasoning = assistantTail(fullReasoning, buf.committed, 'reasoning', reasoningLive, corrections);
    let items = view.items;
    if (corrections.size) {
      const applyCorrection = (item: TranscriptItem): TranscriptItem[] => {
        const next = corrections.get(item);
        return !next ? [item] : next.text.trim() || next.reasoning?.trim() ? [next] : [];
      };
      items = items.flatMap(applyCorrection);
      buf.committed = buf.committed.flatMap(applyCorrection);
    }
    if (complete?.tool_chain_follows && buf.firstToolId) {
      // 只有快照补发、且未在工具后观察到的前导内容，归回首个工具之前。
      const at = items.findIndex((i, n) => n >= (view.liveTurnStartIndex ?? 0) && i.role === 'tool' && i.tool_use_id === buf.firstToolId);
      if (at >= 0) {
        const after = new Set(items.slice(at + 1));
        const afterTool = buf.committed.filter((i) => after.has(i));
        const beforeText = !afterTool.some((i) => i.text) && !raw ? text : '';
        const beforeReasoning = !afterTool.some((i) => i.reasoning) && !reasoningLive ? reasoning : '';
        if (beforeText || beforeReasoning) {
          const previous = items[at - 1];
          items = items.slice();
          if (previous && buf.committed.includes(previous)) {
            items[at - 1] = { ...previous, text: previous.text + beforeText, reasoning: (previous.reasoning ?? '') + beforeReasoning || undefined };
          } else {
            items.splice(at, 0, { role: 'assistant', text: beforeText, reasoning: beforeReasoning || undefined });
          }
          if (beforeText) text = '';
          if (beforeReasoning) reasoning = '';
        }
      }
    }
    if (text.trim() || reasoning.trim()) {
      const item: TranscriptItem = { role: 'assistant', text, ...(reasoning.trim() ? { reasoning } : {}) };
      items = [...items, item];
      buf.committed.push(item);
    }
    if (complete) {
      const parts = buf.committed;
      buf.final = undefined;
      if (parts.length > 1 && complete.tool_chain_follows !== true) {
        const joined = parts.map((part) => part.text).join('');
        const thoughts = parts.map((part) => part.reasoning).filter(Boolean).join('\n\n');
        buf.final = { parts, item: { role: 'assistant', text: assistantValue(fullText, joined),
          reasoning: assistantValue(fullReasoning, thoughts) || undefined } };
      }
      buf.committed = [];
      buf.firstToolId = undefined;
    }
    buf.raw = buf.pending = buf.reasoning = buf.reasoningPending = '';
    if (items !== view.items || view.assistantBuffer || view.streamingReasoning || view.reasoningStreaming) {
      patchView(sid, { items, assistantBuffer: '', streamingReasoning: '', reasoningStreaming: false });
    }
  }, [getBuffer, patchView]);

  /** 重放/撤销替换整个转录时作废的是该会话的动态后缀，busy 仍由行/查询回执收尾。 */
  const replaceTranscript = useCallback((sid: string, items: TranscriptItem[]): void => {
    discardBuffer(sid);
    optimisticUserRef.current[sid] = null;
    lineHadErrorRef.current[sid] = false;
    patchView(sid, {
      items, liveTurnStartIndex: null, assistantBuffer: '', streamingReasoning: '', reasoningStreaming: false,
      pendingToolCalls: [], turnOutline: null, firstLoadedTurn: 1, loadingHistory: false,
      retryStatus: null, compactionMessage: null, bgAgentLabel: null,
      terminatedTurns: [],
      transcriptReplaceTick: (viewsRef.current[sid]?.transcriptReplaceTick ?? 0) + 1,
    });
  }, [discardBuffer, patchView]);

  /**
   * 将当前活动轮记为终止轮（过程块保持展开）
   *
   * @param sid - 会话 ID
   */
  const markLiveTurnTerminated = useCallback((sid: string): void => {
    const current = viewsRef.current[sid];
    if (!current || current.liveTurnStartIndex === null || current.liveTurnStartIndex >= current.items.length) return;
    const start = current.liveTurnStartIndex;
    let ordinal = 0;
    for (let i = 1; i <= start && i < current.items.length; i++) {
      if (current.items[i]!.role === 'user') ordinal += 1;
    }
    const turnNumber = (current.firstLoadedTurn ?? 1) + ordinal;
    if (!current.terminatedTurns.includes(turnNumber)) {
      patchView(sid, { terminatedTurns: [...current.terminatedTurns, turnNumber] });
    }
  }, [patchView]);

  /**
   * 行任务收尾
   *
   * @param sid - 会话 ID
   * @param terminated - 非正常完成（断线释放等）：与用户停止/行内错误一样
   *   记入终止轮，过程块保持展开不自动折叠
   */
  const finishLine = useCallback((sid: string, terminated = false): void => {
    const view = viewsRef.current[sid]!;
    // 只有 assistant_complete 确认模型步。取消或模型错误会直接发 line_complete。
    const buf = buffersRef.current[sid];
    const partial = new Set(buf?.committed);
    let items = partial.size ? view.items.filter((item) => !partial.has(item)) : view.items;
    const final = buf?.final;
    if (final) {
      const parts = new Set(final.parts);
      const last = final.parts[final.parts.length - 1];
      items = items.flatMap((item) => item === last ? [final.item] : parts.has(item) ? [] : [item]);
    }
    discardBuffer(sid);
    delete optimisticUserRef.current[sid];
    delete submittedLinesRef.current[sid];
    delete ownQueueRequestIdsRef.current[sid];
    delete ownQueueItemIdsRef.current[sid];
    const stopTimer = stopTimersRef.current[sid];
    if (stopTimer != null) clearTimeout(stopTimer);
    delete stopTimersRef.current[sid];
    // 终止轮标记（绝对轮号）：轮以 user 消息开轮（转录首项也开轮），
    // 轮序号 = liveTurnStartIndex 之前的 user 计数（不含下标 0 的开轮项）
    const stopped = terminated || view.stopping || lineHadErrorRef.current[sid] === true;
    lineHadErrorRef.current[sid] = false;
    let terminatedTurns = view.terminatedTurns;
    // 仅当本行确实产生了转录项才归属到轮次：自动续行尚未输出即失败时
    // liveTurnStartIndex 指向历史末尾，不得把上一已完成轮误标为终止轮
    if (stopped && view.liveTurnStartIndex !== null && view.liveTurnStartIndex < view.items.length) {
      const start = view.liveTurnStartIndex;
      // 轮序号 = [1, start] 范围内的 user 计数（user 项在 i>0 处开新轮，
      // 首项开轮 0；start 恰为本轮 user 时计入自身）。后台续轮无新 user，
      // start 落在上一轮内容之后，归入最后一个 user 的轮次
      let ordinal = 0;
      for (let i = 1; i <= start && i < view.items.length; i++) {
        if (view.items[i]!.role === 'user') ordinal += 1;
      }
      const turnNumber = (view.firstLoadedTurn ?? 1) + ordinal;
      if (!terminatedTurns.includes(turnNumber)) {
        terminatedTurns = [...terminatedTurns, turnNumber];
      }
    }
    patchView(sid, { items, assistantBuffer: '', streamingReasoning: '', reasoningStreaming: false,
      pendingToolCalls: [], busy: false, liveTurnStartIndex: null, stopping: false,
      retryStatus: null, compactionMessage: null, bgAgentLabel: null, lineRunning: false,
      ...(terminatedTurns !== view.terminatedTurns ? { terminatedTurns } : {}) });
  }, [discardBuffer, patchView]);

  /**
   * 模型请求从头重试：丢弃本次尝试的在途流片段
   *
   * 清空流式缓冲（正文/思考/已封存片段）、移除在途工具锚与其过程侧车，
   * 重试请求按完整输出重新展示，避免重发内容重复出现。
   *
   * @param sid - 会话 ID
   */
  const resetAssistantStream = useCallback((sid: string): void => {
    const view = viewsRef.current[sid];
    if (!view) return;
    const buf = buffersRef.current[sid];
    const committed = new Set(buf?.committed ?? []);
    const pendingIds = new Set(view.pendingToolCalls.map((call) => call.tool_use_id));
    let items = view.items;
    if (committed.size || pendingIds.size) {
      items = items.filter((item) => {
        if (committed.has(item)) return false;
        if (item.role === 'tool' && item.tool_use_id && pendingIds.has(item.tool_use_id)) return false;
        return true;
      });
    }
    discardBuffer(sid);
    // 在途工具的执行过程侧车一并清空，由重试尝试重新累积
    if (pendingIds.size) {
      const events = { ...executionEventsRef.current };
      let changed = false;
      for (const toolUseId of pendingIds) {
        const key = `${sid}|${toolUseId}`;
        if (events[key] !== undefined) {
          delete events[key];
          changed = true;
        }
      }
      if (changed) {
        executionEventsRef.current = events;
        setExecutionEvents(events);
      }
    }
    patchView(sid, {
      items,
      assistantBuffer: '',
      streamingReasoning: '',
      reasoningStreaming: false,
      pendingToolCalls: [],
    });
  }, [discardBuffer, patchView]);

  /** 向指定会话追加转录项 */
  const pushStatic = useCallback((sid: string, item: TranscriptItem): void => {
    const view = viewsRef.current[sid];
    if (!view) return;
    patchView(sid, { items: [...view.items, item] });
  }, [patchView]);

  // resourcesCwd ref 镜像 + 工作区切换失效：文件树与 Git 快照按目录归属，
  // 切换工作区（web_resources 的 cwd 变化）时清空缓存与加载态
  useEffect(() => {
    resourcesCwdRef.current = resourcesCwd;
    setFileTree({});
    setFileTreeLoadingPaths([]);
    setGitStatus(null);
    setGitLoading(false);
    fileTreeLoadingRef.current.clear();
  }, [resourcesCwd]);

  const pushLiveUser = useCallback((sid: string, item: TranscriptItem): void => {
    const view = ensureView(sid);
    // 新行开始：清除上一行遗留的错误标记（旁路错误不污染下一行的终止判定）
    lineHadErrorRef.current[sid] = false;
    // 后端在 user 回执之后才推送本行的列表计数。记录当时的旧计数，
    // 后续恢复用绝对轮号匹配（cron 的可见摘要与引擎里的原始 user 文本不同）。
    const listed = sessionListRef.current.find((entry) => entry.value === sid);
    const liveUserTurn = view.materialized
      ? view.firstLoadedTurn + view.items.filter((entry) => entry.role === 'user').length
      : listed ? listed.turnCount + 1 : undefined;
    patchView(sid, { items: [...view.items, item], liveTurnStartIndex: view.items.length, liveUserTurn, busy: 'line' });
  }, [ensureView, patchView]);

  /** 发送原始请求（不注入 session_id，供内部使用） */
  const sendRaw = useCallback((payload: Record<string, unknown>): void => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify(payload));
  }, []);

  /** 发送请求（自动附带当前活跃会话 ID） */
  const sendRequest = useCallback((payload: Record<string, unknown>): void => {
    // 显式 session_id 支持：侧边栏操作目标会话可能不是活跃会话
    // （如跨目录重命名），此时必须以目标会话 ID 路由到后端正确的工作区
    const sid = (payload.session_id as string | undefined) ?? activeSessionIdRef.current;
    if (sid && payload.type === 'submit_line' && typeof payload.delivery === 'string') {
      // 入队提交附带本端 request_id：队列快照据此标记本端队列项
      const requestId = typeof payload.request_id === 'string' ? payload.request_id : genRequestId('queue');
      payload.request_id = requestId;
      const ids = ownQueueRequestIdsRef.current[sid] ?? new Set<string>();
      ids.add(requestId);
      ownQueueRequestIdsRef.current[sid] = ids;
    }
    if (sid && payload.type === 'submit_line' && payload.delivery === 'now'
      && viewsRef.current[sid]?.busy) {
      // 立即发送会中断当前回合：标记为终止轮，过程块保持展开
      lineHadErrorRef.current[sid] = true;
    }
    if (sid && (payload.type === 'submit_line' || (payload.type === 'apply_select_command' && !viewsRef.current[sid]?.busy))
      && wsRef.current?.readyState === WebSocket.OPEN) {
      submittedLinesRef.current[sid] = (submittedLinesRef.current[sid] ?? 0) + 1;
    }
    if (sid && viewsRef.current[sid]?.busy === 'dispatching') {
      // 只有紧随 setBusyTrue 的请求占用输入。右栏查询和 rename 等旁路不改变所有者。
      if (payload.type === 'submit_line') patchView(sid, { busy: 'line' });
      if (payload.type === 'web_query' && typeof payload.request_id === 'string') {
        patchView(sid, { busy: { queryId: payload.request_id } });
      }
    }
    sendRaw(sid ? { ...payload, session_id: sid } : payload);
  }, [sendRaw, patchView]);

  /**
   * 停止请求（针对活跃会话）：按钮进入旋转动画，直到后端确认（line_complete）清除；
   * 15s 超时兜底（后端异常挂起时避免按钮永久旋转）
   */
  const sendStop = useCallback((): void => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    patchView(sid, { stopping: true });
    sendRequest({ type: 'stop' });
    // 15s 超时兜底（后端异常挂起时避免按钮永久旋转）；重复 stop 先清旧定时器
    const prev = stopTimersRef.current[sid];
    if (prev) clearTimeout(prev);
    stopTimersRef.current[sid] = setTimeout(() => {
      delete stopTimersRef.current[sid];
      patchView(sid, { stopping: false });
    }, 15000);
  }, [patchView, sendRequest]);

  const setBusyTrue = useCallback((): void => {
    const sid = activeSessionIdRef.current;
    if (sid && !viewsRef.current[sid]?.busy) patchView(sid, { busy: 'dispatching' });
  }, [patchView]);

  const setGoalStarting = useCallback((value: boolean): void => {
    pendingGoalStartingRef.current = value;
    const sid = activeSessionIdRef.current;
    if (sid) patchView(sid, { goalStarting: value, goalVerifying: false });
  }, [patchView]);

  /**
   * 乐观提交用户文本：立即在活跃会话中渲染一条 user 消息。
   *
   * 后端会先回执 user transcript_item 再进入流式，正常路径下本方法仅承担
   * "即时展示"角色；一旦回执在偶发竞态/丢包中丢失，该本地项仍保留，
   * 保证用户消息绝不"被吞"或导致界面卡住。回执到达时按文本去重（见
   * transcript_item 处理器），不会出现重复。仅处理文本通道的真实用户消息
   * （含以 / 开头的非命令文本，如未命中命令注册表的中文输入）。
   *
   * @param line - 用户输入的原始文本
   */
  const optimisticSubmit = useCallback((line: string, images: ImageAttachment[] = []): void => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    const trimmed = line.trim();
    // 文本通道的真实用户消息一律乐观渲染（含以 / 开头的非命令文本）；
    // 命令由通道 1 分发（web_query/apply_select_command），不会走到这里
    if (!trimmed && !images.length) return;
    const item: TranscriptItem = { role: 'user', text: trimmed, images };
    optimisticUserRef.current[sid] = item;
    pushLiveUser(sid, item);
  }, [pushLiveUser]);

  const clearStaticItems = useCallback((): void => {
    const sid = activeSessionIdRef.current;
    if (sid) replaceTranscript(sid, []);
  }, [replaceTranscript]);

  const deleteSessions = useCallback((
    sessionIds: string[],
    deleteAll: boolean = false,
    cwd?: string,
  ): void => {
    // 立即从本地状态中移除（视图与列表），后端推送 web_sessions 兜底同步
    const removed = deleteAll
      ? Object.keys(viewsRef.current)
      : sessionIds.filter((sid) => viewsRef.current[sid]);
    if (removed.length > 0) {
      const next = { ...viewsRef.current };
      for (const sid of removed) {
        delete next[sid];
        discardBuffer(sid);
        delete submittedLinesRef.current[sid];
        delete optimisticUserRef.current[sid]; // 同步清理乐观待确认标记
        const stopTimer = stopTimersRef.current[sid];
        if (stopTimer) {
          clearTimeout(stopTimer);
          delete stopTimersRef.current[sid];
        }
        const restoreTimer = restoreTimersRef.current[sid];
        if (restoreTimer) {
          clearTimeout(restoreTimer);
          delete restoreTimersRef.current[sid];
        }
      }
      viewsRef.current = next;
      setSessionViews(next);
    }
    if (deleteAll) {
      // delete_all 限定在指定目录（多目录空间下互不影响）：仅清该目录的本地列表
      setSessionList((prev) => (cwd ? prev.filter((s) => s.cwd !== cwd) : []));
    } else {
      setSessionList((prev) => prev.filter((s) => !sessionIds.includes(s.value)));
    }

    // 发送删除请求到后端（携带目录限定 delete_all 范围）
    sendRaw({
      type: 'web_delete_sessions',
      session_ids: sessionIds,
      delete_all: deleteAll,
      ...(cwd ? { cwd } : {}),
    });
  }, [sendRaw, discardBuffer]);

  const clearModal = useCallback((): void => {
    const sid = activeSessionIdRef.current;
    if (sid) patchView(sid, { modal: null });
  }, [patchView]);

  const requestSelectCommand = useCallback((command: string): void => {
    sendRequest({ type: 'select_command', command });
  }, [sendRequest]);

  const setEffortValue = useCallback((value: string): void => {
    sendRequest({ type: 'apply_select_command', command: 'effort', value });
  }, [sendRequest]);

  const setModelValue = useCallback((value: string): void => {
    sendRequest({ type: 'apply_select_command', command: 'model', value });
  }, [sendRequest]);

  /**
   * 期望激活的会话 ID：发出恢复/新建请求时记录，restore_completed 到达时
   * 若匹配则切换活跃会话。`'__new__'` 表示等待新建会话的 restore_completed。
   * 用户在恢复期间手动切换会话会覆盖此值，保证"以用户最后操作为准"。
   */
  const pendingActivateRef = useRef<string | null>(null);

  /** 切换活跃会话：视图已就绪时纯本地切换；未恢复或已被后端淘汰的会话自动请求恢复 */
  const activateSession = useCallback((id: string, cwd?: string) => {
    const view = viewsRef.current[id];
    if (!view || !view.materialized || !view.inMemory) {
      // 视图未就绪或后端已淘汰运行时（in_memory=false）：
      // 必须重新恢复，否则提交请求会因后端无此会话而静默丢弃
      pendingActivateRef.current = id;
      activeSessionIdRef.current = id;
      setActiveSessionId(id);
      if (cwd) patchView(id, { cwd });
      // 视图可能尚未存在（如页面刷新后首次点击该会话），先 ensureView
      // 再置 restoring，避免 patchView 对缺失 sid 静默丢弃导致恢复加载态
      // 不生效、欢迎屏短暂闪烁（对齐 web_restore_started 处理器的做法）
      ensureView(id);
      patchView(id, { restoring: true });
      sendRaw({ type: 'web_restore_session', session_id: id, ...(cwd ? { cwd } : {}) });
      // 恢复响应兜底：restore_completed 丢失/后端异常时 10s 后清除加载态，
      // 避免"正在恢复"动画永久挂起导致无法进入其他会话
      const prev = restoreTimersRef.current[id];
      if (prev) clearTimeout(prev);
      restoreTimersRef.current[id] = setTimeout(() => {
        delete restoreTimersRef.current[id];
        patchView(id, { restoring: false });
      }, 10000);
    } else {
      // 视图已就绪：纯本地切换，无待激活目标
      pendingActivateRef.current = null;
      activeSessionIdRef.current = id;
      setActiveSessionId(id);
      if (cwd) patchView(id, { cwd });
      const prev = restoreTimersRef.current[id];
      if (prev) {
        clearTimeout(prev);
        delete restoreTimersRef.current[id];
      }
      // 右栏资源联动由 activeSessionId 变化的统一刷新 effect 承担
      // （覆盖资源 / Git / 文件树根 / 智能体任务），此处不再单独发请求
    }
  }, [patchView, ensureView, sendRaw]);

  /** 新建会话：后端创建后通过 web_restore_completed 自动切换为活跃；cwd 指定目标工作区。
   *  发出请求即进入等待态（聊天区局部加载卡即时反馈），restore_completed 到达或
   *  10s 超时兜底清除——跨目录首建时后端懒构建工作区 bundle 耗秒级，不能无反馈 */
  const newSession = useCallback((cwd?: string) => {
    pendingActivateRef.current = '__new__';
    setAwaitingNewSession(true);
    if (awaitingNewTimerRef.current) clearTimeout(awaitingNewTimerRef.current);
    awaitingNewTimerRef.current = setTimeout(() => {
      awaitingNewTimerRef.current = null;
      setAwaitingNewSession(false);
    }, 10000);
    sendRaw({ type: 'web_new_session', ...(cwd ? { cwd } : {}) });
  }, [sendRaw]);

  /** 拉取工作区列表 */
  const requestWorkspaces = useCallback((): void => {
    sendRaw({ type: 'web_request_workspaces' });
  }, [sendRaw]);

  /** 注册新目录空间（后端校验并推送 web_workspaces + web_sessions） */
  const addWorkspace = useCallback((path: string): void => {
    sendRaw({ type: 'web_add_workspace', path });
  }, [sendRaw]);

  /** 移除已注册目录空间（默认目录不可移除） */
  const removeWorkspace = useCallback((path: string): void => {
    sendRaw({ type: 'web_remove_workspace', path });
  }, [sendRaw]);

  /** 拉取资源快照（缺省 = 活跃会话所在工作区） */
  const requestResources = useCallback((sessionId?: string, cwd?: string): void => {
    sendRaw({
      type: 'web_request_resources',
      ...(sessionId ? { session_id: sessionId } : {}),
      ...(cwd ? { cwd } : {}),
    });
  }, [sendRaw]);

  /** 拉取文件树单层条目（path 为工作区相对目录，'' 为根；同目录加载中去重复请求。
   *  请求显式绑定当前活跃会话，后端按 session_id 路由到目标工作区，避免本地切会话后
   *  仍按后端旧活跃会话取到上一个目录的目录树 */
  const requestFileTree = useCallback((path?: string, force?: boolean): void => {
    const dir = path ?? '';
    if (!force && fileTreeLoadingRef.current.has(dir)) return;
    fileTreeLoadingRef.current.add(dir);
    setFileTreeLoadingPaths((prev) => (prev.includes(dir) ? prev : [...prev, dir]));
    sendRaw({
      type: 'web_request_file_tree',
      ...(dir ? { path: dir } : {}),
      session_id: activeSessionIdRef.current ?? undefined,
    });
  }, [sendRaw]);

  /** 拉取 Git 状态快照（显式绑定当前活跃会话，同文件树） */
  const requestGitStatus = useCallback((): void => {
    setGitLoading(true);
    sendRaw({ type: 'web_request_git_status', session_id: activeSessionIdRef.current ?? undefined });
  }, [sendRaw]);

  /** 拉取 @ 提及补全候选（requestId 由调用方生成，响应原样回显用于丢弃过期结果） */
  const requestFileMentions = useCallback((query: string, requestId: string): void => {
    sendRaw({
      type: 'web_request_file_mentions',
      query,
      request_id: requestId,
      session_id: activeSessionIdRef.current ?? undefined,
    });
  }, [sendRaw]);

  /**
   * 打开（或激活）一个预览标签页
   *
   * 同键（kind|path）tab 已存在时仅激活不重读；新 tab 追加到末尾并
   * 发起读取。requests 统一绑定当前活跃会话，避免本地切会话后读到
   * 上一个会话目录的文件。path 在此统一规整（\ → /），请求原串即
   * tab 键与响应关联键。
   *
   * @param rawPath - 文件路径（工作区内相对路径或绝对路径）
   * @param kind - 视图类型：'content' 内容 | 'diff' 变更
   * @param messageType - 覆盖请求消息类型（默认按 kind 映射；会话文件走
   *   web_read_session_file 以保留 file_deleted 等结构化错误码）
   */
  const openPreviewTab = useCallback((rawPath: string, kind: 'content' | 'diff', messageType?: 'web_read_file' | 'web_read_session_file'): void => {
    const path = rawPath.replace(/\\/g, '/');
    if (!path) return;
    // diff 预检：工作区外的绝对路径取不到 git diff（后端拒绝），直接按内容
    // 视图打开，避免 tab 里出现"路径无效或超出工作区范围"的错误
    let effectiveKind = kind;
    if (kind === 'diff' && (path.startsWith('/') || /^[a-z]:[/]/i.test(path))) {
      const cwd = (activeSessionIdRef.current
        ? viewsRef.current[activeSessionIdRef.current]?.cwd
        : null)?.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
      if (!cwd || !path.toLowerCase().startsWith(`${cwd}/`)) {
        effectiveKind = 'content';
      }
    }
    const key = `${effectiveKind}|${path}`;
    const tabs = previewTabsRef.current;
    if (tabs.some((tb) => tb.key === key)) {
      // 已打开：仅激活（内容保持首次读取的快照，不重复请求）
      setActivePreviewKey(key);
      return;
    }
    applyPreviewTabs([...tabs, { key, path, kind: effectiveKind, payload: null, loading: true }]);
    setActivePreviewKey(key);
    const type = messageType ?? (effectiveKind === 'diff' ? 'web_file_diff' : 'web_read_file');
    sendRaw({ type, path, session_id: activeSessionIdRef.current ?? undefined });
  }, [sendRaw, applyPreviewTabs]);

  /** 打开文件预览（内容视图；工作区内相对路径或任意绝对路径均可） */
  const openFilePreview = useCallback((path: string): void => {
    openPreviewTab(path, 'content');
  }, [openPreviewTab]);

  /** 打开文件 diff 预览（相对 HEAD 的变更视图） */
  const openFileDiff = useCallback((path: string): void => {
    openPreviewTab(path, 'diff');
  }, [openPreviewTab]);

  /**
   * 在预览列打开计划文件（计划审批卡片"打开"按钮）
   *
   * planPath 存在时按真实文件读取（计划文件绝对路径）；缺失时退化为
   * 合成预览 tab（Markdown 载荷直接注入），保证按钮始终可用。
   */
  const openPlanPreview = useCallback((plan: string, planPath?: string): void => {
    if (planPath) {
      openPreviewTab(planPath, 'content');
      return;
    }
    // 合成 tab 键沿用 content| 前缀，避免与真实路径 tab 键冲突
    const key = 'content|plan-preview';
    const payload: FileContentPayload = {
      path: 'plan.md', kind: 'markdown', content: plan, binary: false,
    };
    const tabs = previewTabsRef.current;
    if (tabs.some((tb) => tb.key === key)) {
      applyPreviewTabs(tabs.map((tb) => (tb.key === key ? { ...tb, payload, loading: false } : tb)));
    } else {
      applyPreviewTabs([...tabs, {
        key, path: 'plan.md', kind: 'content', payload, loading: false, synthetic: true,
      }]);
    }
    setActivePreviewKey(key);
  }, [openPreviewTab, applyPreviewTabs]);

  /** 零 tab 时的占位标签页键（用户打开浏览器但后端尚无 tab：显示引导层） */
  const BROWSER_PLACEHOLDER_KEY = browserPreviewPlaceholderKey;
  // 「+ 输入网址」流程：新 tab 落地后自动激活它（显式用户动作，不算抢前台）
  const activateNewestBrowserTabRef = useRef(false);
  // 新建并激活的基准键：发起请求时切到的标签页键。新 tab 落地时若用户已手动
  // 切到其他标签页（activeKey 不再等于基准键），只后台挂载不抢焦点——
  // 防止后端抓帧阻塞导致 tab 状态迟到时把用户从本地文件等标签页拽回浏览器
  const activateNewestBaseKeyRef = useRef<string | null>(null);
  // 打开浏览器后的首个状态作为已知基线：桌面宿主 tab 可跨连接/跨会话存活，
  // 前端处于 open=false 时并不知道这些旧 tab；若把它们当"新建落地"会抢先
  // 激活旧 tab 并消耗 activateNewest。首个 open 状态只记基线，之后的新 tab 才激活
  const activateNewestBaselinePendingRef = useRef(false);
  // 在途关闭的浏览器 tab：本地已移除顶栏标签页、后端状态尚未回推的窗口内，
  // 对账跳过后端列表里的这些 id（否则会被"补回缺失标签页"重新添加）
  const closingBrowserTabsRef = useRef<Set<string>>(new Set());
  // + 新建基准快照：置位时刻已知的后端 tab id（对账只认集合之外的新 tab，
  // 防止 open 状态回推提前消费标记、焦点不迁移）
  const knownBrowserTabIdsRef = useRef<Set<string>>(new Set());
  // 新建激活等待超时：tab 创建失败/请求异常时不让标记长期滞留，避免之后
  // 无关的新 tab 落地被误当作本次新建而抢焦点
  const activateNewestTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearActivateNewest = useCallback((): void => {
    activateNewestBrowserTabRef.current = false;
    activateNewestBaseKeyRef.current = null;
    activateNewestBaselinePendingRef.current = false;
    knownBrowserTabIdsRef.current = new Set();
    if (activateNewestTimerRef.current !== null) {
      clearTimeout(activateNewestTimerRef.current);
      activateNewestTimerRef.current = null;
    }
  }, []);

  /**
   * 顶栏标签页对账：后端 tab 列表 → 预览卡片顶栏的浏览器标签页。
   *
   * 每个后端 tab 对应一个顶栏标签页（`browser|<id>`）。对账规则与边界见
   * lib/browserPreviewTabs.reconcileBrowserPreviewTabs（纯函数，可单测）。
   */
  const syncBrowserPreviewTabs = useCallback((state: BrowserState | null): void => {
    const activeKey = activePreviewKeyRef.current;
    if (activateNewestBrowserTabRef.current && activateNewestBaselinePendingRef.current && state?.open) {
      // 首个 open 状态里的 tab 均为发起新建前就存在的旧 tab：记为已知基线
      activateNewestBaselinePendingRef.current = false;
      knownBrowserTabIdsRef.current = new Set(state.tabs.map((tb) => tb.id));
    }
    const result = reconcileBrowserPreviewTabs({
      tabs: previewTabsRef.current,
      state,
      closingIds: closingBrowserTabsRef.current,
      activateNewest: activateNewestBrowserTabRef.current,
      activeKey,
      knownBrowserTabIds: knownBrowserTabIdsRef.current,
      activateNewestBaseKey: activateNewestBaseKeyRef.current,
      placeholderHeld: state?.open === true || browserStartingRef.current,
    });
    closingBrowserTabsRef.current = result.closingIds;
    activateNewestBrowserTabRef.current = result.activateNewest;
    if (result.activateNewest === false) clearActivateNewest();
    if (result.tabs !== previewTabsRef.current) applyPreviewTabs([...result.tabs]);
    if (result.activateKey !== undefined) {
      activePreviewKeyRef.current = result.activateKey;
      setActivePreviewKey(result.activateKey);
    }
  }, [applyPreviewTabs, clearActivateNewest]);

  /**
   * 在预览卡片中打开/激活内置浏览器 Tab。
   *
   * 顶栏标签页与后端 tab 一一对应（。后端浏览器未运行时随 web_browser_open 启动；
   * 激活目标按优先级：显式 tabId（区块行点击的是哪一行就显示哪一行）→ 当前
   * 后端激活 tab 对应者 → 最后一个浏览器标签页；activateNewestBrowserTab=true
   * （+ 面板输入网址 / 点击外链）时保持当前内容可见，等新 tab 状态到达后
   * 激活最新一个（用户中途切走则不抢焦点，只后台挂载）。
   */
  const openBrowserPreview = useCallback(
    (options?: { activateNewestBrowserTab?: boolean; tabId?: string }): void => {
      const wantsActivateNewest = options?.activateNewestBrowserTab === true;
      if (wantsActivateNewest) {
        activateNewestBrowserTabRef.current = true;
        activateNewestBaseKeyRef.current = null;
        if (activateNewestTimerRef.current !== null) clearTimeout(activateNewestTimerRef.current);
        activateNewestTimerRef.current = setTimeout(() => {
          activateNewestTimerRef.current = null;
          activateNewestBrowserTabRef.current = false;
          activateNewestBaseKeyRef.current = null;
          activateNewestBaselinePendingRef.current = false;
          knownBrowserTabIdsRef.current = new Set();
        }, 30000);
        const currentState = browserStateRef.current;
        if (currentState?.open === true) {
          knownBrowserTabIdsRef.current = new Set(
            (currentState.tabs ?? []).map((tb) => tb.id),
          );
          activateNewestBaselinePendingRef.current = false;
        } else {
          // 前端以为浏览器未打开：桌面宿主可能仍有旧 tab，首个 open 状态先记基线
          knownBrowserTabIdsRef.current = new Set();
          activateNewestBaselinePendingRef.current = true;
        }
      }
      /** 切换预览标签页并同步 ref（对账事件可能早于 React 提交） */
      const showTabKey = (key: string): void => {
        activePreviewKeyRef.current = key;
        setActivePreviewKey(key);
      };
      /**
       * 「新建并激活」：新 tab 落地前保持当前内容可见（不提前切到占位页/旧浏览器
       * tab，避免占位页闪现后又消失），基准键记为当前停留的标签页；落地时若用户
       * 已切走（activeKey 变了）则只后台挂载，不抢焦点。
       */
      const keepCurrentForNewTab = (fallbackKey: string): void => {
        const currentKey = activePreviewKeyRef.current;
        if (currentKey === null) {
          showTabKey(fallbackKey);
          activateNewestBaseKeyRef.current = fallbackKey;
        } else {
          activateNewestBaseKeyRef.current = currentKey;
        }
      };
      const browserTabs = previewTabsRef.current.filter((tb) => tb.kind === 'browser' && tb.browserTabId);
      if (browserTabs.length > 0) {
        // 已有浏览器标签页：显式 tabId 优先，其次当前后端激活 tab 对应者
        const activeBrowserId = browserStateRef.current?.tabs.find((tb) => tb.active)?.id;
        const target = (options?.tabId
          ? browserTabs.find((tb) => tb.browserTabId === options.tabId)
          : undefined)
          ?? browserTabs.find((tb) => tb.browserTabId === activeBrowserId)
          ?? browserTabs[browserTabs.length - 1]!;
        if (wantsActivateNewest) keepCurrentForNewTab(target.key);
        else showTabKey(target.key);
        // 显式指定行：同时把后端激活 tab 切到该 tab（否则画面/工具栏仍是旧 tab）
        if (options?.tabId && options.tabId !== activeBrowserId) {
          sendRequest({ type: 'web_browser_tabs', browser_action: 'select', tab_id: options.tabId });
        }
      } else if (!previewTabsRef.current.some((tb) => tb.key === BROWSER_PLACEHOLDER_KEY)) {
        if (wantsActivateNewest && activePreviewKeyRef.current !== null) {
          // 当前有文件/摘要等内容可见：保留至新 tab 落地，不插占位页
          keepCurrentForNewTab(BROWSER_PLACEHOLDER_KEY);
        } else {
          // 零 tab 且无可见内容：占位标签页承接引导层（新 tab 到达后自动接管激活）
          applyPreviewTabs([...previewTabsRef.current, {
            key: BROWSER_PLACEHOLDER_KEY, path: 'browser', kind: 'browser',
            payload: null, loading: false, synthetic: true,
          }]);
          showTabKey(BROWSER_PLACEHOLDER_KEY);
          if (wantsActivateNewest) activateNewestBaseKeyRef.current = BROWSER_PLACEHOLDER_KEY;
        }
      } else if (wantsActivateNewest) {
        // 占位页已存在（如慢加载期间重复点击链接）：基准键=当前停留的标签页
        keepCurrentForNewTab(BROWSER_PLACEHOLDER_KEY);
      }
      // 后端浏览器未运行时点亮启动指示（首个 open 状态到达或超时熄灭）
      if (browserStateRef.current?.open !== true) {
        browserStartingRef.current = true;
        setBrowserStarting(true);
        if (browserStartingTimerRef.current) clearTimeout(browserStartingTimerRef.current);
        browserStartingTimerRef.current = setTimeout(clearBrowserStarting, 15000);
      }
      sendRequest({ type: 'web_browser_open' });
    },
    [sendRequest, applyPreviewTabs, clearBrowserStarting],
  );

  /** 激活指定标签页（浏览器标签页同时向后端切换对应 tab） */
  const activatePreviewTab = useCallback((key: string): void => {
    setActivePreviewKey(key);
    const tab = previewTabsRef.current.find((tb) => tb.key === key);
    if (tab?.kind === 'browser' && tab.browserTabId
      && browserStateRef.current?.tabs.find((tb) => tb.active)?.id !== tab.browserTabId) {
      sendRequest({ type: 'web_browser_tabs', browser_action: 'select', tab_id: tab.browserTabId });
    }
  }, [sendRequest]);

  /** 关闭指定标签页（关闭激活 tab 时自动激活相邻 tab；在途摘要响应按标签页存在性丢弃） */
  const closePreviewTab = useCallback((key: string): void => {
    const tabs = previewTabsRef.current;
    const idx = tabs.findIndex((tb) => tb.key === key);
    if (idx < 0) return;
    const closing = tabs[idx]!;
    // 任务标签页：释放缓存的任务输出（长时间会话反复打开不同任务时只增不减）
    if (closing.kind === 'task' && closing.taskId) {
      const taskId = closing.taskId;
      setTaskOutputs((prev) => {
        if (!(taskId in prev)) return prev;
        const next = { ...prev };
        delete next[taskId];
        return next;
      });
    }
    // 浏览器标签页：同步关闭后端 tab（顶栏与后端 tab 一一对应）；
    // 登记在途关闭（状态回推前的对账不再补回该标签页）。
    // 关闭最后一个浏览器标签页 = 关闭整个浏览器——留下零 tab 的空浏览器
    // 只会得到一张空白卡片，需要再点一次才真正关闭
    if (closing.kind === 'browser' && closing.browserTabId) {
      const remaining = tabs.filter((tb) => tb.key !== key && tb.kind === 'browser');
      if (remaining.length === 0) {
        closingBrowserTabsRef.current.add(closing.browserTabId);
        sendRequest({ type: 'web_browser_close' });
      } else {
        closingBrowserTabsRef.current.add(closing.browserTabId);
        sendRequest({ type: 'web_browser_tabs', browser_action: 'close', tab_id: closing.browserTabId });
      }
    }
    const next = tabs.filter((tb) => tb.key !== key);
    applyPreviewTabs(next);
    // 在途摘要请求不在此清理：响应到达时按标签页存在性判断，
    // 已关闭的标签页静默丢弃（清理记录会让迟到的响应变成聊天 toast）
    // 关闭的是激活 tab：优先激活同位置的下一个，末尾则取前一个
    setActivePreviewKey((cur) => {
      if (cur !== key) return cur;
      if (next.length === 0) return null;
      return next[Math.min(idx, next.length - 1)]!.key;
    });
  }, [applyPreviewTabs]);

  /** 关闭除指定 tab 外的全部标签页（保留智能体摘要合成 tab 时，在途请求结果仍需落地） */
  const closeOtherPreviewTabs = useCallback((key: string): void => {
    const removed = previewTabsRef.current.filter((tb) => tb.key !== key);
    // 被移除的浏览器标签页同步关闭后端 tab（本地单独移除会让注册表
    // 留下无法 attached 的僵尸条目，tabs list 计数随之虚高）
    for (const tb of removed) {
      if (tb.kind === 'browser' && tb.browserTabId) {
        closingBrowserTabsRef.current.add(tb.browserTabId);
        sendRequest({ type: 'web_browser_tabs', browser_action: 'close', tab_id: tb.browserTabId });
      }
    }
    const kept = previewTabsRef.current.filter((tb) => tb.key === key);
    // 被移除的任务标签页释放对应输出缓存（与 closePreviewTab 同一语义）
    const removedTaskIds = removed
      .filter((tb) => tb.kind === 'task' && tb.taskId)
      .map((tb) => tb.taskId as string);
    if (removedTaskIds.length > 0) {
      setTaskOutputs((prev) => {
        if (!removedTaskIds.some((taskId) => taskId in prev)) return prev;
        const next = { ...prev };
        for (const taskId of removedTaskIds) delete next[taskId];
        return next;
      });
    }
    applyPreviewTabs(kept);
    setActivePreviewKey(key);
  }, [applyPreviewTabs, sendRequest]);

  /**
   * 关闭全部标签页（顶栏右端关闭按钮）
   *
   * 清空文件/Diff/摘要/浏览器全部标签页；浏览器一次性整体关闭（后端
   * purge 全部 tab），避免逐 tab 关闭请求与状态回推竞态。在途关闭登记
   * 必须覆盖后端当前状态中的所有 tab——而不仅是顶栏已对账的 tab——
   * 否则旧 browser_state 回推会把遗漏的 tab 按"补回缺失标签页"重新添加。
   */
  const closeAllPreviewTabs = useCallback((): void => {
    const tabs = previewTabsRef.current;
    // 登记在途关闭：顶栏已对账的浏览器 tab + 后端当前状态中的全部 tab
    for (const tb of tabs) {
      if (tb.kind === 'browser' && tb.browserTabId) {
        closingBrowserTabsRef.current.add(tb.browserTabId);
      }
    }
    for (const backendTab of browserStateRef.current?.tabs ?? []) {
      closingBrowserTabsRef.current.add(backendTab.id);
    }
    // 整体关闭浏览器（后端 purge 全部 tab）；浏览器未运行时不发（避免无谓启停）
    if (browserStateRef.current?.open || tabs.some((tb) => tb.kind === 'browser')) {
      sendRequest({ type: 'web_browser_close' });
    }
    // 清空新建 tab 激活基准：本次关闭后的状态回推不得迁移焦点/补回标签页
    clearActivateNewest();
    applyPreviewTabs([]);
    setTaskOutputs({});
    // 迟到响应由 "agentview-" 前缀分支静默丢弃，这里可直接清空在途记录
    agentViewRef.current.clear();
    setActivePreviewKey(null);
  }, [applyPreviewTabs, sendRequest, clearActivateNewest]);

  /**
   * 原地切换指定 tab 的视图类型（内容 ↔ diff）
   *
   * 目标视图的 tab 已存在时直接激活它（两视图并存，各自保留）；否则
   * 原地改写当前 tab 的键/视图并发起读取，避免"内容/Diff"切换产生
   * 意料之外的第二条 tab。合成 tab（智能体摘要）不支持切换。
   */
  const switchPreviewTabKind = useCallback((key: string, kind: 'content' | 'diff'): void => {
    const tabs = previewTabsRef.current;
    const idx = tabs.findIndex((tb) => tb.key === key);
    if (idx < 0) return;
    const tab = tabs[idx]!;
    if (tab.kind === kind || tab.synthetic) return;
    const nextKey = `${kind}|${tab.path}`;
    if (tabs.some((tb) => tb.key === nextKey)) {
      setActivePreviewKey(nextKey);
      return;
    }
    const next = [...tabs];
    next[idx] = { key: nextKey, path: tab.path, kind, payload: null, loading: true };
    applyPreviewTabs(next);
    setActivePreviewKey(nextKey);
    sendRaw({
      type: kind === 'diff' ? 'web_file_diff' : 'web_read_file',
      path: tab.path,
      session_id: activeSessionIdRef.current ?? undefined,
    });
  }, [sendRaw, applyPreviewTabs]);

  /** 关闭全部标签页（切换会话/目录时由 App 触发，实现 tab 随会话隔离） */
  const closeFilePreview = useCallback((): void => {
    clearActivateNewest();
    applyPreviewTabs([]);
    setTaskOutputs({});
    agentViewRef.current.clear();
    setActivePreviewKey(null);
  }, [applyPreviewTabs, clearActivateNewest]);

  /** 读取 Markdown 内嵌媒体（相对文档目录解析，不打开预览标签页） */
  const readMedia = useCallback((path: string, docDir?: string): Promise<{ mime: string; data: string } | null> => {
    return new Promise((resolve) => {
      const requestId = genRequestId('media');
      mediaRequestsRef.current.set(requestId, resolve);
      sendRequest({ type: 'web_read_media', path, doc_dir: docDir, request_id: requestId });
      window.setTimeout(() => {
        if (mediaRequestsRef.current.delete(requestId)) resolve(null);
      }, 15000);
    });
  }, [sendRequest]);

  /** 拉取智能体与后台任务（随活跃会话；切会话后由统一刷新触发重拉） */
  const requestAgentTasks = useCallback((): void => {
    sendRequest({ type: 'web_request_agent_tasks' });
  }, [sendRequest]);

  // 运行中或等待中的任务需要周期刷新，静默结束时同步更新后台预览和数量徽标。
  const hasRunningTasks = agentTasks.some((task) => task.can_stop);
  useEffect(() => {
    if (!hasRunningTasks) return;
    const timer = window.setInterval(requestAgentTasks, 5000);
    return () => window.clearInterval(timer);
  }, [hasRunningTasks, requestAgentTasks]);

  /** 终止单个后台任务；回执由 web_task_stopped 事件结算 */
  const stopAgentTask = useCallback((taskId: string): void => {
    sendRequest({ type: 'web_stop_task', task_id: taskId, request_id: genRequestId('task') });
  }, [sendRequest]);

  /** 拉取工具调用的已保存过程（打开右栏时补齐历史） */
  const requestExecutionEvents = useCallback((toolUseId: string): void => {
    if (!toolUseId) return;
    sendRaw({
      type: 'web_execution_events', tool_use_id: toolUseId,
      session_id: activeSessionIdRef.current ?? undefined,
    });
  }, [sendRaw]);

  /**
   * 打开执行详情标签页
   *
   * 只对子智能体与命令开放；写入/编辑沿用现有文件与 Git 预览。
   */
  const openExecutionTab = useCallback((toolUseId: string, title: string, toolName?: string): void => {
    if (!toolUseId || toolName !== 'agent') return;
    const key = `execution|${toolUseId}`;
    const tabs = previewTabsRef.current;
    if (!tabs.some((tab) => tab.key === key)) {
      applyPreviewTabs([
        ...tabs,
        {
          key, path: title || toolName, kind: 'execution', payload: null,
          loading: false, toolUseId, toolName,
        },
      ]);
    }
    setActivePreviewKey(key);
    requestExecutionEvents(toolUseId);
  }, [applyPreviewTabs, requestExecutionEvents]);

  /** 拉取会话内修改文件列表（随活跃会话；显式绑定会话，切会话后由统一刷新重拉） */
  const requestSessionFiles = useCallback((): void => {
    setSessionFilesLoading(true);
    sendRaw({ type: 'web_request_session_files', session_id: activeSessionIdRef.current ?? undefined });
  }, [sendRaw]);

  /**
   * 加载更早的轮次分页（长会话导航跳转未载入轮次）
   *
   * 请求携带当前已载入最小轮号；响应 web_history 前插转录并前移边界。
   * loadingHistory 防重（在途时跳过）；每次请求重置兜底计时器（10s
   * 超时清除加载态），上一次的超时不清除新请求的加载态。
   */
  const historyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const requestHistory = useCallback((): void => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    const view = viewsRef.current[sid];
    if (!view || view.loadingHistory) return;
    // 无后端大纲（本地新建/rewind 后）或已全载入：无需分页
    if (!view.turnOutline || (view.firstLoadedTurn ?? 1) <= 1) return;
    patchView(sid, { loadingHistory: true });
    sendRaw({
      type: 'web_request_history',
      before_turn: view.firstLoadedTurn ?? 1,
      session_id: sid,
    });
    if (historyTimerRef.current) clearTimeout(historyTimerRef.current);
    historyTimerRef.current = setTimeout(
      () => patchView(sid, { loadingHistory: false }), 10000);
  }, [patchView, sendRaw]);

  /**
   * 分叉当前会话（可截断到前 N 轮）
   *
   * 后端复制源会话并物化新会话后推 web_restore_completed（分页载荷），
   * 前端据此自动切换到新会话视图；源会话不受影响。pendingActivateRef
   * 置 '__new__' 让该 restore_completed 到达时激活新会话（复用新建
   * 会话的激活通道；fork 对前端即"出现一个新会话并切换过去"）。
   */
  const forkSession = useCallback((turns?: number): void => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    pendingActivateRef.current = '__new__';
    sendRaw({
      type: 'web_fork_session',
      session_id: sid,
      ...(turns != null ? { turns } : {}),
    });
    // 15s 兜底：fork 失败（后端异常/会话丢失）没有明确的失败事件，
    // 不清除挂起的 '__new__' 会让下一次自发的 web_restore_completed
    // 把用户拽到错误的会话
    setTimeout(() => {
      if (pendingActivateRef.current === '__new__') {
        pendingActivateRef.current = null;
      }
    }, 15000);
  }, [sendRaw]);

  /** 打开会话内修改文件预览（内容视图；支持工作区外/非 Git 追踪的文件；
   *  web_read_session_file 保留 file_deleted 等结构化错误码供 i18n 展示） */
  const openSessionFile = useCallback((path: string): void => {
    openPreviewTab(path, 'content', 'web_read_session_file');
  }, [openPreviewTab]);

  /**
   * 统一刷新右栏数据（资源 + Git + 文件树根 + 智能体任务 + 会话文件）
   *
   * 覆盖"切换目录 / 切换会话 / 调用变更工具"三类触发场景，作为唯一
   * 刷新入口统一管理。防抖合并：工具链内连续调用（多个变更工具先后
   * 完成）只触发一次。只覆盖数据源本身、不清空已有缓存，避免刷新
   * 瞬间出现空态闪烁（无感）。
   *
   * @returns 无返回值
   */
  const refreshRightPanel = useCallback((): void => {
    if (rightPanelRefreshTimerRef.current) clearTimeout(rightPanelRefreshTimerRef.current);
    rightPanelRefreshTimerRef.current = setTimeout(() => {
      rightPanelRefreshTimerRef.current = null;
      const sid = activeSessionIdRef.current ?? undefined;
      requestResources(sid);
      requestGitStatus();
      requestAgentTasks();
      requestFileTree(''); // 根目录（请求内部已绑定会话）
      requestSessionFiles();
    }, 150);
  }, [requestResources, requestGitStatus, requestAgentTasks, requestFileTree, requestSessionFiles]);

  // 切换会话 / 切换目录（新建会话）时统一刷新右栏：资源随目标会话工作区
  // 联动；跨目录时 Git/文件树由 resourcesCwd 变化的缓存失效 + 区块自拉取
  // 兜底（GitSection/FileTreeSection 各自 effect），无感更新、不抖动
  // （清空策略见下方活跃会话切换 effect：按目录区分全量/会话级清理）
  useEffect(() => {
    if (activeSessionId) refreshRightPanel();
  }, [activeSessionId, refreshRightPanel]);

  /**
   * 清空会话隔离数据（agentTasks / sessionFiles）
   *
   * 切换会话（无论是否跨目录）都需要清理的数据：它们按会话隔离，
   * 残留会导致新会话显示上一会话的任务与变更文件。
   *
   * @returns 无返回值
   */
  const clearSessionScopedData = useCallback((): void => {
    setAgentTasks([]);
    setSessionFiles([]);
    setSessionFilesLoading(false);
  }, []);

  /**
   * 清空右栏目录相关数据（置于未加载态）
   *
   * 仅在切换工作区目录（跨 cwd）时由活跃会话切换逻辑调用，随后
   * refreshRightPanel 重拉新目录数据。避免跨目录后、新数据到达前右栏
   * 残留上一目录的资源快照（skills/mcp/plugins/rules、文件树与 Git 状态）。
   * 同目录切会话不清这些共享缓存（数据相同，清了只会闪占位符）。
   *
   * @returns 无返回值
   */
  const resetWorkspaceResources = useCallback((): void => {
    setSkills([]);
    setSlashCommands([]);
    setMcpServers([]);
    setPlugins([]);
    setRules([]);
    setHookEntries([]);
    clearSessionScopedData();
    setFileTree({});
    setFileTreeLoadingPaths([]);
    setGitStatus(null);
    setGitLoading(false);
    fileTreeLoadingRef.current.clear();
  }, [clearSessionScopedData]);

  // 上次活跃会话的工作区目录：切换时判断跨目录（决定全量清空还是仅清会话数据）
  const prevActiveCwdRef = useRef<string | null>(null);

  // 活跃会话切换的清空策略（与上方 refreshRightPanel 同一触发源，分置以
  // 满足声明顺序）：跨目录全量清空（防串档）；同目录仅清会话隔离数据
  // （agentTasks/sessionFiles），保留文件树/Git/资源缓存——数据
  // 相同，清了只会让区块闪占位符（切换流畅性）。
  useEffect(() => {
    if (!activeSessionId) return;
    const nextCwd = viewsRef.current[activeSessionId]?.cwd ?? null;
    if (prevActiveCwdRef.current !== null) {
      if (prevActiveCwdRef.current !== nextCwd) resetWorkspaceResources();
      else clearSessionScopedData();
    }
    prevActiveCwdRef.current = nextCwd;
  }, [activeSessionId, resetWorkspaceResources, clearSessionScopedData]);

  // 组件卸载时清理右栏刷新防抖定时器
  useEffect(() => {
    return () => {
      if (rightPanelRefreshTimerRef.current) {
        clearTimeout(rightPanelRefreshTimerRef.current);
        rightPanelRefreshTimerRef.current = null;
      }
    };
  }, []);

  /** 查看智能体摘要：复用 /agent 指令（web_query），结果路由到预览面板
   *  （合成 tab：路径仅作标题展示，响应到达后回填载荷）。
   *  label 由 UI 层传入本地化文案（hook 不感知 UI 语言）。 */
  const viewAgentSummary = useCallback((id: string, label: string): void => {
    const requestId = `agentview-${id}-${Date.now()}`;
    const path = `${id} · ${label}`;
    const key = agentSummaryTabKey(id);
    // 兜底：每个请求正常都会收到响应并删除；仅防御断连等异常下的无界增长。
    // 只淘汰标签页已关闭的条目——淘汰仍在展示的请求会让对应标签页永久 loading。
    if (agentViewRef.current.size >= 32) {
      for (const [pendingId, entry] of agentViewRef.current) {
        if (!previewTabsRef.current.some((tb) => tb.key === agentSummaryTabKey(entry.id))) {
          agentViewRef.current.delete(pendingId);
          break;
        }
      }
    }
    agentViewRef.current.set(requestId, { id, label });
    const tabs = previewTabsRef.current;
    const existing = tabs.find((tb) => tb.key === key);
    if (!existing) {
      applyPreviewTabs([...tabs, { key, path, kind: 'content', payload: null, loading: true, synthetic: true }]);
    } else {
      applyPreviewTabs(tabs.map((tb) => (tb.key === key ? { ...tb, path, loading: true, payload: null } : tb)));
    }
    setActivePreviewKey(key);
    sendRequest({ type: 'web_query', command: 'agent', args: id, request_id: requestId });
  }, [sendRequest, applyPreviewTabs]);

  /** 打开后台任务输出卡片（kind='task'）：
   *  独立任务视图，不复用文件预览（无路径/Diff/行号语义）。 */
  const openTaskOutput = useCallback((taskId: string, title: string): void => {
    const key = `task|${taskId}`;
    const path = title || taskId;
    const tabs = previewTabsRef.current;
    const existing = tabs.find((tb) => tb.key === key && tb.kind === 'task');
    if (!existing) {
      applyPreviewTabs([...tabs, {
        key, path, kind: 'task', payload: null, loading: true, synthetic: true, taskId,
      }]);
    } else {
      applyPreviewTabs(tabs.map((tb) => (tb.key === key ? { ...tb, path, loading: true } : tb)));
    }
    setActivePreviewKey(key);
    sendRequest({
      type: 'web_task_output',
      task_id: taskId,
      session_id: activeSessionIdRef.current ?? undefined,
    });
  }, [sendRequest, applyPreviewTabs]);

  const setInlineOptions = useCallback((payload: SelectRequestPayload | null) => {
    const sid = activeSessionIdRef.current;
    if (sid) patchView(sid, { inlineOptions: payload });
  }, [patchView]);

  /** 发送 GoalBar 操作 */
  const sendGoalAction = useCallback(
    (action: 'pause' | 'resume' | 'edit' | 'clear', objective?: string): void => {
      const sid = activeSessionIdRef.current;
      if (!sid) return;
      const view = viewsRef.current[sid];
      const goal = view?.status?.goal as GoalStatus | null | undefined;
      if (!goal) {
        setGoalActionError({ code: 'no-current-goal', message: 'no current goal to mutate' });
        return;
      }
      setGoalActionError(null);
      sendRequest({
        type: 'goal_action',
        goal_action: action,
        ...(action === 'edit' && objective ? { objective } : {}),
      });
    },
    [sendRequest],
  );

  /** 清除 goal 操作错误（GoalBar 关闭错误提示时调用） */
  const clearGoalActionError = useCallback((): void => {
    setGoalActionError(null);
  }, []);

  /** 待发送队列操作：移除队列项或立即发送指定队列项 */
  const sendQueueAction = useCallback((action: QueueAction, queueItemId: string): void => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    const view = viewsRef.current[sid];
    if (action === 'send_now') {
      // 立即发送会中断当前回合：标记为终止轮，过程块保持展开
      if (view?.busy) lineHadErrorRef.current[sid] = true;
    }
    if (view) {
      // 乐观移除：后端快照到达后以权威列表覆盖
      patchView(sid, { queue: view.queue.filter((item) => item.id !== queueItemId) });
    }
    sendRequest({ type: 'web_queue_action', queue_action: action, queue_item_id: queueItemId });
  }, [patchView, sendRequest]);

  /** 请求初始化 agent 向导（全局） */
  const sendAgentWizardInit = useCallback((): void => {
    sendRequest({ type: 'agent_wizard_init' });
  }, [sendRequest]);

  /** 请求 LLM 生成 agent 草稿（全局表单，使用活跃会话引擎） */
  const sendAgentGenerateRequest = useCallback((prompt: string, model: string): void => {
    const requestId = genRequestId('agent');
    agentGenerateRequestIdRef.current = requestId;
    setAgentGenerateLoading(true);
    setAgentGenerateError(null);
    setAgentGenerated(null);
    sendRequest({ type: 'agent_generate_request', prompt, model, request_id: requestId });
  }, [sendRequest]);

  /** 提交 agent 向导表单（全局；项目级 cwd 指定目标工作区） */
  const sendAgentWizardSubmit = useCallback((fields: Record<string, unknown>, scope: 'user' | 'project', cwd?: string): void => {
    sendRequest({ type: 'agent_wizard_submit', fields, scope, cwd: cwd || undefined });
  }, [sendRequest]);

  /** 清空所有 agent 向导相关状态（关闭表单时调用） */
  const clearAgentWizardState = useCallback((): void => {
    agentGenerateRequestIdRef.current = null;
    setAgentWizardTools(null);
    setAgentWizardModels(null);
    setAgentGenerated(null);
    setAgentWizardResult(null);
    setAgentGenerateLoading(false);
    setAgentGenerateError(null);
  }, []);

  // === agent 管理（设置表单 AgentsTab）===

  /** 拉取代理目录（内置/全局/项目级分组） */
  const requestAgents = useCallback((): void => {
    setAgentCatalogLoading(true);
    sendRequest({ type: 'web_request_agents' });
  }, [sendRequest]);

  /** 更新代理配置（内置改 settings.agent_models，用户级改 .md） */
  const updateAgent = useCallback((fields: Record<string, unknown>): void => {
    sendRequest({ type: 'web_update_agent', fields });
  }, [sendRequest]);

  /** 删除用户创建的代理定义文件 */
  const deleteAgent = useCallback((fields: Record<string, unknown>): void => {
    sendRequest({ type: 'web_delete_agent', fields });
  }, [sendRequest]);

  /** 清除代理操作结果（UI 消费后调用） */
  const clearAgentOpResult = useCallback((): void => {
    setAgentOpResult(null);
  }, []);

  // === 断线自动重连 ===
  // 异常断开后按指数退避自动重建连接（1s 起步、封顶 10s、不设上限）；
  // 探测确认认证失败时不自动重连（重试同样失败，遮罩给出解决方式）。
  // 首次连接成功后清零尝试计数；主动关闭（组件卸载 / shutdown 指令）
  // 不触发重连。连接成功后后端会重推 ready + 活跃会话的
  // web_restore_completed，视图自动重新物化，无需额外恢复请求。
  const [reconnectNonce, setReconnectNonce] = useState(0);
  const reconnectAttemptRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 主动关闭标记：cleanup 与 shutdown 指令置位，onclose 据此跳过重连
  const intentionalCloseRef = useRef(false);
  /** 重连延迟：第 1 次尝试 1s，此后指数退避，封顶 10s */
  const scheduleReconnect = useCallback((): void => {
    if (reconnectTimerRef.current) return;
    const attempt = reconnectAttemptRef.current + 1;
    reconnectAttemptRef.current = attempt;
    const delay = Math.min(1000 * 2 ** (attempt - 1), 10000);
    reconnectTimerRef.current = setTimeout(() => {
      reconnectTimerRef.current = null;
      // 变更 nonce 重跑 WS effect，建立新连接
      setReconnectNonce((n) => n + 1);
    }, delay);
  }, []);
  // 组件卸载时清理待触发的重连定时器
  useEffect(() => {
    return () => {
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    const ws = new WebSocket(url);
    wsRef.current = ws;
    intentionalCloseRef.current = false;

    const releaseConnectionViews = () => {
      for (const [sid, view] of Object.entries(viewsRef.current)) {
        // 断线释放属非正常完成：在途行记入终止轮，过程块保持展开
        if (view.busy || buffersRef.current[sid]) finishLine(sid, true);
        patchView(sid, { restoring: false, materialized: false });
      }
    };

    ws.onopen = () => {
      setConnected(true);
      setConnectionError(null);
      // 连接成功：重连尝试计数清零（下次断线从 1s 重新退避），
      // 并取消仍在排队的重连定时器，避免已恢复后再建一条连接
      reconnectAttemptRef.current = 0;
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
    };
    ws.onclose = () => {
      setConnected(false);
      setReady(false);
      setFirstLogin(false);
      // 断线时探测后端：区分「认证失败」与「服务不可达」，遮罩展示解决方式
      probeConnectionError();
      // 断线时清除新建会话等待态，避免加载卡永久挂起
      if (awaitingNewTimerRef.current) {
        clearTimeout(awaitingNewTimerRef.current);
        awaitingNewTimerRef.current = null;
      }
      setAwaitingNewSession(false);
      releaseConnectionViews();
      // 主动关闭不重连；认证失败不自动重连（重试同样失败），
      // 其余按指数退避调度自动重连（与遮罩探测共用同一在途请求）
      if (intentionalCloseRef.current) return;
      void probeConnectionError().then((err) => {
        if (intentionalCloseRef.current) return;
        if (err?.kind === 'auth') return;
        scheduleReconnect();
      });
    };
    ws.onerror = () => {
      setConnected(false);
      // onerror 与 onclose 常成对触发，探测在 ref 层幂等
      probeConnectionError();
    };
    ws.onmessage = (event) => {
      let parsed: BackendEvent;
      try { parsed = JSON.parse(event.data as string) as BackendEvent; } catch { return; }
      handleEvent(parsed);
    };

    function handleEvent(evt: BackendEvent): void {
      // === 状态 ===
      if (evt.type === 'ready') {
        setReady(true);
        setFirstLogin(evt.first_login ?? false);
        setStatus(evt.state ?? {});
        const st = evt.state?.show_thinking;
        if (typeof st === 'boolean') { setShowThinking(st); showThinkingRef.current = st; }
        setTasks(evt.tasks ?? []);
        setBuiltinCommands(evt.commands ?? []);
        setSlashCommands([]);
        setMcpServers((evt.mcp_servers as McpServerSnapshot[]) ?? []);
        // 会话列表 / 活跃会话转录由后端随后的 web_sessions + web_restore_completed 驱动
        return;
      }
      if (evt.type === 'state_snapshot') {
        const newState = evt.state ?? {};
        // 会话级快照（goal_action 成功后按会话回推）：会话键合并进对应视图，
        // 避免某会话的 goal/上下文数据污染全局 status（多会话张冠李戴）
        if (evt.session_id) {
          const sidState = evt.session_id;
          ensureView(sidState);
          const currentView = viewsRef.current[sidState];
          if (currentView) {
            const patch: Record<string, unknown> = {};
            for (const key of Object.keys(newState)) {
              if (SESSION_STATUS_KEYS.has(key)) patch[key] = newState[key];
            }
            if (Object.keys(patch).length > 0) {
              patchView(sidState, { status: { ...currentView.status, ...patch } });
            }
          }
          return;
        }
        // 全局状态快照：工具栏级字段（model/effort/language 等）
        setStatus(newState);
        const st = newState.show_thinking;
        if (typeof st === 'boolean') { setShowThinking(st); showThinkingRef.current = st; }
        // 注意：不外覆盖 MCP 服务器列表。state_snapshot 的 mcp_servers 取自后端
        // 活跃会话 bundle，前端本地切会话后该活跃可能滞后；而 MCP 应与其他资源
        // 一致，统一由绑定会话的 web_resources 驱动，避免被全局快照拉回旧目录状态。
        return;
      }
      if (evt.type === 'tasks_snapshot') {
        setTasks(evt.tasks ?? []);
        if (evt.tasks?.some(task =>
          task.metadata?.owner_session_id === activeSessionIdRef.current &&
          (task.status === 'in_progress' || task.status === 'pending'))) {
          requestAgentTasks();
        }
        return;
      }
      if (evt.type === 'update_available' && evt.latest_version) {
        onUpdateAvailableRef.current?.(evt.latest_version);
        return;
      }

      if (evt.type === 'web_plugin_toggle_error') {
        // 开关失败属于一次面板操作，保留当前对话的流式内容和运行状态。
        if (evt.message) onCommandResultRef.current?.(evt.message, 'error');
        return;
      }

      // === 会话路由（携带 session_id 的会话级事件）===
      const sid = routeSessionId(evt);
      if (sid) {
        ensureView(sid);
        const view = viewsRef.current[sid]!;

        // 只有实际模型/工具活动开启动态范围。命令置 busy 时，上一轮仍保持完成态。
        const beginActivity = () => {
          const patch: Partial<SessionViewState> = {};
          if (view.liveTurnStartIndex === null || view.busy !== 'line') {
            patch.busy = 'line';
            patch.liveTurnStartIndex = view.liveTurnStartIndex ?? view.items.length;
          }
          // 模型/工具活动已开始：后台状态文案属于等待窗口，不再继续展示
          if (view.bgAgentLabel) patch.bgAgentLabel = null;
          if (Object.keys(patch).length > 0) patchView(sid, patch);
        };
        // 待发送队列快照（入队/移除/消费/切换会话恢复后推送）
        if (evt.type === 'web_queue') {
          const queue = evt.web_queue ?? [];
          const ownRequests = ownQueueRequestIdsRef.current[sid];
          if (ownRequests && ownRequests.size > 0 && queue.length > 0) {
            const ownItems = ownQueueItemIdsRef.current[sid] ?? new Set<string>();
            for (const item of queue) {
              if (item.request_id && ownRequests.has(item.request_id)) ownItems.add(item.id);
            }
            if (ownItems.size > 0) ownQueueItemIdsRef.current[sid] = ownItems;
          }
          patchView(sid, { queue });
          return;
        }
        if (evt.type === 'web_queue_action_result') {
          if (evt.success && evt.queue_action === 'remove') {
            // 队列项被移除后不会产生 line_complete：仅本端提交项扣减待收尾计数
            const ownItems = ownQueueItemIdsRef.current[sid];
            const removedId = evt.queue_item_id;
            const isOwnQueued = !!removedId && !!ownItems?.has(removedId);
            if (removedId) ownItems?.delete(removedId);
            if (isOwnQueued) {
              const waiting = submittedLinesRef.current[sid] ?? 0;
              if (waiting > 0) submittedLinesRef.current[sid] = waiting - 1;
            }
          } else if (evt.success === false && evt.error) {
            onCommandResultRef.current?.(evt.error, 'error');
          }
          return;
        }
        // 后端发起的新行（后台完成恢复 / goal 续跑）：没有本地提交事件，
        // 立即进入运行态；命令查询占用 busy 对象时不覆盖其所有权，仅记录
        // 行在途与动态起点（查询回执后由 lineRunning 决定是否保持 busy）
        if (evt.type === 'line_started') {
          patchView(sid, {
            lineRunning: true,
            phase: 'thinking',
            liveTurnStartIndex: view.liveTurnStartIndex ?? view.items.length,
            ...(view.busy ? {} : { busy: 'line' as const }),
          });
          return;
        }
        if (evt.type === 'assistant_delta') {
          if (!evt.reasoning && !evt.message) return;
          beginActivity();
          const buf = getBuffer(sid);
          buf.final = undefined;
          // 流式恢复即清除重连指示（重连中→思考中/流式内容）
          if (view.retryStatus) patchView(sid, { retryStatus: null });
          if (evt.reasoning) {
            // reasoning → text 可同项展示。若 text 后又开始 reasoning，需要先封存前项。
            if (buf.raw || buf.pending) commitAssistant(sid);
            buf.reasoningPending += evt.reasoning;
            // 大脑脉冲动画状态即时切换（缓冲只延迟文本内容，不延迟动画）
            if (!evt.message && !viewsRef.current[sid]?.reasoningStreaming) {
              patchView(sid, { reasoningStreaming: true });
            }
          }
          if (evt.message) {
            if (viewsRef.current[sid]?.reasoningStreaming) patchView(sid, { reasoningStreaming: false });
            buf.pending += evt.message;
          }
          // 正文与思考共用同一刷帧节奏（阈值命中立即刷，否则起定时器）
          if (buf.pending.length >= ASSISTANT_DELTA_FLUSH_CHARS
            || buf.reasoningPending.length >= ASSISTANT_DELTA_FLUSH_CHARS) {
            flushAssistantDelta(sid);
          } else if (buf.timer === null && (buf.pending || buf.reasoningPending)) {
            buf.timer = setTimeout(() => { buf.timer = null; flushAssistantDelta(sid); }, ASSISTANT_DELTA_FLUSH_MS);
          }
          return;
        }
        // 模型请求重试进度：更新指示器状态（思考中→重连中...N/M），
        // 错误详情随 message 携带但不进转录；流式恢复时由 assistant_delta 清除
        if (evt.type === 'web_retry_status' && evt.retry_status) {
          // 兜底：重试事件本身证明行任务在途（自动续轮由 line_started
          // 进入运行态），确保重连指示器有 busy 承载
          beginActivity();
          const attempt = Math.max(1, Number(evt.retry_status.attempt) || 1);
          const max = Math.max(attempt, Number(evt.retry_status.max) || attempt);
          patchView(sid, { retryStatus: { attempt, max } });
          return;
        }
        // 上下文压缩生命周期：开始时切换指示器文案，结束时清除
        if (evt.type === 'web_compaction_status' && evt.compaction_status) {
          beginActivity();
          const stage = String(evt.compaction_status.stage ?? '');
          const message = String(evt.compaction_status.message ?? '');
          patchView(sid, {
            compactionMessage: stage === 'started' ? (message || null) : null,
          });
          return;
        }
        // 行任务失败（普通模型错误，系统消息已另行下发）：标记终止轮
        if (evt.type === 'web_line_failed') {
          lineHadErrorRef.current[sid] = true;
          if (view.retryStatus) patchView(sid, { retryStatus: null });
          return;
        }
        // 模型请求从头重试：丢弃本次尝试的在途片段，按重试输出重新展示
        if (evt.type === 'assistant_reset') {
          resetAssistantStream(sid);
          return;
        }
        // 模型请求重试耗尽：失败原因交由 App 常驻 toast 展示，不进转录
        if (evt.type === 'web_retry_failed') {
          lineHadErrorRef.current[sid] = true;
          if (view.retryStatus) patchView(sid, { retryStatus: null });
          onRetryFailedRef.current?.(evt.message ?? '');
          return;
        }
        if (evt.type === 'tool_chain_completed') {
          const buf = buffersRef.current[sid];
          if (buf) buf.firstToolId = undefined;
          return;
        }
        if (evt.type === 'assistant_complete') {
          beginActivity();
          commitAssistant(sid, evt);
          return;
        }
        if (evt.type === 'line_complete') {
          // 行任务均带 session_id。无归属的面板请求异常也会补发 line_complete。
          if (!evt.session_id) return;
          if (typeof view.busy === 'object') {
            // 命令查询仍持有 busy 所有权（如 compact）：只结束行状态，
            // busy 留给查询回执释放，避免打断查询归属匹配
            lineHadErrorRef.current[sid] = false;
            patchView(sid, {
              goalStarting: false, goalVerifying: false,
              bgAgentLabel: null, liveTurnStartIndex: null, lineRunning: false,
            });
            return;
          }
          patchView(sid, { goalStarting: false, goalVerifying: false });
          const waiting = submittedLinesRef.current[sid] ?? 0;
          if (waiting > 1) {
            submittedLinesRef.current[sid] = waiting - 1;
            // 立即发送/立即引导中断的旧行：仍记入终止轮
            if (lineHadErrorRef.current[sid]) {
              markLiveTurnTerminated(sid);
            }
            lineHadErrorRef.current[sid] = false;
            const stopTimer = stopTimersRef.current[sid];
            if (stopTimer != null) clearTimeout(stopTimer);
            delete stopTimersRef.current[sid];
            // 释放上一行的临时态，队列中的下一条即将接管会话
            patchView(sid, {
              pendingToolCalls: [], retryStatus: null, compactionMessage: null,
              bgAgentLabel: null, stopping: false, lineRunning: false,
            });
            return; // 前一条命令收尾，后一条真实 user 仍在等回执
          }
          finishLine(sid);
          // 轮次结束后刷新任务列表，避免折叠态后台任务按钮保留过期计数
          requestAgentTasks();
          return;
        }

        // 转录
        if (evt.type === 'transcript_item' && evt.item) {
          // 过滤命令产物：后端按命令注册表打 is_command 标记（如 /context set 512000），
          // 不能按文本以 / 开头判断——用户消息也可能以 / 开头（如 "/xxx 帮我看看"），
          // 按前缀过滤会误吞真实消息
          if (evt.item.role === 'user' && evt.item.is_command) return;
          // 过滤后台任务完成通知（<task-notification> XML）：注入给 LLM 的系统消息，
          // 不应作为真实用户消息显示
          if (evt.item.role === 'user' && evt.item.text.startsWith('<task-notification>')) return;
          if (suppressTranscriptRef.current) return;
          // 同文回执确认乐观项，补回本次实际激活的资源快照。按对象替换以区分历史重复文本。
          const optimistic = optimisticUserRef.current[sid];
          if (optimistic && evt.item.role === 'user' && evt.item.text === optimistic.text
            && JSON.stringify(evt.item.images?.map(image => image.id) ?? []) === JSON.stringify(optimistic.images?.map(image => image.id) ?? [])) {
            optimisticUserRef.current[sid] = null;
            const index = view.items.indexOf(optimistic);
            if (index >= 0) {
              if (evt.item.slash_references != null || evt.item.images?.length) {
                const items = view.items.slice();
                items[index] = evt.item;
                patchView(sid, { items });
              }
              return;
            }
          }
          commitAssistant(sid);
          if (evt.item.role === 'user') {
            pushLiveUser(sid, evt.item);
          } else {
            pushStatic(sid, evt.item);
          }
          return;
        }

        // 工具首次出现即确定转录位置。执行状态由 pending 提供，结果按同一个锚回填。
        if (evt.type === 'tool_started' || evt.type === 'tool_input_updated' || evt.type === 'tool_completed' || evt.type === 'tool_progress') {
          const wireId = evt.item?.tool_use_id || evt.tool_use_id;
          const name = evt.item?.tool_name || evt.tool_name;
          const input = evt.item?.tool_input ?? evt.tool_input;
          let index = findToolAnchor(view, evt);
          const oldAnchor = view.items[index];
          const id = oldAnchor?.tool_use_id ?? wireId;
          const pending = view.pendingToolCalls.find((p) => p.tool_use_id === id);
          if (evt.type === 'tool_progress') {
            if (evt.message == null) return;
            const type = evt.progress_type ?? 'status';
            const toolName = pending?.tool_name ?? oldAnchor?.tool_name ?? name;
            // 后台 agent 在工具回执之后没有 pending 锚点，按进度类型识别，
            // 不能依赖 pending/oldAnchor 才能写入右栏过程
            const isAgentEvent = toolName === 'agent'
              || ['thinking', 'text', 'tool', 'tool_start', 'tool_result', 'user_message'].includes(type);
            if (isAgentEvent && (id || wireId)) {
              appendExecutionEvent(sid, id || wireId, {
                type: 'progress', message: evt.message, progress_type: type,
              });
            }
            if (!pending || isAgentEvent) return;
            // 文件工具仍有生成中的内容/diff 预览；Shell 不再流式输出
            const isChange = toolName === 'write_file' || toolName === 'edit_file';
            if (!isChange || (type !== 'file_content' && type !== 'file_diff')) return;
            const progress = [...(pending.progressMessages ?? [])];
            const last = progress[progress.length - 1];
            if (type === 'file_content' || type === 'file_diff') {
              // 文件预览是累计快照，不重复累加
              progress.splice(0, progress.length, { type, message: evt.message });
            } else if (last?.type === type) {
              progress[progress.length - 1] = { type, message: last.message + evt.message };
            } else {
              progress.push({ type, message: evt.message });
            }
            patchView(sid, { pendingToolCalls: view.pendingToolCalls.map((p) => p === pending ? { ...p, progressMessages: progress } : p) });
            return;
          }
          if (!oldAnchor && evt.type === 'tool_input_updated' && !wireId) return;
          if (oldAnchor && !pending) return; // 已完成的同 ID 回执不能再次添加工具或结果
          if (name?.startsWith('browser_') && evt.type !== 'tool_input_updated') markBrowserOpActive();
          beginActivity();
          // 工具活动开始即清除重连指示（重试恢复后模型直接调用工具的路径）
          if (view.retryStatus) patchView(sid, { retryStatus: null });
          const toolName = name ?? oldAnchor?.tool_name ?? 'tool';
          const toolId = id || `local-tool-${genRequestId('tool')}`;
          const toolInput = input && Object.keys(input).length ? input : pending?.tool_input ?? oldAnchor?.tool_input;
          if ((evt.type === 'tool_started' || evt.type === 'tool_input_updated')
            && toolName === 'agent') {
            appendExecutionEvent(sid, toolId, {
              type: 'start', tool_name: toolName, tool_input: toolInput,
            });
            // 参数到达后刷新执行详情标签标题，避免一直显示 "Agent"
            const rawTitle = toolName === 'agent'
              ? String(toolInput?.description || toolInput?.prompt || '')
              : String(toolInput?.command || '');
            const title = rawTitle.trim().replace(/\s+/g, ' ').slice(0, 60);
            if (title) {
              const tabKey = `execution|${toolId}`;
              const tabs = previewTabsRef.current;
              if (tabs.some((tab) => tab.key === tabKey && tab.path !== title)) {
                applyPreviewTabs(tabs.map((tab) => tab.key === tabKey ? { ...tab, path: title } : tab));
              }
            }
          }
          if (!oldAnchor) {
            commitAssistant(sid);
            const buf = getBuffer(sid);
            buf.firstToolId ??= toolId;
            buf.final = undefined;
          }
          const items = viewsRef.current[sid]!.items.slice();
          const anchor = {
            ...(oldAnchor ?? (evt.type === 'tool_started' ? evt.item : undefined)),
            role: 'tool' as const, text: oldAnchor?.text ?? toolName, tool_name: toolName, tool_use_id: toolId, tool_input: toolInput,
            ...(wireId !== toolId ? { sourceToolId: wireId ?? oldAnchor?.sourceToolId ?? '' } : {}),
          };
          if (index < 0) index = items.length;
          items[index] = anchor;
          if (evt.type !== 'tool_completed') {
            const call = { ...pending, tool_name: toolName, tool_use_id: toolId, tool_input: toolInput };
            const calls = pending ? view.pendingToolCalls.map((p) => p === pending ? call : p) : [...view.pendingToolCalls, call];
            patchView(sid, { items, pendingToolCalls: calls });
            return;
          }
          items.splice(index + 1, 0, {
            ...evt.item, role: 'tool_result', text: evt.item?.text ?? evt.output ?? '', tool_name: toolName, tool_use_id: toolId,
            is_error: evt.item?.is_error ?? evt.is_error,
            progress_messages: pending?.progressMessages ?? evt.item?.progress_messages,
            structured_output: evt.structured_output ?? evt.item?.structured_output,
          });
          if (toolName === 'agent') {
            appendExecutionEvent(sid, toolId, {
              type: 'result', tool_name: toolName,
              output: evt.output ?? evt.item?.text ?? '',
              is_error: evt.item?.is_error ?? evt.is_error,
              structured_output: evt.structured_output ?? evt.item?.structured_output,
            });
          }
          patchView(sid, { items, pendingToolCalls: view.pendingToolCalls.filter((p) => p !== pending) });
          if (CHANGE_TOOLS.has(toolName) && sid === activeSessionIdRef.current) refreshRightPanel();
          return;
        }

        // 转录管理
        if (evt.type === 'clear_transcript') {
          replaceTranscript(sid, []);
          return;
        }
        if (evt.type === 'replace_transcript' && evt.items) {
          // 转录整体替换（rewind/checkpoint 重建）：清空乐观待确认标记
          optimisticUserRef.current[sid] = null;
          // 检查是否需要抑制显示（用于左侧栏操作解耦）
          if (suppressTranscriptRef.current) {
            suppressTranscriptRef.current = false;
            return;
          }
          // 过滤命令产物（is_command 标记）与后台任务完成通知（<task-notification> XML）
          const items = (evt.items as TranscriptItem[]).filter((item) => {
            if (item.role !== 'user') return true;
            if (item.is_command) return false;
            if (item.text.startsWith('<task-notification>')) return false;
            return true;
          });
          replaceTranscript(sid, stripReplayItems(items));
          return;
        }

        // 模态框（权限/问答/计划审批）：按会话路由，仅活跃会话展示
        if (evt.type === 'modal_request') {
          patchView(sid, { modal: evt.modal ?? null });
          return;
        }

        // 内联选项（后端 select_request 驱动的多步选择）
        if (evt.type === 'select_request') {
          const m = evt.modal ?? {};
          const cmd = String(m.command ?? '');
          const rawOpts = evt.select_options ?? [];
          const options = rawOpts.map((o) => ({
            value: String(o.value ?? ''),
            label: String(o.label ?? ''),
            description: o.description ? String(o.description) : undefined,
            active: o.active === true,
          }));
          const payload: SelectRequestPayload = {
            command: cmd,
            title: String(m.title ?? cmd),
            options,
          };
          // 通知 App（旧路径，用于需要全局处理的分支）；同时存入会话视图
          onSelectRequestRef.current?.(payload);
          patchView(sid, { inlineOptions: payload });
          return;
        }

        // 待办事项（TodoWrite 工具产生，按会话隔离）
        if (evt.type === 'todo_update' && evt.todo_items != null) {
          patchView(sid, { todoItems: evt.todo_items });
          return;
        }

        // 会话恢复
        if (evt.type === 'web_restore_started') {
          // 视图可能尚未由 web_sessions 建立，先 ensureView 再置 restoring，
          // 避免 patchView 对缺失 sid 静默丢弃导致恢复加载态不生效
          ensureView(sid);
          patchView(sid, { restoring: true });
          return;
        }
        if (evt.type === 'web_restore_completed') {
          // 首个会话内容呈现完成：首帧引导结束，解除遮罩
          setBootstrapping(false);
          // 新建会话等待结束（无论完成的是否为目标会话，用户可能中途切走）
          if (awaitingNewTimerRef.current) {
            clearTimeout(awaitingNewTimerRef.current);
            awaitingNewTimerRef.current = null;
          }
          setAwaitingNewSession(false);
          const items = stripReplayItems((evt.items ?? []).filter((i) => !(i.role === 'user' && i.is_command)));
          // 只合并会话专属键：全局键（model/effort 等）由 state_snapshot 权威驱动，
          // 避免恢复快照影子化后续全局设置变更
          const restoreState = evt.state ?? {};
          const sessionStatus: Record<string, unknown> = {};
          for (const key of Object.keys(restoreState)) {
            if (SESSION_STATUS_KEYS.has(key)) sessionStatus[key] = restoreState[key];
          }
          // 切入正在运行的后台会话时，快照只有引擎已写入的历史，缺少当前流和工具进度。
          const running = restoreState.phase === 'thinking' || restoreState.phase === 'tool_executing' || restoreState.phase === 'awaiting_input';
          const liveStart = running ? view.liveTurnStartIndex : null;
          let restoredItems = items;
          let restoredStart: number | null = null;
          let calls: PendingToolCall[] = [];
          if (liveStart !== null) {
            const live = view.items.slice(liveStart);
            const first = live[0];
            if (view.materialized) {
              restoredItems = view.items;
              restoredStart = liveStart;
            } else {
              // 快照可能已包含本行 user 或 tool，按最后一个 user/工具 ID 对齐同一后缀。
              let at = -1;
              if (first?.role === 'user' && view.liveUserTurn != null) {
                let turn = Number(evt.first_loaded_turn ?? 1) - 1;
                at = items.findIndex((item) => item.role === 'user' && ++turn === view.liveUserTurn);
              } else {
                for (let i = items.length - 1; i >= 0; i--) {
                  const item = items[i]!;
                  if (first?.role === 'tool' && item.role === 'tool' && item.tool_use_id === first.tool_use_id) { at = i; break; }
                  if (first?.role === 'assistant' && item.role === 'assistant' && item.text === first.text && item.reasoning === first.reasoning) { at = i; break; }
                  if (item.role === 'user') break;
                }
              }
              const prefix = at < 0 ? items : items.slice(0, at);
              restoredItems = [...prefix, ...live];
              restoredStart = prefix.length;
            }
            calls = view.pendingToolCalls;
          } else {
            discardBuffer(sid);
            optimisticUserRef.current[sid] = null;
            if (running) {
              // 重连发生在执行中时，快照可有已开始但尚无结果的工具。复用它的真实锚。
              let lastUser = items.length - 1;
              while (lastUser >= 0 && items[lastUser]!.role !== 'user') lastUser--;
              const tail = items.slice(lastUser + 1);
              const done = new Set(tail.filter((i) => i.role === 'tool_result').map((i) => i.tool_use_id));
              for (const [offset, item] of tail.entries()) {
                if (item.role !== 'tool' || !item.tool_use_id || done.has(item.tool_use_id)) continue;
                restoredStart ??= lastUser + 1 + offset;
                calls.push({ tool_name: item.tool_name ?? 'tool', tool_use_id: item.tool_use_id, tool_input: item.tool_input });
              }
            }
          }
          patchView(sid, {
            items: restoredItems, liveTurnStartIndex: restoredStart, pendingToolCalls: calls,
            queue: evt.web_queue ?? [],
            retryStatus: null, compactionMessage: null,
            ...(liveStart === null ? { assistantBuffer: '', streamingReasoning: '', reasoningStreaming: false, terminatedTurns: [] } : {}),
            busy: running ? 'line' : false,
            materialized: true,
            restoring: false,
            status: sessionStatus,
            turnOutline: (evt.turn_outline as TurnOutlineEntry[] | null | undefined) ?? null,
            firstLoadedTurn: liveStart !== null && view.materialized ? view.firstLoadedTurn : Math.max(1, Number(evt.first_loaded_turn ?? 1) || 1),
            loadingHistory: false,
            // 恢复载荷携带会话所属工作区目录（多目录分组与目录按钮展示依据）
            ...(typeof restoreState.cwd === 'string' && restoreState.cwd ? { cwd: restoreState.cwd } : {}),
          });
          // 恢复完成：清除超时兜底定时器
          const restoreTimer = restoreTimersRef.current[sid];
          if (restoreTimer) {
            clearTimeout(restoreTimer);
            delete restoreTimersRef.current[sid];
          }
          if (evt.web_error) {
            pushStatic(sid, { role: 'system', text: `恢复会话失败: ${evt.web_error}` });
          }
          // 激活期望的会话：
          // 1. 用户通过 activateSession/newSession 发起且尚未切换（pendingActivateRef 匹配）
          // 2. 当前活跃视图已失效（如删除当前会话后后端原子化新建的会话）
          const currentView = activeSessionIdRef.current
            ? viewsRef.current[activeSessionIdRef.current]
            : undefined;
          const shouldActivate = pendingActivateRef.current === sid
            || pendingActivateRef.current === '__new__'
            || currentView === undefined
            // 断线重连后后端活跃会话可能变化（后端重启场景）：当前活跃视图
            // 尚未物化且没有用户指定的待激活目标时，跟随后端恢复的会话，
            // 避免停留在无法物化的空视图上
            || (pendingActivateRef.current === null && !currentView?.materialized);
          if (shouldActivate) {
            pendingActivateRef.current = null;
            activeSessionIdRef.current = sid;
            setActiveSessionId(sid);
          }
          return;
        }

        // 历史轮次分页（长会话导航跳转"尚未载入"轮次的数据源）：
        // 条目前插到当前转录，头部边界前移
        if (evt.type === 'web_history') {
          const page = evt.web_history;
          const view = viewsRef.current[sid];
          if (!view || !page) {
            return;
          }
          // 大纲已被作废（rewind/compact/clear 后的迟到响应）：该页基于
          // 旧转录计算，前插会污染重置后的转录——直接丢弃
          if (!view.turnOutline) {
            patchView(sid, { loadingHistory: false });
            return;
          }
          if (page.error || !Array.isArray(page.items) || page.items.length === 0 || page.first_turn == null) {
            patchView(sid, { loadingHistory: false });
            if (page.error) {
              pushStatic(sid, { role: 'system', text: `加载历史轮次失败: ${page.error}` });
            }
            return;
          }
          const firstTurn = Math.max(1, Number(page.first_turn) || 1);
          if (firstTurn >= view.firstLoadedTurn) {
            patchView(sid, { loadingHistory: false });
            return;
          }
          const newItems = stripReplayItems(
            (page.items as TranscriptItem[]).filter((i) => !(i.role === 'user' && i.is_command)));
          const pageTurns = Math.max(1, newItems.filter((i) => i.role === 'user').length);
          // 新页尾部与现有头部的重叠轮数（迟到/重复响应兜底）：
          // 截掉被覆盖的头部轮，再前插新页，保证轮序不重复
          const overlap = Math.max(0, firstTurn + pageTurns - (view.firstLoadedTurn ?? 1));
          const prefix = overlap ? newItems.slice(0, countLeadingTurnItems(newItems, pageTurns - overlap)) : newItems;
          patchView(sid, {
            items: [...prefix, ...view.items],
            liveTurnStartIndex: view.liveTurnStartIndex === null ? null : prefix.length + view.liveTurnStartIndex,
            firstLoadedTurn: firstTurn,
            loadingHistory: false,
          });
          return;
        }

        // rewind 被回退的 user 消息：回填输入框（转录已由 replace_transcript 刷新）
        if (evt.type === 'session_rewind' && evt.restored_text != null) {
          optimisticUserRef.current[sid] = null;
          if (sid === activeSessionIdRef.current) onRewindRestoredRef.current?.(evt.restored_text, evt.restored_images ?? []);
          return;
        }

        // 会话级错误 → 转录
        if (evt.type === 'error') {
          // 行任务期间发生错误：收尾时按终止轮处理（过程块不自动折叠）。
          // 仅归属本会话的错误计入——无 session_id 的全局错误会经
          // routeSessionId 回落到活跃会话，不能误标其正常结束的轮次
          if (evt.session_id === sid && evt.message !== 'Session is busy') {
            lineHadErrorRef.current[sid] = true;
          }
          // 重试耗尽的最终失败同样结束重连指示
          if (view.retryStatus) patchView(sid, { retryStatus: null });
          const pendingSubmit = submittedLinesRef.current[sid] ?? 0;
          const optimistic = optimisticUserRef.current[sid];
          // 提交被后端拒绝（如图片签名/大小校验失败）：回滚乐观消息与 busy，
          // 否则输入框卡在停止态。正常流错误在回执后 optimistic 已清空，不会命中。
          if (evt.session_id && evt.message !== 'Session is busy' && optimistic && pendingSubmit > 0) {
            const remaining = --submittedLinesRef.current[sid]!;
            delete optimisticUserRef.current[sid];
            patchView(sid, {
              items: view.items.filter(i => i !== optimistic),
              liveTurnStartIndex: null,
              busy: remaining ? 'line' : false,
            });
          } else if (evt.session_id && evt.message === 'Session is busy' && pendingSubmit) {
            const remaining = --submittedLinesRef.current[sid]!;
            if (optimistic) {
              delete optimisticUserRef.current[sid];
              patchView(sid, { items: view.items.filter((i) => i !== optimistic), liveTurnStartIndex: null,
                busy: remaining ? 'line' : false });
            } else if (!remaining && view.liveTurnStartIndex === null) {
              patchView(sid, { busy: false });
            }
          }
          // 无归属的侧栏错误不会打断或拆开模型回复。
          if (!evt.session_id || evt.message === 'Session is busy') {
            onCommandResultRef.current?.(evt.message ?? 'unknown error', 'error');
          } else {
            commitAssistant(sid);
            pushStatic(sid, { role: 'system', text: `error: ${evt.message ?? 'unknown error'}` });
          }
          // 挂起的 fork 自动激活一并取消：fork 失败时若不清除，下一次
          // 自发的 web_restore_completed 会把用户拽到错误的会话
          if (pendingActivateRef.current === '__new__' && sid === activeSessionIdRef.current) {
            pendingActivateRef.current = null;
          }
          return;
        }

        // 后台 agent 状态提示（会话级：思考指示器展示，避免多会话串台）
        if (evt.type === 'bg_agent_status') {
          patchView(sid, { bgAgentLabel: evt.message ?? null });
          return;
        }
      }

      // === 全局事件（无会话路由）===

      if (evt.type === 'web_sessions') {
        // 列表基础信息（value/label/cwd）以后端推送为准；
        // busy/phase/active 由前端本地实时驱动（见下方 sessions 暴露），
        // 此处仅存储原始列表供 label 同步与视图兜底初始化。
        const items = (evt.web_sessions ?? []).map((o) => ({
          value: String(o.id ?? ''),
          label: String(o.label ?? ''),
          busy: o.busy === true,
          phase: o.phase ?? 'idle',
          active: o.active === true,
          cwd: String(o.cwd ?? ''),
          createdAt: Number(o.created_at ?? 0),
          turnCount: Number(o.turn_count ?? 0),
          summary: String(o.summary ?? ''),
          title: String(o.title ?? ''),
        }));
        sessionListRef.current = items;
        setSessionList(items);
        // 同步各会话视图的静态信息：busy 不覆盖本地实时状态
        // （本地 busy 由 assistant_delta/tool_started/line_complete 事件驱动，
        //  后端推送只在行任务结束/切换时发生，存在明显延迟）；
        // 未 materialized 的新建视图用后端 busy 兜底初始化。
        const viewPatch: Record<string, SessionViewState> = { ...viewsRef.current };
        for (const item of evt.web_sessions ?? []) {
          const id = String(item.id ?? '');
          const view = viewPatch[id];
          if (view) {
            if (!view.materialized && !view.busy) {
              view.busy = item.busy === true ? 'line' : false;
            }
            view.phase = item.phase ?? view.phase;
            view.inMemory = item.in_memory !== false;
            view.label = item.label ?? view.label;
            if (item.cwd) view.cwd = item.cwd;
            // 会话级上下文与用量随列表推送，输入框圆环和浮层共用当前会话快照
            const statusPatch: Record<string, unknown> = {};
            for (const field of SESSION_STATUS_FIELDS) {
              if (item[field] !== undefined) statusPatch[field] = item[field];
            }
            if (Object.keys(statusPatch).length > 0) {
              view.status = { ...view.status, ...statusPatch };
            }
          }
        }
        viewsRef.current = viewPatch;
        setSessionViews(viewPatch);
        // 活跃会话：仅当本地尚无活跃会话（首次连接/重连）时采用后端权威；
        // 本地切换会话是纯前端操作，后端推送的 active 不代表用户当前视图。
        if (evt.active_session_id) {
          const sid = evt.active_session_id;
          ensureView(sid);
          const hasLocalActive = activeSessionIdRef.current != null
            && viewsRef.current[activeSessionIdRef.current] != null;
          if (!hasLocalActive) {
            activeSessionIdRef.current = sid;
            setActiveSessionId(sid);
          }
          // 后端已淘汰（in_memory=false）的活跃会话视图：标记需重新恢复
          const view = viewsRef.current[sid];
          if (view && !view.materialized) {
            view.restoring = true;
          }
        }
        return;
      }
      if (evt.type === 'web_setting_changed') {
        // 单项设置变更：合并到全局 status，前端工具栏读 status 字段即时更新
        const key = evt.setting_key;
        const value = evt.setting_value;
        if (key && value !== undefined && value !== null) {
          setStatus((s) => ({ ...s, [key]: value }));
        }
        return;
      }
      if (evt.type === 'web_models') {
        // 后端推送的模型选项，更新 modelOptions（含 active 态）
        const opts = (evt.web_models ?? []).map((o) => ({ value: String(o.value ?? ''), label: String(o.label ?? ''), active: o.active === true }));
        setModelOptions(opts);
        setModelSwitching(false); // 模型切换完成，清除加载态
        return;
      }
      if (evt.type === 'web_resources') {
        // 后端推送的资源快照，结构化更新（废弃旧的文本正则解析）；
        // cwd 标记资源所属工作区（右栏按目录联动的依据）
        const res = evt.web_resources;
        if (!res) return;
        // 目录归属守卫：快速多次切换会话/目录时，前序会话的迟到 web_resources
        // 会覆盖当前会话数据。仅当响应 cwd 与当前活跃会话目录一致（或无法判断
        // 目录时放宽）才应用，否则丢弃，避免"残留上一个会话状态"
        const active = activeSessionIdRef.current
          ? viewsRef.current[activeSessionIdRef.current]
          : undefined;
        if (evt.cwd && active?.cwd && evt.cwd !== active.cwd) return;
        setSkills((res.skills as SkillSnapshot[]) ?? []);
        setSlashCommands(res.slash_commands ?? []);
        setPlugins((res.plugins as PluginSnapshot[]) ?? []);
        setRules((res.rules as RuleSnapshot[]) ?? []);
        setMcpServers((res.mcp_servers as McpServerSnapshot[]) ?? []);
        setHookEntries(res.hooks ?? []);
        setResourcesCwd(evt.cwd ?? null);
        return;
      }
      if (evt.type === 'web_module_toggle_error') {
        // 模块启停失败属于一次设置面板操作，保留当前对话的流式内容和运行状态。
        if (evt.message) onCommandResultRef.current?.(evt.message, 'error');
        return;
      }
      if (evt.type === 'browser_state') {
        // 内置浏览器状态（右栏浏览器区块 + 预览卡片顶栏标签页对账）
        const next = (evt.browser as BrowserState) ?? null;
        setBrowserState(next);
        if (next?.open === true) clearBrowserStarting();
        syncBrowserPreviewTabs(next);
        return;
      }
      if (evt.type === 'browser_frame') {
        // 浏览器画面帧只写入稳定的外部 store，不触发会话 Hook / App 整树重渲染。
        // 预览叶子组件通过 useSyncExternalStore 订阅，按帧更新自己的 img。
        const frame = (evt.frame as BrowserFrame) ?? null;
        browserFrameStore.set(frame);
        // 自动跟随：仅 agent 工具操作产生的帧（source='tool'）才把预览卡片
        // 切到对应浏览器标签页。面板补拍（加载完成回调、onNavigated 抓帧等）
        // 不抢前台——否则用户切到本地文件后，慢页加载完会把标签页抢回浏览器
        const tabId = frame?.tab_id;
        if (frame?.source === 'tool' && tabId) {
          const key = `browser|${tabId}`;
          const present = previewTabsRef.current.some((tb) => tb.key === key);
          if (present && activePreviewKeyRef.current !== key) {
            setActivePreviewKey(key);
          }
        }
        return;
      }
      if (evt.type === 'browser_pick_result') {
        // 元素拾取结果（选择器模式）
        const payload = evt.pick as BrowserPickResult | { error: string } | undefined;
        browserPickSeqRef.current += 1;
        if (payload && 'error' in payload) {
          setBrowserPick({ seq: browserPickSeqRef.current, pick: null, error: payload.error });
        } else if (payload) {
          setBrowserPick({ seq: browserPickSeqRef.current, pick: payload as BrowserPickResult, error: '' });
        }
        return;
      }
      if (evt.type === 'web_execution_events') {
        const sid = evt.session_id || activeSessionIdRef.current;
        const toolUseId = evt.tool_use_id;
        const incoming = (evt.execution_events as ExecutionEvent[]) ?? [];
        if (sid && toolUseId) {
          const key = `${sid}|${toolUseId}`;
          const existing = executionEventsRef.current[key] ?? [];
          // 服务端侧车通常更完整；本地已收到更多实时事件时保留本地。
          // 条数相同且末条一致时跳过 setState，避免轮询空转造成的整树重渲染。
          const sameCount = incoming.length === existing.length;
          const sameTail = sameCount
            && JSON.stringify(incoming[incoming.length - 1] ?? null)
              === JSON.stringify(existing[existing.length - 1] ?? null);
          if (!sameTail && incoming.length >= existing.length) {
            const next = { ...executionEventsRef.current, [key]: incoming };
            executionEventsRef.current = next;
            setExecutionEvents(next);
          }
        }
        return;
      }
      if (evt.type === 'web_agent_tasks') {
        // 智能体与后台任务（随会话隔离）：归属活跃会话或未标记时应用
        const sid = evt.session_id;
        if (!sid || !activeSessionIdRef.current || sid === activeSessionIdRef.current) {
          setAgentTasks((evt.web_agent_tasks as AgentTaskItem[]) ?? []);
        }
        return;
      }
      if (evt.type === 'web_task_output') {
        // 后台任务详情（任务卡片数据源）：按 task_id 落位并结束标签页加载态。
        // 归属校验与任务列表一致：迟到响应不得覆盖当前会话的同名条目。
        const taskId = evt.task_id;
        const sid = evt.session_id;
        if (!taskId) return;
        if (sid && activeSessionIdRef.current && sid !== activeSessionIdRef.current) return;
        // 标签页已关闭：丢弃迟到响应，不写入缓存（避免只增不减）
        const key = `task|${taskId}`;
        if (!previewTabsRef.current.some((tb) => tb.key === key)) return;
        setTaskOutputs((prev) => ({ ...prev, [taskId]: evt.web_task_output ?? null }));
        applyPreviewTabs(previewTabsRef.current.map(
          (tb) => (tb.key === key ? { ...tb, loading: false } : tb),
        ));
        return;
      }
      if (evt.type === 'web_task_stopped') {
        if (evt.error) onCommandResultRef.current?.(evt.error, 'error');
        requestAgentTasks();
        return;
      }
      if (evt.type === 'web_media_content') {
        const requestId = evt.request_id;
        const resolver = requestId ? mediaRequestsRef.current.get(requestId) : undefined;
        if (resolver && requestId) {
          mediaRequestsRef.current.delete(requestId);
          const payload = evt.web_media_content;
          resolver(payload && !payload.error && payload.data_b64
            ? { mime: payload.mime ?? 'application/octet-stream', data: payload.data_b64 }
            : null);
        }
        return;
      }
      if (evt.type === 'web_session_files') {
        // 会话内修改文件（随会话隔离）：归属活跃会话或未标记时应用，
        // 避免切换会话后迟到响应覆盖新会话的会话文件列表
        const sid = evt.session_id;
        if (!sid || !activeSessionIdRef.current || sid === activeSessionIdRef.current) {
          setSessionFiles((evt.web_session_files as SessionFileItem[]) ?? []);
        }
        setSessionFilesLoading(false);
        return;
      }
      if (evt.type === 'web_file_tree') {
        // 目录单层条目（懒加载）；按事件携带目录归位。
        // 无论归属是否匹配都清理该目录的加载态，避免 cwd-guard 丢弃路径
        // （切换目录后的迟到响应）泄漏 loading 导致 Files 区块永久加载中
        const tree = evt.web_file_tree;
        if (tree) {
          const dir = tree.path ?? '';
          fileTreeLoadingRef.current.delete(dir);
          setFileTreeLoadingPaths((prev) => prev.filter((p) => p !== dir));
          if (!evt.cwd || !resourcesCwdRef.current || evt.cwd === resourcesCwdRef.current) {
            setFileTree((prev) => ({ ...prev, [dir]: tree.entries ?? [] }));
          }
        }
        return;
      }
      if (evt.type === 'web_git_status') {
        // Git 状态快照；迟到响应按 cwd 丢弃，同上
        const snap = evt.web_git_status;
        if (snap && (!evt.cwd || !resourcesCwdRef.current || evt.cwd === resourcesCwdRef.current)) {
          setGitStatus(snap);
        }
        setGitLoading(false);
        return;
      }
      if (evt.type === 'web_file_mentions') {
        // @ 提及补全候选：requestId 不匹配的迟到响应由 PromptInput 侧丢弃；
        // @ 仅展示会话与文件。旧后端可能仍附带 skills，忽略该分区。
        const payload = evt.web_file_mentions;
        if (payload) {
          const result = {
            requestId: evt.request_id ?? '',
            query: payload.query,
            candidates: fileMentionChoices(payload),
          };
          // 逐监听器隔离异常：单个订阅方抛错不中断其余分发与消息处理
          for (const cb of fileMentionListenersRef.current) {
            try {
              cb(result);
            } catch (exc) {
              console.error('file mention listener failed:', exc);
            }
          }
        }
        return;
      }
      if (evt.type === 'web_file_content') {
        // 文件预览载荷（error 字段非空表示读取失败）；按键（kind|path）
        // 精确关联到对应标签页（内容/diff 两视图各自独立成 tab）。
        // diff 视图读取失败（路径无效/超出工作区/非 Git 仓库等）时原地
        // 降级为内容视图重读一次：内容视图失败则照常显示错误，不再循环
        const payload = evt.web_file_content;
        const key = `${payload?.kind === 'diff' ? 'diff' : 'content'}|${payload?.path ?? ''}`;
        const tab = payload ? previewTabsRef.current.find((tb) => tb.key === key) : undefined;
        if (payload && tab) {
          if (tab.kind === 'diff' && payload.error) {
            const contentKey = `content|${tab.path}`;
            const tabs = previewTabsRef.current;
            if (tabs.some((tb) => tb.key === contentKey)) {
              // 内容 tab 已存在：丢弃 diff tab、直接激活已有内容 tab，避免重复
              applyPreviewTabs(tabs.filter((tb) => tb.key !== key));
              setActivePreviewKey((cur) => (cur === key ? contentKey : cur));
            } else {
              applyPreviewTabs(tabs.map((tb) => (
                tb.key === key ? { ...tb, key: contentKey, kind: 'content', payload: null, loading: true } : tb
              )));
              setActivePreviewKey((cur) => (cur === key ? contentKey : cur));
              sendRaw({ type: 'web_read_file', path: tab.path, session_id: activeSessionIdRef.current ?? undefined });
            }
          } else {
            applyPreviewTabs(previewTabsRef.current.map((tb) => (
              tb.key === key ? { ...tb, payload, loading: false } : tb
            )));
          }
        }
        return;
      }
      if (evt.type === 'web_workspaces') {
        // 工作区列表（默认目录在首位；available=false 表示目录已不存在）
        setWorkspaces((evt.web_workspaces ?? []).map((w) => ({
          path: String(w.path ?? ''),
          name: String(w.name ?? ''),
          is_default: w.is_default === true,
          available: w.available !== false,
        })));
        return;
      }
      if (evt.type === 'web_query_result') {
        const payload = evt.web_query_payload;
        // 智能体摘要（viewAgentSummary 发起）：按 request_id 路由到预览面板合成 tab。
        // 并发点击多个条目时每个请求各自落位；标签页已关闭则静默丢弃响应
        // （绝不能落入下面的通用分支，否则任务原文会被当命令 toast 弹出）。
        const pending = evt.web_command === 'agent' && evt.web_request_id
          ? agentViewRef.current.get(evt.web_request_id)
          : undefined;
        if (pending) {
          if (evt.web_request_id) agentViewRef.current.delete(evt.web_request_id);
          const agentKey = agentSummaryTabKey(pending.id);
          const path = `${pending.id} · ${pending.label}`;
          let summaryPayload: FileContentPayload;
          if (evt.web_query_kind === 'text' && typeof payload === 'string' && !evt.is_error) {
            const text = stripTrailingCommandUsage(payload);
            summaryPayload = { path, content: text, size: text.length, truncated: false };
          } else {
            // 查询失败（会话未就绪等）以错误态展示，不冒充正文
            const reason = evt.is_error && typeof payload === 'string' ? payload : 'not_found';
            summaryPayload = { path, error: reason };
          }
          if (previewTabsRef.current.some((tb) => tb.key === agentKey)) {
            applyPreviewTabs(previewTabsRef.current.map((tb) => (
              tb.key === agentKey ? { ...tb, payload: summaryPayload, loading: false } : tb
            )));
          }
          return;
        }
        // 摘要请求已从 Map 淘汰（32 条上限/断连重连）：必须静默丢弃，
        // 否则会落入通用分支把任务原文当命令 toast 弹出（原 bug 的极端复现路径）
        if (evt.web_command === 'agent' && typeof evt.web_request_id === 'string'
          && evt.web_request_id.startsWith('agentview-')) {
          return;
        }
        const owner = sid ? viewsRef.current[sid]?.busy : false;
        const ownsQuery = typeof owner === 'object' && owner.queryId === evt.web_request_id;
        if (evt.web_query_kind === 'text' && typeof payload === 'string') {
          // 所有 B 通道指令的文本结果统一走 toast，不渲染到主会话
          if (payload.trim() && onCommandResultRef.current) {
            onCommandResultRef.current(payload, evt.is_error ? 'error' : 'info');
          }
        } else if (evt.web_query_kind === 'transcript_replace' && Array.isArray(payload)) {
          // compact 可先发文本提示再发替换快照；迟到快照不得覆盖新行。
          if (sid && (ownsQuery || !owner)) replaceTranscript(sid, stripReplayItems(payload as TranscriptItem[]));
        }
        if (sid && ownsQuery) patchView(sid, {
          busy: viewsRef.current[sid]?.lineRunning ? 'line' : false,
        });
        return;
      }

      // === agent 向导响应（全局）===
      if (evt.type === 'agent_wizard_init_response') {
        setAgentWizardTools(evt.tools ?? null);
        setAgentWizardModels(evt.models ?? null);
        return;
      }
      if (evt.type === 'agent_generate_response') {
        // 无活跃请求时（用户已关闭表单）忽略所有迟到响应
        const activeId = agentGenerateRequestIdRef.current;
        if (!activeId) {
          return;
        }
        // 仅处理与当前活跃 request_id 匹配的响应，避免过期响应覆盖新请求状态
        if (evt.request_id && evt.request_id !== activeId) {
          return;
        }
        setAgentGenerateLoading(false);
        if (evt.error) {
          setAgentGenerateError(evt.error);
          setAgentGenerated(null);
        } else if (evt.agent) {
          setAgentGenerateError(null);
          setAgentGenerated(evt.agent);
        }
        // 保留 agentGenerateRequestId 以便表单消费完成后由 clearAgentWizardState 清理
        return;
      }
      if (evt.type === 'agent_wizard_result') {
        setAgentWizardResult({
          success: Boolean(evt.success),
          path: evt.path ?? undefined,
          errors: evt.errors ?? undefined,
          error: evt.error ?? undefined,
        });
        return;
      }

      // === agent 管理（设置表单 AgentsTab）===
      if (evt.type === 'web_agents' && evt.web_agents) {
        setAgentCatalog(evt.web_agents);
        setAgentCatalogLoading(false);
        return;
      }
      if (evt.type === 'web_agent_op_result') {
        setAgentCatalogLoading(false);
        setAgentOpResult({
          op: evt.web_agent_op ?? 'update',
          success: Boolean(evt.success),
          error: evt.error ?? undefined,
        });
        return;
      }

      // === 其他全局事件 ===
      if (evt.type === 'toast' && evt.toast) {
        // toast 通知：转发给 App 做监管判定（界内不打扰）、播放音效、
        // 页面不可见时透传系统级通知。文案由后端本地化，这里原样传递。
        onToastRef.current?.(evt.toast);
        return;
      }
      if (evt.type === 'command_result' && evt.command_result_data) {
        if (evt.command_result_data.suppress_toast === true) return;
        pendingGoalStartingRef.current = false;
        const msg = evt.command_result_data.message ?? '';
        // 检查是否需要抑制显示
        if (suppressCommandResultCountRef.current > 0) {
          suppressCommandResultCountRef.current--;
          return;
        }
        // 通知 App 显示 toast
        if (onCommandResultRef.current) {
          const reqId = evt.command_result_data?.request_id as string | undefined;
          onCommandResultRef.current(msg, evt.command_result_data.type || 'info', reqId);
        }
        return;
      }
      if (evt.type === 'goal_action_result') {
        // GoalBar 操作回执：失败行内显示（成功时后端随 state_snapshot 推送新 goal）
        if (evt.success === false && evt.goal_error) {
          setGoalActionError(evt.goal_error);
        } else if (evt.success === true) {
          setGoalActionError(null);
        }
        return;
      }
      if (evt.type === 'goal_status' && evt.goal_status) {
        pendingGoalStartingRef.current = false;
        // Goal 轮次生命周期：toast 文案完全由后端 i18n 生成（message），
        // 前端直接展示，避免浏览器语言/前端字符串副本影响显示。
        const gs = evt.goal_status;
        const goalSid = evt.session_id ?? activeSessionIdRef.current;
        if (goalSid) {
          const starting = gs.kind === 'starting';
          const verifying = gs.kind === 'verifying';
          patchView(goalSid, starting || verifying
            ? { goalStarting: starting, goalVerifying: verifying }
            : { goalStarting: false, goalVerifying: false });
        }
        if (gs.kind === 'continued' && gs.iteration != null) {
          setStatus((prev) => {
            const goal = (prev.goal as Record<string, unknown> | undefined);
            if (!goal) return prev;
            return { ...prev, goal: { ...goal, continuations: gs.iteration } };
          });
        }
        // 续跑中的状态由 GoalBar/状态快照呈现；仅终态弹 toast，避免启动阶段连续 toast
        if (gs.kind !== 'continued' && gs.kind !== 'verifying' && gs.kind !== 'starting' && gs.message) {
          onCommandResultRef.current?.(gs.message, 'info');
        }
        return;
      }
      if (evt.type === 'swarm_status') {
        if (evt.swarm_teammates != null) setSwarmTeammates(evt.swarm_teammates);
        if (evt.swarm_notifications != null) setSwarmNotifications((prev) => [...prev, ...evt.swarm_notifications!].slice(-20));
        return;
      }
      if (evt.type === 'plan_mode_change' && evt.plan_mode != null) {
        setStatus((s) => ({ ...s, permission_mode: evt.plan_mode }));
        return;
      }
      if (evt.type === 'shutdown') {
        // 后端主动下线：不进入自动重连
        intentionalCloseRef.current = true;
        ws.close();
      }
    }

    return () => {
      ws.onopen = ws.onclose = ws.onerror = ws.onmessage = null;
      intentionalCloseRef.current = true;
      releaseConnectionViews();
      ws.close();
      wsRef.current = null;
    };
  }, [url, reconnectNonce, scheduleReconnect, routeSessionId, ensureView, patchView, getBuffer, flushAssistantDelta, discardBuffer, commitAssistant, finishLine, replaceTranscript, resetAssistantStream, pushLiveUser, pushStatic, sendRaw, refreshRightPanel, syncBrowserPreviewTabs, clearBrowserStarting]);

  // 首次登录配置保存后手动清除 firstLogin 状态（避免再次打开表单仍显示首次登录）
  const clearFirstLogin = useCallback(() => setFirstLogin(false), []);

  return useMemo(() => {
    const view = activeSessionId ? viewsRef.current[activeSessionId] : undefined;
    const resourcesMatchView = !!resourcesCwd && (!view?.cwd || view.cwd === resourcesCwd);
    return {
      // 活跃会话视图
      staticItems: view?.items ?? [],
      liveTurnStartIndex: view?.liveTurnStartIndex ?? null,
      assistantBuffer: view?.assistantBuffer ?? '',
      streamingReasoning: view?.streamingReasoning ?? '',
      status: { ...status, ...(view?.status ?? {}) },
      busy: !!view?.busy,
      goalVerifying: !!view?.goalVerifying,
      goalStarting: !!view?.goalStarting,
      modal: view?.modal ?? null,
      todoItems: view?.todoItems ?? [],
      queue: view?.queue ?? [],
      sendQueueAction,
      pendingToolCalls: view?.pendingToolCalls ?? [],
      reasoningStreaming: view?.reasoningStreaming ?? false,
      retryStatus: view?.retryStatus ?? null,
      compactionMessage: view?.compactionMessage ?? null,
      bgAgentLabel: view?.bgAgentLabel ?? null,
      terminatedTurns: view?.terminatedTurns ?? [],
      restoringSessionId: view?.restoring ? view.id : null,
      setRestoringSessionId: (id: string | null) => {
        if (id) patchView(id, { restoring: true });
      },
      // 全局状态
      tasks, builtinCommands, mcpServers, skills, rules, modelOptions,
      plugins: connected && resourcesMatchView && !awaitingNewSession ? plugins : [],
      hookEntries: connected && resourcesMatchView && !awaitingNewSession ? hookEntries : [],
      slashCommands: view?.cwd && resourcesCwd && view.cwd !== resourcesCwd ? EMPTY_SLASH_COMMANDS : slashCommands,
      agentTasks, fileTree, fileTreeLoadingPaths, gitStatus, gitLoading,
      sessionFiles, sessionFilesLoading,
      turnOutline: view?.turnOutline ?? null,
      firstLoadedTurn: view?.firstLoadedTurn ?? 1,
      loadingHistory: view?.loadingHistory ?? false,
      transcriptReplaceTick: view?.transcriptReplaceTick ?? 0,
      requestHistory, forkSession,
      subscribeFileMentions, requestFileMentions,
      executionEvents, openExecutionTab, requestExecutionEvents,
      taskOutputs, openTaskOutput,
      previewTabs,
      activePreviewKey,
      activePreviewTab: previewTabs.find((tb) => tb.key === activePreviewKey) ?? null,
      activatePreviewTab, closePreviewTab, closeOtherPreviewTabs, closeAllPreviewTabs, switchPreviewTabKind,
      requestFileTree, requestGitStatus, openFilePreview, openPlanPreview, openFileDiff, openBrowserPreview, closeFilePreview,
      requestAgentTasks, stopAgentTask, viewAgentSummary, requestSessionFiles, openSessionFile, readMedia,
      ready, firstLogin, showThinking,
      swarmTeammates, swarmNotifications, connected, connectionError,
      bootstrapping,
      awaitingNewSession,
      modelSwitching, setModelSwitching,
      // 多会话管理
      // busy/phase/active 以本地会话视图实时状态为准（事件驱动，无推送延迟）：
      // busy 由 assistant_delta/tool_started/line_complete 即时驱动；
      // active 以本地切换为准（后端推送的 active 仅用于首次连接初始化）。
      sessions: sessionList.map((s) => {
        const v = viewsRef.current[s.value];
        return {
          ...s,
          busy: v ? !!v.busy : s.busy,
          phase: v?.phase ?? s.phase,
          active: s.value === activeSessionId,
          cwd: v?.cwd || s.cwd,
        };
      }),
      workspaces,
      resourcesCwd,
      activeWorkspaceCwd: view?.cwd || null,
      activeSessionId,
      activateSession,
      newSession,
      requestWorkspaces,
      addWorkspace,
      removeWorkspace,
      requestResources,
      inlineOptions: view?.inlineOptions ?? null,
      setInlineOptions,
      // agent 向导（全局）
      agentWizardTools, agentWizardModels, agentGenerated, agentGenerateLoading,
      agentGenerateError, agentWizardResult,
      sendAgentWizardInit, sendAgentGenerateRequest, sendAgentWizardSubmit, clearAgentWizardState,
      // agent 管理（设置表单 AgentsTab，全局）
      agentCatalog, agentCatalogLoading, agentOpResult,
      requestAgents, updateAgent, deleteAgent, clearAgentOpResult,
      clearFirstLogin,
      deleteSessions, clearModal, setBusyTrue, setGoalStarting,
      requestSelectCommand, setEffortValue, setModelValue,
      sendRequest, stopping: view?.stopping ?? false, sendStop,
      clearStaticItems, optimisticSubmit,
      // GoalBar（活跃视图）
      goalActionError, sendGoalAction, clearGoalActionError,
      // 内置浏览器（右栏浏览器区块）
      browserState, browserFrameStore, browserOpActive, browserStarting, browserPick,
      setOnSelectRequest, setOnCommandResult, setOnUpdateAvailable, setOnRewindRestored,
      setOnToast, setOnRetryFailed,
    };
  }, [
    status, tasks, builtinCommands, slashCommands, mcpServers, skills, plugins, rules, modelOptions,
    agentTasks, fileTree, fileTreeLoadingPaths, gitStatus, gitLoading,
    sessionFiles, sessionFilesLoading,
    browserState, browserFrameStore, browserOpActive, browserStarting, markBrowserOpActive,
    requestHistory, forkSession,
    subscribeFileMentions, requestFileMentions,
    executionEvents, openExecutionTab, requestExecutionEvents,
    taskOutputs, openTaskOutput,
    previewTabs, activePreviewKey,
    activatePreviewTab, closePreviewTab, closeOtherPreviewTabs, closeAllPreviewTabs, switchPreviewTabKind,
    requestFileTree, requestGitStatus, openFilePreview, openPlanPreview, openFileDiff, openBrowserPreview, closeFilePreview,
    requestAgentTasks, stopAgentTask, viewAgentSummary, requestSessionFiles, openSessionFile, readMedia,
    ready, firstLogin, showThinking, swarmTeammates, swarmNotifications,
    connected, connectionError, sessionViews, sessionList, activeSessionId,
    workspaces, resourcesCwd, awaitingNewSession,
    activateSession, newSession, setInlineOptions, patchView,
    requestWorkspaces, addWorkspace, removeWorkspace, requestResources,
    agentWizardTools, agentWizardModels, agentGenerated, agentGenerateLoading,
    agentGenerateError, agentWizardResult,
    sendAgentWizardInit, sendAgentGenerateRequest, sendAgentWizardSubmit, clearAgentWizardState,
    agentCatalog, agentCatalogLoading, agentOpResult,
    requestAgents, updateAgent, deleteAgent, clearAgentOpResult,
    clearFirstLogin, deleteSessions, clearModal, setBusyTrue, setGoalStarting,
    requestSelectCommand, setEffortValue, setModelValue,
    sendRequest, sendStop, clearStaticItems, optimisticSubmit,
    goalActionError, sendGoalAction, clearGoalActionError,
    sendQueueAction,
    setOnSelectRequest, setOnCommandResult, setOnUpdateAvailable, setOnRewindRestored,
    setOnToast, setOnRetryFailed,
    modelSwitching, setModelSwitching,
  ]);
}