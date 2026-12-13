/**
 * @fileoverview 消息气泡组件
 *
 * Web 前端的消息显示组件，支持：
 * - 用户消息（右对齐）
 * - 助手回复（左对齐，支持 Markdown 渲染）
 * - 工具调用结果（可展开/折叠）
 * - 待处理工具调用（带脉冲动画）
 * - 流式回复缓冲区
 *
 * @module MessageBubble
 */

import React, { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  parsePromptWebElementContexts,
  type WebElementContextComposerAttachment,
} from "../lib/webElementContext";
import { GlobeIcon } from "./icons";
import ImageAttachments from "./ImageAttachments";
import { TranscriptMentions } from "../utils/mention";
import MarkdownContent from "./MarkdownContent";
import remarkSuperscript from "../remarkSuperscript";
import { t, type UiLanguage } from "../i18n";
import { useSmoothReveal } from "../hooks/useSmoothReveal";
import { CodeView, DiffView } from "./FileViewerModal";
import { toolDisplayName } from "../utils/toolDisplayName";
import { renderAnsi } from "../utils/ansi";
import { openImagePreview } from "../utils/imagePreview";
import type { TranscriptItem, PendingToolCall } from "../types/protocol";
import { parseToolResultStat } from "../utils/turnGrouping";
import {
  CheckIcon,
  CopyIcon,
  CopyResultIcon,
  CpuIcon,
  FileIcon,
  GitForkIcon,
  PencilIcon,
  RegenerateIcon,
  RewindIcon,
  SearchIcon,
  SendMessageIcon,
  TerminalIcon,
  WrenchIcon,
} from "./icons";

/** 右栏执行详情只用于子智能体；send_message 追问可跳转到目标子智能体的过程。 */
function executionDetailTarget(
  name: string,
  toolUseId: string | undefined,
  structuredOutput?: Record<string, unknown>,
): string | undefined {
  if (name === "agent") return toolUseId;
  if (name === "send_message") {
    // send_message 回执携带目标 agent 的过程侧车工具调用 ID（后端写入
    // metadata → structured_output）；缺失（无法定位目标）时不提供入口
    const target = structuredOutput?.agent_tool_use_id;
    return typeof target === "string" && target ? target : undefined;
  }
  return undefined;
}

/** 工具摘要区图标：按工具类别区分，避免所有工具共用文件图标。 */
function ToolKindIcon({ name, className }: { name: string; className?: string }) {
  const lower = name.toLowerCase();
  const iconClass = className ?? "w-4 h-4";
  if (lower === "agent") return <CpuIcon className={iconClass} />;
  if (lower === "send_message") return <SendMessageIcon className={iconClass} />;
  if (lower === "bash" || lower === "powershell") return <TerminalIcon className={iconClass} />;
  if (lower === "write" || lower === "write_file" || lower === "edit" || lower === "edit_file") {
    return <PencilIcon className={iconClass} />;
  }
  if (lower === "read" || lower === "read_file") return <FileIcon className={iconClass} />;
  if (lower === "grep" || lower === "search" || lower === "glob") {
    return <SearchIcon className={iconClass} />;
  }
  if (lower.startsWith("browser_") || lower === "web_fetch") return <GlobeIcon className={iconClass} />;
  return <WrenchIcon className={iconClass} />;
}

/** 摘要区的小型复制按钮。 */
function CopyMini({ text, label, kind }: { text: string; label: string; kind: "summary" | "result" }) {
  const [copied, setCopied] = useState(false);
  if (!text) return null;
  const Icon = kind === "summary" ? CopyIcon : CopyResultIcon;
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      onClick={(e) => {
        e.stopPropagation();
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1200);
        }).catch(() => undefined);
      }}
      className="shrink-0 w-5 h-5 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors cursor-pointer"
    >
      {copied ? <CheckIcon className="w-3 h-3" /> : <Icon className="w-3 h-3" />}
      <span className="sr-only">{label}</span>
    </button>
  );
}

/** 工具结果卡：摘要区 + 结果区，摘要后跟复制与展开动作。 */
function ToolCard({
  lang,
  name,
  summaryNode,
  copySummary,
  copyResult,
  diffStat,
  isError,
  renderResult,
  hasResult,
  onExpand,
}: {
  lang: UiLanguage;
  name: string;
  summaryNode: React.ReactNode;
  copySummary: string;
  copyResult: string;
  diffStat?: { insertions: number; deletions: number } | null;
  /** 失败结果：摘要图标与结果区按错误色渲染 */
  isError?: boolean;
  renderResult: (wrap: boolean) => React.ReactNode;
  hasResult: boolean;
  onExpand?: () => void;
}) {
  const [wrap, setWrap] = useState(false);
  return (
    <div className="mt-1.5 ml-3.5 overflow-hidden rounded-lg border border-border-light bg-surface-card">
      <div
        className="flex items-center gap-2 px-3 py-2 min-h-[38px]"
        title={capSummary(copySummary)}
      >
        <span className={`shrink-0 ${isError ? "text-danger" : "text-content-secondary"}`}>
          <ToolKindIcon name={name} />
        </span>
        <div className="min-w-0 flex-1 truncate text-sm text-content-secondary">
          {summaryNode}
        </div>
        {diffStat && (diffStat.insertions > 0 || diffStat.deletions > 0) && (
          <span className="shrink-0 font-mono text-[11px] font-bold whitespace-nowrap">
            {diffStat.insertions > 0 && <span className="text-diff-add">+{diffStat.insertions}</span>}
            {diffStat.insertions > 0 && diffStat.deletions > 0 && <span> </span>}
            {diffStat.deletions > 0 && <span className="text-diff-del">-{diffStat.deletions}</span>}
          </span>
        )}
        <CopyMini text={copySummary} label={t(lang, "copy_summary")} kind="summary" />
        <CopyMini text={copyResult} label={t(lang, "copy_result")} kind="result" />
        {hasResult && (
          <button
            type="button"
            title={wrap ? t(lang, "disable_wrap") : t(lang, "enable_wrap")}
            aria-label={wrap ? t(lang, "disable_wrap") : t(lang, "enable_wrap")}
            onClick={(e) => { e.stopPropagation(); setWrap(!wrap); }}
            className="shrink-0 w-5 h-5 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors cursor-pointer"
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M4 6h16M4 11h12a4 4 0 0 1 0 8h-4m3-3-3 3 3 3M4 16h3" />
            </svg>
          </button>
        )}
        {onExpand && (
          <button
            type="button"
            title={t(lang, "view_process")}
            aria-label={t(lang, "view_process")}
            onClick={(e) => { e.stopPropagation(); onExpand(); }}
            className="shrink-0 w-5 h-5 flex items-center justify-center rounded text-content-disabled hover:text-primary hover:bg-black/5 transition-colors cursor-pointer"
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5" />
            </svg>
          </button>
        )}
      </div>
      {hasResult && (
        <div className="border-t border-border-light bg-surface-card-alt">
          {renderResult(wrap)}
        </div>
      )}
    </div>
  );
}

/**
 * MessageBubble 组件属性接口
 */
interface MessageBubbleProps {
  /** 转录项 */
  item: TranscriptItem;
  /** 工具输入映射（用于显示工具调用参数） */
  toolInputMap?: Map<string, Record<string, unknown>>;
  /** 当前 UI 语言 */
  lang?: UiLanguage;
  /** 撤销回调（每条 user 消息均可触发，点击后弹出模式选择） */
  onRewind?: () => void;
  /** 重新生成回调（仅最终 assistant 消息显示） */
  onRegenerate?: () => void;
  /** 分叉会话回调（最终 assistant 消息显示：保留到该轮分叉出新会话） */
  onFork?: () => void;
  /** 是否隐藏思考过程块（reasoning 由上层统一渲染时使用） */
  hideReasoning?: boolean;
  /** 是否显示操作按钮（复制/撤销） */
  showActions?: boolean;
  /** 禁用操作按钮（busy 时禁用撤销/重新生成，复制不受影响） */
  actionsDisabled?: boolean;
  /** 助手气泡底部附加区块（渲染于正文之后、操作按钮之前，如单轮变更条；
   * 元素引用需由调用方 memo 保证，避免破坏本组件 memo） */
  footer?: React.ReactNode;
  /** 打开右栏执行详情（仅子智能体与命令） */
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
}

/**
 * 消息操作按钮组 —— 复制 + 撤销 + 重新生成（hover 时显示）
 *
 * memo 化：text/onRewind/onRegenerate 引用稳定时跳过重渲染
 * （流式 token 更新不会让历史消息的复制/撤销按钮重建）。
 *
 * @param props.text - 待复制文本
 * @param props.lang - UI 语言
 * @param props.onRewind - 撤销回调（可选，user 消息显示）
 * @param props.onRegenerate - 重新生成回调（可选，assistant 消息显示）
 */
const MessageActions = memo(function MessageActions({
  text,
  lang,
  onRewind,
  onRegenerate,
  onFork,
  disabled,
}: {
  text: string;
  lang: UiLanguage;
  onRewind?: () => void;
  onRegenerate?: () => void;
  onFork?: () => void;
  disabled?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const handleCopy = () => {
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    });
  };
  const dis = disabled ? "opacity-30 pointer-events-none" : "cursor-pointer";
  return (
    <div className="flex items-center gap-0.5 mt-1 mr-1 opacity-0 group-hover:opacity-100 transition-opacity duration-150">
      <button
        onClick={handleCopy}
        onMouseDown={(e) => e.preventDefault()}
        className="w-6 h-6 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors cursor-pointer"
        title={copied ? t(lang, "copied") : t(lang, "copy")}
      >
        {copied ? (
          <CheckIcon className="w-[13px] h-[13px]" />
        ) : (
          <CopyIcon className="w-[13px] h-[13px]" />
        )}
      </button>
      {onRewind && (
        <button
          onClick={onRewind}
          onMouseDown={(e) => e.preventDefault()}
          className={`w-6 h-6 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors ${dis}`}
          title={t(lang, "rewind")}
        >
          <RewindIcon className="w-[13px] h-[13px]" />
        </button>
      )}
      {onFork && (
        <button
          onClick={onFork}
          onMouseDown={(e) => e.preventDefault()}
          className={`w-6 h-6 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors ${dis}`}
          title={t(lang, "fork_session")}
        >
          <GitForkIcon className="w-[13px] h-[13px]" />
        </button>
      )}
      {onRegenerate && (
        <button
          onClick={onRegenerate}
          onMouseDown={(e) => e.preventDefault()}
          className={`w-6 h-6 flex items-center justify-center rounded text-content-disabled hover:text-content-primary hover:bg-black/5 transition-colors ${dis}`}
          title={t(lang, "regenerate")}
        >
          <RegenerateIcon className="w-[13px] h-[13px]" />
        </button>
      )}
    </div>
  );
});

/**
 * 消息气泡组件
 *
 * 根据消息角色类型渲染不同的消息样式。
 *
 * memo 化：流式输出期间 staticItems 中未变化的 item 引用保持稳定，
 * 已渲染过的历史消息不会因每次 token 更新而重新解析 markdown。
 *
 * @param props - 组件属性
 * @returns 返回消息气泡的 JSX 元素
 */
/**
 * 拾取元素上下文卡片（对话中美化渲染，替代裸字段文本）
 *
 * 每个拾取元素一张卡：Globe 图标 + 可访问名/文本标题 + tag·role 元信息 +
 * 页面标题/URL；与 composer pill 的详情行同源字段。
 */
function WebElementContextCards({
  contexts,
}: {
  contexts: readonly WebElementContextComposerAttachment[];
}) {
  return (
    <div className="mt-1.5 flex w-full flex-col gap-1.5">
      {contexts.map((ctx, index) => (
        <div
          key={ctx.id || index}
          className="flex w-full items-start gap-2 rounded-lg border border-border-light bg-surface-card-alt px-2.5 py-2 text-left"
        >
          <GlobeIcon className="mt-0.5 w-4 h-4 shrink-0 text-content-disabled" />
          <div className="min-w-0 flex-1">
            <div className="truncate text-xs font-medium text-content-primary">
              {ctx.accessibleName || ctx.text || ctx.selector || ctx.tagName.toLowerCase()}
            </div>
            <div className="truncate font-mono text-[11px] text-content-disabled">
              {[ctx.tagName.toLowerCase(), ctx.role ? `role=${ctx.role}` : null]
                .filter(Boolean)
                .join(" · ")}
            </div>
            <div className="truncate text-[11px] text-content-disabled">
              {ctx.pageTitle || ctx.pageUrl}
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}

function MessageBubble({
  item,
  toolInputMap,
  lang = "zh-CN",
  onRewind,
  onRegenerate,
  onFork,
  hideReasoning,
  showActions = true,
  actionsDisabled,
  footer,
  onOpenExecution,
}: MessageBubbleProps) {
  if (item.role === "user") {
    // 拾取元素块（# Web page elements:）单独美化渲染，正文走原纯文本路径
    const { visibleContent, webElementContexts } = parsePromptWebElementContexts(item.text, {
      workspacePath: "__chat__",
    });
    return (
      <div className="flex justify-end py-1 group">
        <div className="flex flex-col items-end max-w-[min(82%,64ch)]">
          {/* overflow-wrap:anywhere（而非 break-words）：断点计入 min-content，
              长文件名等无空格长串在容器边界强制折行、不撑破最大宽度；
              break-word 的断点不参与 min-content 计算，flex 下容器会被
              最长串撑到超宽后才换行 */}
          {visibleContent && (
            <div className="bg-surface-card-alt border border-border-light rounded-lg px-3 py-2 text-sm text-content-primary whitespace-pre-wrap [overflow-wrap:anywhere] select-text">
              <TranscriptMentions text={visibleContent} references={item.slash_references} />
            </div>
          )}
          <ImageAttachments images={item.images ?? []} lang={lang ?? "zh-CN"} />
          {webElementContexts.length > 0 && (
            <WebElementContextCards contexts={webElementContexts} />
          )}
          {showActions && (
            <MessageActions
              text={item.text}
              lang={lang}
              onRewind={onRewind}
              disabled={actionsDisabled}
            />
          )}
        </div>
      </div>
    );
  }

  if (item.role === "assistant") {
    const reasoning =
      !hideReasoning && item.reasoning ? (
        <ThinkingBlock text={item.reasoning} lang={lang} />
      ) : null;
    return (
      <div className="py-1 group">
        {reasoning}
        {/* overflow-wrap:anywhere：长路径/无空格长 token 在窄容器（文件预览挤占后）
            强制折行，避免把聊天容器撑出横向滚动条（滚动条交叉处出现角块） */}
        <div className="text-content-primary text-sm prose max-w-full select-text [overflow-wrap:anywhere]">
          <MarkdownContent
            text={item.text}
            lang={lang ?? "zh-CN"}
            remarkPlugins={[remarkSuperscript]}
          />
        </div>
        {footer}
        {showActions && (
          <MessageActions
            text={item.text}
            lang={lang}
            onRegenerate={onRegenerate}
            onFork={onFork}
            disabled={actionsDisabled}
          />
        )}
      </div>
    );
  }

  if (item.role === "tool_result") {
    const toolInput =
      (item.tool_use_id && toolInputMap?.get(item.tool_use_id)) ||
      item.tool_input;
    return (
      <ToolResultBubble
        name={item.tool_name || "tool"}
        text={item.text}
        isError={item.is_error}
        toolInput={toolInput}
        structuredOutput={item.structured_output}
        media={item.media}
        lang={lang}
        toolUseId={item.tool_use_id}
        onOpenExecution={onOpenExecution}
      />
    );
  }

  if (item.role === "tool") {
    return null;
  }

  // plan 角色由 ModalCard 专门展示，不在对话流中重复显示
  if (item.role === "plan") {
    return null;
  }

  return (
    <div className="py-1 text-xs text-content-disabled italic">
      {item.text}
    </div>
  );
}

/**
 * memo 化导出：item 引用稳定时（流式期间历史消息）跳过重渲染，
 * 避免每次 token 更新都重新执行 ReactMarkdown 解析与代码高亮。
 */
export default memo(MessageBubble);

/**
 * 判断文本是否为统一 diff（unified diff）格式
 *
 * 仅当出现 diff 结构标记（@@ 块头、--- 与 +++ 文件头成对）时才判定为 diff，
 * 避免把普通文本（如无序列表、bash 输出）误染成红/绿色。
 */
function isUnifiedDiffText(text: string): boolean {
  const lines = text.split(/\r?\n/);
  let hasFrom = false;
  let hasTo = false;
  for (const line of lines) {
    const trimmed = line.trimStart();
    if (/^@@\s+-\d+/.test(trimmed)) return true;
    if (trimmed.startsWith("--- ")) hasFrom = true;
    else if (trimmed.startsWith("+++ ")) hasTo = true;
    if (hasFrom && hasTo) return true;
  }
  return false;
}

/**
 * 工具结果气泡组件
 *
 * 显示工具执行结果，支持展开/折叠查看详情。
 *
 * 完成态默认折叠（标题行 + 摘要）；展开后先显示执行期间保留的流式进度
 * （agent 子任务的思考过程——仅供人查看，不进入 LLM 上下文），再显示
 * 工具结果正文。流式阶段由 PendingToolBubble 展示同一份进度，完成后无缝衔接。
 *
 * 结果正文对 edit 等统一 diff 文本按新增/删除行着色；含 ANSI 转义码时
 * 仍走 renderAnsi，避免冲突。
 *
 * memo 化：历史工具结果的 text/name/toolInput 引用稳定时跳过重渲染。
 *
 * @param props - 组件属性
 * @param props.name - 工具名称
 * @param props.text - 结果文本
 * @param props.isError - 是否为错误结果
 * @param props.toolInput - 工具输入参数
 */
export const ToolResultBubble = memo(function ToolResultBubble({
  name,
  text,
  isError,
  toolInput,
  structuredOutput,
  media,
  lang = "zh-CN",
  toolUseId,
  onOpenExecution,
}: {
  name: string;
  text: string;
  isError?: boolean;
  toolInput?: Record<string, unknown>;
  structuredOutput?: Record<string, unknown>;
  /** 附带媒体（browser_screenshot 等工具的截图；图片网格展示） */
  media?: { mime: string; data: string };
  /** UI 语言 */
  lang?: UiLanguage;
  /** 工具调用 ID（仅子智能体与命令提供详情入口） */
  toolUseId?: string;
  /** 打开右栏执行详情 */
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
}) {
  const [open, setOpen] = useState(false);
  // summarizeInput 用原名做大小写不敏感匹配，显示名用映射后的友好名
  const summary = summarizeInput(name, toolInput, name);
  // agent 工具根据 subagent_type 动态显示类型名，其他工具使用映射表
  const displayName =
    name === "agent" && toolInput
      ? getAgentDisplayName(toolInput)
      : toolDisplayName(name);
  // 行摘要用完整参数，截断由容器宽度决定（见 inlineSummary）
  const rowSummary = toolInput && Object.keys(toolInput).length > 0
    ? inlineSummary(name, toolInput, displayName)
    : "";
  // 统一 diff 且无 ANSI 转义码时按行着色渲染
  const isDiff =
    !!text && !isError && !text.includes("\x1b[") && isUnifiedDiffText(text);
  const diffStat =
    !isError && (name === "edit_file" || name === "write_file")
      ? parseToolResultStat(text ?? "", structuredOutput)
      : null;
  // 写入结果展示为全新增 diff；编辑缺少统一 diff 时用替换内容构造。
  const filePath = String(toolInput?.file_path || toolInput?.path || "");
  const writeContent = name === "write_file" && !isError
    ? (typeof toolInput?.content === "string"
        ? toolInput.content
        : (isDiff ? null : text.replace(/^Created[^\n]*\n+/, "")))
    : null;
  const oldString = name === "edit_file" && !isError && typeof toolInput?.old_string === "string"
    ? toolInput.old_string
    : null;
  const newString = name === "edit_file" && !isError && typeof toolInput?.new_string === "string"
    ? toolInput.new_string
    : null;
  const synthesizedDiff = writeContent !== null
    ? [
        `--- /dev/null`,
        `+++ ${filePath || "file"}`,
        `@@ -0,0 +1,${writeContent.split(/\r?\n/).length} @@`,
        ...writeContent.split(/\r?\n/).map((line) => `+${line}`),
      ].join("\n")
    : oldString !== null && newString !== null
      ? (() => {
          const oldLines = oldString.split(/\r?\n/);
          const newLines = newString.split(/\r?\n/);
          return [
            `--- ${filePath || "file"}`,
            `+++ ${filePath || "file"}`,
            `@@ -1,${oldLines.length} +1,${newLines.length} @@`,
            ...oldLines.map((line) => `-${line}`),
            ...newLines.map((line) => `+${line}`),
          ].join("\n");
        })()
      : null;
  // 优先使用真实 unified diff；缺失时才用参数构造预览
  const resultText = isDiff ? text : (synthesizedDiff ?? text);
  const resultIsDiff = isDiff || (!!synthesizedDiff && !isError);
  const isAgent = name === "agent";
  // 「查看过程」目标：agent 用自身调用 ID；send_message 用回执携带的目标
  // agent 工具调用 ID（打开目标子智能体的右栏执行详情）。标签页标题同样
  // 用回执携带的目标任务名——send_message 自身的参数摘要（to=xxx）会
  // 让标签页显示成寻址参数而不是 agent 的真实名称
  const processToolId = executionDetailTarget(name, toolUseId, structuredOutput);
  const processTitle = name === "send_message"
    && typeof structuredOutput?.agent_title === "string"
    && structuredOutput.agent_title.trim()
    ? structuredOutput.agent_title.trim()
    : (summary || displayName);
  const agentText = isAgent ? text.replace(/^Agent '[^\n]*\n+/, '') : text;
  // 卡片摘要只展示位置/参数，不重复工具名，也不做灰体缩小
  const summaryText = fullInputSummary(name, toolInput, summary || displayName);
  // 卡片头部/悬浮提示做大段参数上限，复制仍用完整文本（copySummary）
  const summaryNode = <span className={isError ? "text-danger" : "text-content-primary"}>{capSummary(summaryText)}</span>;
  // read 结果去掉工具自带行号，交给 CodeView 统一渲染
  const readContent = name === "read_file" || name === "read"
    ? text.split(/\r?\n/).map((line) => line.replace(/^\s*\d+\t/, "")).join("\n")
    : text;
  // 保留 Read 工具的真实起始行号（offset > 0 时不能从 1 重新编号）
  const readStartLine = (() => {
    const match = text.match(/^\s*(\d+)\t/m);
    return match ? Math.max(1, parseInt(match[1] ?? "1", 10)) : 1;
  })();
  const hasResult = !!resultText || !!media?.data;
  const copySummary = summaryText;

  return (
    <div data-tool-row className="py-1">
      <button
        type="button"
        onClick={() => hasResult && setOpen(!open)}
        title={capSummary(copySummary)}
        className={`flex w-full items-start text-base transition-colors text-left ${hasResult ? "cursor-pointer text-content-secondary hover:text-content-primary" : "text-content-secondary"}`}
      >
        <span className={`inline-block w-2 h-2 rounded-full shrink-0 mt-2 ml-[3px] mr-[9px] animate-dot-settle ${isError ? "bg-danger" : "bg-primary"}`} />
        <span className="flex min-w-0 flex-1 items-baseline overflow-hidden">
          <span className={`shrink-0 ${isError ? "text-danger" : "text-content-primary"}`}>{displayName}</span>
          {rowSummary && (
            <>
              {/* 括号独立于截断段：省略号只作用于内容，右括号始终可见 */}
              <span className={`shrink-0 text-sm ${isError ? "text-danger" : "text-content-disabled"}`}>（</span>
              <span className={`min-w-0 truncate text-sm ${isError ? "text-danger" : "text-content-disabled"}`}>{rowSummary}</span>
              <span className={`shrink-0 text-sm ${isError ? "text-danger" : "text-content-disabled"}`}>）</span>
            </>
          )}
          {isError && <span className="shrink-0 text-xs text-danger font-medium ml-1">ERROR</span>}
        </span>
      </button>
      {/* 截图等媒体默认可见，不依赖展开结果卡 */}
      {!open && media?.data && (
        <div className="mt-1 ml-3.5">
          <img
            src={`data:${media.mime || 'image/jpeg'};base64,${media.data}`}
            alt={text || name}
            onClick={() => openImagePreview(`data:${media.mime || 'image/jpeg'};base64,${media.data}`)}
            className="max-w-sm w-full rounded-lg border border-border-light cursor-zoom-in select-none"
            draggable={false}
          />
        </div>
      )}
      {open && hasResult && (
        <ToolCard
          lang={lang}
          name={name}
          summaryNode={summaryNode}
          copySummary={copySummary}
          copyResult={(name === "read_file" || name === "read") ? readContent : resultText}
          diffStat={diffStat}
          isError={isError}
          hasResult={hasResult}
          renderResult={(wrap) => (
            <>
              {media?.data && (
                <div className="px-3 pt-2">
                  <img
                    src={`data:${media.mime || 'image/jpeg'};base64,${media.data}`}
                    alt={text || name}
                    onClick={() => openImagePreview(`data:${media.mime || 'image/jpeg'};base64,${media.data}`)}
                    className="max-w-sm w-full rounded-lg border border-border-light cursor-zoom-in select-none"
                    draggable={false}
                  />
                </div>
              )}
              {isAgent ? (
                <div className={`max-h-72 overflow-auto preview-scroll px-3 py-2.5 prose prose-sm max-w-full select-text [overflow-wrap:anywhere] ${isError ? "tool-error-body" : "text-content-primary"}`}>
                  <MarkdownContent text={agentText} lang={lang} remarkPlugins={[remarkSuperscript]} />
                </div>
              ) : (name === "read_file" || name === "read") ? (
                <CodeView
                  content={readContent}
                  path={filePath}
                  truncated={false}
                  truncatedLabel=""
                  wrap={wrap}
                  showFade={false}
                  autoHeight
                  startLine={readStartLine}
                />
              ) : resultIsDiff ? (
                <DiffView content={resultText} emptyHint={t(lang, "no_process_events")} truncated={false} truncatedLabel="" wrap={wrap} showFade={false} autoHeight />
              ) : (
                <div className={`max-h-72 overflow-auto preview-scroll px-3 py-2.5 font-mono text-xs leading-relaxed select-text ${isError ? "text-danger" : "text-content-primary"} ${wrap ? "whitespace-pre-wrap break-words" : "whitespace-pre"}`}>
                  {renderAnsi(text)}
                </div>
              )}
            </>
          )}
          onExpand={
            processToolId && onOpenExecution
              ? () => onOpenExecution(processToolId, processTitle, "agent")
              : undefined
          }
        />
      )}
    </div>
  );
});

/**
 * 右键内容区域快速折叠的公共逻辑（对齐思考过程的右键折叠）
 *
 * @param onCollapse - 折叠回调
 * @param skipSelector - 额外跳过的选择器（命中则交给内层处理，不折叠）
 */
export function useContentCollapse(
  onCollapse: () => void,
  skipSelector?: string,
) {
  const handleContextMenu = (e: React.MouseEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement;
    // 交互元素保留原生右键菜单：复制链接地址、代码块复制按钮等
    if (target.closest("a, button, input, textarea")) return;
    // 内层独立折叠区（思考过程块、工具行）交给各自处理
    if (skipSelector && target.closest(skipSelector)) return;
    // 正在选中文本（复制场景）：保留原生右键菜单的"复制"项，不折叠
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) return;
    // 阻止浏览器原生右键菜单，右键即快速折叠
    e.preventDefault();
    onCollapse();
  };

  return { handleContextMenu };
}

/**
 * 思考过程块组件（独立折叠单元）
 *
 * 显示助手的思考/推理过程，支持折叠/展开。每个思考过程块独立折叠，
 *
 * 自动折叠：`autoCollapsed` 信号变化（如 text 推入）时自动折叠/展开，
 * 但用户手动点击过的块不再被自动信号覆盖，尊重用户选择。
 *
 * 右键内容区域本身也可折叠（无需翻回顶部标题处），左键保留文本选中/复制
 * 等自然交互，不打断链接点击、代码块复制按钮等。
 *
 * @param props - 组件属性
 * @param props.text - 思考过程文本
 * @param props.lang - UI 语言
 * @param props.defaultOpen - 初始展开状态（默认折叠）
 * @param props.autoCollapsed - 自动折叠信号：true 折叠、false 展开，仅对用户未手动操作过的块生效
 * @param props.streaming - 是否正在流式输出（大脑图标切换为与工具行圆点一致的脉冲动画）
 */
export const ThinkingBlock = memo(function ThinkingBlock({
  text,
  lang,
  defaultOpen = false,
  autoCollapsed,
  streaming,
}: {
  text: string;
  lang: UiLanguage;
  defaultOpen?: boolean;
  autoCollapsed?: boolean;
  streaming?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  // 用户是否手动操作过（展开/折叠）此块：手动操作后自动折叠信号不再覆盖
  const interactedRef = useRef(false);
  // React 官方 "adjusting state during render" 模式：prev 值用 state 存储，
  // 避免并发渲染（Suspense/transition 中断）下 ref 先写而 setState 未提交
  const [prevAutoCollapsed, setPrevAutoCollapsed] = useState(autoCollapsed);

  // autoCollapsed 信号变化时同步状态；用户手动操作过的块保持用户选择
  if (autoCollapsed !== prevAutoCollapsed) {
    setPrevAutoCollapsed(autoCollapsed);
    if (!interactedRef.current) setOpen(!autoCollapsed);
  }

  if (!text?.trim()) return null;

  const handleToggle = () => {
    interactedRef.current = true;
    setOpen(!open);
  };

  // 右键内容区域快速折叠
  const { handleContextMenu: handleContentContextMenu } = useContentCollapse(
    () => {
      interactedRef.current = true;
      setOpen(false);
    },
  );

  return (
    <div data-thinking-block>
      <button
        onClick={handleToggle}
        className="flex items-center gap-1.5 text-base text-content-primary transition-colors py-1 cursor-pointer"
      >
        {/* 大脑图标：思考过程标识（items-center 垂直居中；流式时与工具行圆点一致的脉冲动画） */}
        <svg
          className={`w-3.5 h-3.5 shrink-0 text-primary ${streaming ? "animate-pulse-scale" : ""}`}
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z" />
          <path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z" />
          <path d="M9 8h.01M15 8h.01M9 12h.01M15 12h.01" />
        </svg>
        <span>{t(lang, "thinking_process")}</span>
        <svg
          className={`w-3 h-3 transition-transform duration-150 ${open ? "rotate-90" : ""}`}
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
      {/* 展开/折叠微动画（简洁 fade：纯透明度 150ms）；ml-5 使内容块与标题
          文字（"思"）对齐：大脑图标 w-3.5(14px) + gap-1.5(6px) = 20px，
          不再顶格对齐图标列 */}
      {open && (
        <div className="animate-fade ml-5">
          <div onContextMenu={handleContentContextMenu} className="relative">
            <div className="text-sm text-content-secondary leading-relaxed select-text mt-1 opacity-80">
              <div className="prose prose-sm max-w-full [overflow-wrap:anywhere]">
                <MarkdownContent
                  text={streaming ? stabilizeStreamingMarkdown(text) : text}
                  lang={lang}
                  className="prose max-w-full thinking-md"
                  remarkPlugins={[remarkSuperscript]}
                />
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
});

/**
 * 待处理工具调用气泡组件
 *
 * 显示正在执行的工具调用，带有脉冲动画效果。
 *
 * 默认折叠只显示工具名与摘要；用户可点击标题行展开查看全部进度消息；
 * 工具完成后由 ToolResultBubble（同样默认折叠）替代。
 *
 * memo 化：call 引用仅在进度更新时变化（流式进度消息累积），
 * 无更新的工具调用不会因其他消息的 token 刷新而重渲染。
 *
 * @param props - 组件属性
 * @param props.call - 待处理的工具调用信息
 */
export const PendingToolBubble = memo(function PendingToolBubble({
  call,
  lang = "zh-CN",
  onOpenExecution,
}: {
  call: PendingToolCall;
  /** UI 语言 */
  lang?: UiLanguage;
  /** 打开右栏执行详情（仅子智能体与命令） */
  onOpenExecution?: (toolUseId: string, title: string, toolName?: string) => void;
}) {
  // 命令与文件变更展示流式结果；Agent 在聊天中只显示摘要，过程在右栏。
  const isAgent = call.tool_name === "agent";
  const isFileChange = call.tool_name === "write_file" || call.tool_name === "edit_file";
  // 参数（描述/类型）到达后才算真正启动，此前不允许打开右栏
  const agentStarted = isAgent && !!call.tool_input && Object.keys(call.tool_input).length > 0;
  const [open, setOpen] = useState(false);
  // 与 terminal 端 BlinkingToolIndicator 对齐：tool_input 未到达时 summary 为空，
  // 只显示工具名；到达后始终在同一行显示命令摘要，不随进度区折叠而隐藏
  const summary = call.tool_input
    ? summarizeInput(call.tool_name, call.tool_input)
    : "";
  // agent 工具根据 subagent_type 动态显示类型名，其他工具使用映射表
  const displayName =
    call.tool_name === "agent" && call.tool_input
      ? getAgentDisplayName(call.tool_input as Record<string, unknown>)
      : toolDisplayName(call.tool_name);
  const progressMessages = call.progressMessages ?? [];
  // 文件变更使用后端处理后的正文/差异快照；Shell 在聊天中只显示最终结果。
  const filePreview = isFileChange
    ? [...progressMessages].reverse().find((msg) => msg.type === "file_content" || msg.type === "file_diff")
    : undefined;
  const outputText = filePreview?.message ?? "";
  const hasOutput = outputText.length > 0;
  // 行摘要用完整参数，截断由容器宽度决定（见 inlineSummary）
  const rowSummary = call.tool_input && Object.keys(call.tool_input).length > 0
    ? inlineSummary(call.tool_name, call.tool_input, displayName)
    : "";
  // 结果卡摘要只展示位置/参数，不重复工具名
  const summaryText = fullInputSummary(call.tool_name, call.tool_input, summary || displayName);
  // 卡片头部/悬浮提示做大段参数上限，复制仍用完整文本（copySummary）
  const summaryNode = <span className="text-content-primary">{capSummary(summaryText)}</span>;
  const copySummary = summaryText;

  return (
    <div data-tool-row className="py-1">
      <button
        type="button"
        onClick={() => {
          if (isAgent) {
            if (agentStarted) onOpenExecution?.(call.tool_use_id, summary || displayName, call.tool_name);
            return;
          }
          if (hasOutput) setOpen(!open);
        }}
        title={capSummary(copySummary)}
        aria-label={displayName}
        className={`flex w-full items-start text-base transition-colors text-left ${
          (isAgent ? agentStarted : hasOutput)
            ? "cursor-pointer text-content-secondary hover:text-content-primary"
            : "text-content-secondary"
        }`}
      >
        <span className="inline-block w-2 h-2 rounded-full bg-primary animate-pulse-scale shrink-0 mt-2 ml-[3px] mr-[9px]" />
        <span className="flex min-w-0 flex-1 items-baseline overflow-hidden">
          <span className="shrink-0 text-content-primary">{displayName}</span>
          {rowSummary && (
            <>
              {/* 括号独立于截断段：省略号只作用于内容，右括号始终可见 */}
              <span className="shrink-0 text-sm text-content-disabled">（</span>
              <span className="min-w-0 truncate text-sm text-content-disabled">{rowSummary}</span>
              <span className="shrink-0 text-sm text-content-disabled">）</span>
            </>
          )}
        </span>
      </button>
      {!isAgent && open && hasOutput && (
        <ToolCard
          lang={lang}
          name={call.tool_name}
          summaryNode={summaryNode}
          copySummary={copySummary}
          copyResult={outputText}
          hasResult
          renderResult={(wrap) => (
            filePreview?.type === "file_diff" ? (
              <DiffView content={outputText} emptyHint={t(lang, "no_process_events")} truncated={false} truncatedLabel="" wrap={wrap} autoFollow showFade={false} autoHeight />
            ) : (
              <CodeView content={outputText} path={String(call.tool_input?.file_path || "")} truncated={false} truncatedLabel="" wrap={wrap} autoFollow autoHeight />
            )
          )}
          onExpand={
            onOpenExecution && call.tool_name === "agent"
              ? () => onOpenExecution(call.tool_use_id, summary || displayName, call.tool_name)
              : undefined
          }
        />
      )}
    </div>
  );
});

/**
 * 执行被中断的工具行
 *
 * 工具已开始但未产生结果（用户停止、异常取消）时仍留在对话流中，
 * 避免历史记录里整次调用凭空消失。
 */
export const InterruptedToolBubble = memo(function InterruptedToolBubble({
  item,
  lang,
}: {
  item: TranscriptItem;
  lang: UiLanguage;
}) {
  const toolName = item.tool_name ?? "tool";
  const displayName =
    toolName === "agent" && item.tool_input
      ? getAgentDisplayName(item.tool_input)
      : toolDisplayName(toolName);
  const rowSummary = item.tool_input && Object.keys(item.tool_input).length > 0
    ? inlineSummary(toolName, item.tool_input, displayName)
    : "";
  return (
    <div data-tool-row className="py-1" title={rowSummary || displayName}>
      <div className="flex items-start text-base text-content-secondary">
        <span className="mt-2 ml-[3px] mr-[9px] inline-block h-2 w-2 shrink-0 rounded-full bg-content-disabled" />
        <span className="flex min-w-0 flex-1 items-baseline overflow-hidden">
          <span className="shrink-0 text-content-secondary">{displayName}</span>
          {rowSummary && (
            <>
              {/* 括号独立于截断段：省略号只作用于内容，右括号始终可见 */}
              <span className="shrink-0 text-sm text-content-disabled">（</span>
              <span className="min-w-0 truncate text-sm text-content-disabled">{rowSummary}</span>
              <span className="shrink-0 text-sm text-content-disabled">）</span>
            </>
          )}
        </span>
        <span className="shrink-0 text-[10px] text-content-secondary">{t(lang, "tool_interrupted")}</span>
      </div>
    </div>
  );
});

// ---- Agent 工具显示名辅助函数 ----

/**
 * 根据 tool_input 中的 subagent_type 获取 agent 工具的显示名
 * input 完全未到达时返回 "Agent"，到达后无 subagent_type 返回 "GeneralPurpose"
 */
function getAgentDisplayName(toolInput?: Record<string, unknown>): string {
  // input 完全未到达时显示 "Agent"；到达后无 subagent_type 则默认 "GeneralPurpose"
  if (!toolInput || Object.keys(toolInput).length === 0) {
    return "Agent";
  }
  const agentType = toolInput.subagent_type ?? "general-purpose";
  // 转 PascalCase：general-purpose → GeneralPurpose, explore → Explore
  return String(agentType)
    .replace(/_/g, "-")
    .split("-")
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join("");
}

// ---- 摘要生成（行摘要按宽度省略；summarizeInput 供标题/copy 兜底）----

const MAX_COMMAND_LINES = 2;
const MAX_COMMAND_CHARS = 160;

/**
 * 完整参数摘要：不做字符裁剪（行摘要交给容器宽度，结果卡/复制用全文）。
 */
function fullInputSummary(
  toolName: string,
  toolInput?: Record<string, unknown>,
  fallback?: string,
): string {
  if (!toolInput) return fallback ?? "";
  const lower = toolName.toLowerCase();
  if ((lower === "bash" || lower === "powershell") && toolInput.command) {
    return String(toolInput.command);
  }
  // grep/search/glob 的 pattern 比可选 path 更能代表这次调用，优先展示
  if ((lower === "grep" || lower === "search") && toolInput.pattern) {
    return String(toolInput.pattern);
  }
  if (lower === "glob" && toolInput.pattern) {
    return String(toolInput.pattern);
  }
  if (toolInput.file_path || toolInput.path) {
    return String(toolInput.file_path ?? toolInput.path);
  }
  if (lower === "agent") {
    return String(toolInput.description || toolInput.prompt || fallback || "");
  }
  if (lower === "todowrite" || lower === "todo_write") {
    const todos = toolInput.todos;
    if (Array.isArray(todos)) {
      const total = todos.length;
      const completed = todos.filter(
        (t: { status: string }) => t.status === "completed",
      ).length;
      return `${completed}/${total} tasks`;
    }
  }
  if (lower === "ask_user_question") {
    const questions = toolInput.questions;
    if (Array.isArray(questions) && questions.length > 0) {
      const q = questions[0] as Record<string, unknown>;
      return String(q.question ?? "");
    }
  }
  const entries = Object.entries(toolInput);
  if (entries.length > 0) {
    const first = entries[0];
    if (first) return `${first[0]}=${String(first[1])}`;
  }
  return fallback ?? "";
}

function summarizeInput(
  toolName: string,
  toolInput?: Record<string, unknown>,
  fallback?: string,
): string {
  if (!toolInput) return truncateCommand(fallback ?? "");
  const lower = toolName.toLowerCase();

  if ((lower === "bash" || lower === "powershell") && toolInput.command) {
    return truncateCommand(String(toolInput.command));
  }
  if (
    (lower === "read" || lower === "fileread" || lower === "read_file") &&
    (toolInput.path || toolInput.file_path)
  ) {
    return String(toolInput.path ?? toolInput.file_path);
  }
  if (
    (lower === "write" || lower === "filewrite" || lower === "write_file") &&
    (toolInput.path || toolInput.file_path)
  ) {
    return String(toolInput.path ?? toolInput.file_path);
  }
  if (
    (lower === "edit" || lower === "fileedit" || lower === "edit_file") &&
    (toolInput.path || toolInput.file_path)
  ) {
    return String(toolInput.path ?? toolInput.file_path);
  }
  if (lower === "grep" && toolInput.pattern) {
    return `/${String(toolInput.pattern)}/`;
  }
  if (lower === "glob" && toolInput.pattern) {
    return String(toolInput.pattern);
  }
  if (lower === "agent" && toolInput.description) {
    return truncateCommand(String(toolInput.description));
  }
  if (lower === "todowrite" || lower === "todo_write") {
    const todos = toolInput.todos;
    if (Array.isArray(todos)) {
      const total = todos.length;
      const completed = todos.filter(
        (t: { status: string }) => t.status === "completed",
      ).length;
      return `${completed}/${total} tasks`;
    }
  }
  if (lower === "ask_user_question") {
    const questions = toolInput.questions;
    if (Array.isArray(questions) && questions.length > 0) {
      const q = questions[0] as Record<string, unknown>;
      return truncateCommand(String(q.question ?? ""));
    }
  }

  const entries = Object.entries(toolInput);
  if (entries.length > 0) {
    const first = entries[0];
    if (first) return truncateCommand(`${first[0]}=${String(first[1])}`);
  }
  return truncateCommand(fallback ?? "");
}

/** 摘要展示的安全上限（远大于任何可视宽度；复制仍保留全文） */
const MAX_SUMMARY_CHARS = 2000;

/** 截断超长摘要用于 DOM 展示/悬浮提示（复制走未截断文本） */
function capSummary(text: string): string {
  return text.length > MAX_SUMMARY_CHARS ? `${text.slice(0, MAX_SUMMARY_CHARS)}…` : text;
}

/**
 * 工具行摘要：完整参数压平为单行，截断交给容器宽度（CSS ellipsis）。
 *
 * 行摘要不再按固定字符数裁剪——同一行在宽窗口显示更多、窄窗口更早省略，
 * 悬浮提示仍给出完整文本。仅保留一个远大于可视宽度的安全上限。
 */
function inlineSummary(
  toolName: string,
  toolInput?: Record<string, unknown>,
  fallback?: string,
): string {
  const flat = fullInputSummary(toolName, toolInput, fallback).replace(/\s+/g, " ").trim();
  return capSummary(flat);
}

function truncateCommand(str: string): string {
  const lines = str.split("\n");
  const cleanedLines = lines.map((l) => l.trim()).filter((l) => l.length > 0);
  const truncatedLines =
    cleanedLines.length > MAX_COMMAND_LINES
      ? [...cleanedLines.slice(0, MAX_COMMAND_LINES)]
      : cleanedLines;
  let result = truncatedLines.join(" ");
  const needsCharTruncation =
    result.length > MAX_COMMAND_CHARS ||
    cleanedLines.length > MAX_COMMAND_LINES;
  if (needsCharTruncation && result.length > MAX_COMMAND_CHARS) {
    result = result.slice(0, MAX_COMMAND_CHARS);
    const lastSemicolon = result.lastIndexOf(";");
    if (lastSemicolon > MAX_COMMAND_CHARS * 0.3) {
      result = result.slice(0, lastSemicolon + 1);
    } else {
      const lastSpace = result.lastIndexOf(" ");
      if (lastSpace > MAX_COMMAND_CHARS * 0.5) {
        result = result.slice(0, lastSpace);
      }
    }
  }
  if (needsCharTruncation) {
    result += "…";
  }
  return result;
}

/**
 * 流式 Markdown 稳定化：未闭合的代码围栏在揭示中途会被 parser 吞进 code 块，
 * 闭合瞬间又吐回普通段落，造成整页高度突变（视觉跳动）。展示前若存在未闭合
 * 围栏，按开栏字符与长度补一个匹配的闭合栏（CommonMark 要求闭合栏字符相同
 * 且长度 ≥ 开栏），使结构在揭示过程中保持稳定。
 *
 * 注意不能简单统计围栏行奇偶：代码块内容里出现以 ``` 开头的行（模型输出
 * markdown 示例很常见）会把奇偶算乱，补出的多余围栏会在消息末尾渲染成一个
 * 空代码块（无语言标签默认显示 text），表现为卡片底部残留一条 title 栏。
 * 这里按 CommonMark 语义逐行维护「当前是否在代码块内」。
 */
function stabilizeStreamingMarkdown(md: string): string {
  if (!md) return md;
  // 当前打开的围栏（字符 + 长度）；null 表示不在代码块内
  let openFence: { char: string; len: number } | null = null;
  for (const line of md.split("\n")) {
    const m = /^(\s{0,3})(`{3,}|~{3,})(.*)$/.exec(line);
    if (!m) continue;
    const run = m[2]!;
    const char = run[0]!;
    if (!openFence) {
      // 代码块外：反引号围栏的 info string 不允许含反引号（CommonMark），
      // 如 "```js```" 这类整行写法不是围栏；波浪线围栏不受此限
      if (char === "`" && m[3]!.includes("`")) continue;
      openFence = { char, len: run.length };
      continue;
    }
    // 代码块内：仅同字符、长度 ≥ 开栏且其后无其他内容的行是闭合栏；
    // 其余围栏样式的行只是代码内容，不改变状态
    if (char === openFence.char && run.length >= openFence.len && m[3]!.trim() === "") {
      openFence = null;
    }
  }
  if (openFence) {
    return `${md}\n${openFence.char.repeat(openFence.len)}\n`;
  }
  return md;
}

/** 流式正文 Markdown：仅在已揭示前缀变化时重解析（text 完整值涨了但揭示未追上时不触发） */
const StreamMarkdownBody = memo(function StreamMarkdownBody({
  text,
  lang = "zh-CN",
}: {
  text: string;
  lang?: UiLanguage;
}) {
  return (
    <MarkdownContent
      text={stabilizeStreamingMarkdown(text)}
      lang={lang}
      remarkPlugins={[remarkSuperscript]}
    />
  );
});

/** prefers-reduced-motion：关闭 rAF 逐帧揭示，直接展示全文（CSS 动画另有全局规则） */
function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() => {
    if (typeof window === "undefined" || !window.matchMedia) return false;
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  });
  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const onChange = () => setReduced(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return reduced;
}

/** 流式思考逐帧揭示，思考块沿用自身的展开和自动折叠行为。 */
export function StreamingReasoning({
  text,
  lang,
  streaming,
  autoCollapsed,
}: {
  text: string;
  lang: UiLanguage;
  streaming?: boolean;
  autoCollapsed?: boolean;
}) {
  const reducedMotion = usePrefersReducedMotion();
  const revealed = useSmoothReveal(text, { enabled: !reducedMotion });
  return (
    <ThinkingBlock
      text={revealed}
      lang={lang}
      streaming={streaming}
      defaultOpen={!autoCollapsed}
      autoCollapsed={autoCollapsed}
    />
  );
}

/**
 * 流式正文缓冲区组件
 *
 * 显示正在流式接收的助手回复正文（经 useSmoothReveal 按揭示节奏展示，
 * 避免整段 Markdown 在分块到达时反复全量重排）。
 * 正文在所属轮次的任务过程中揭示，整轮结束后由最终回复接替。
 *
 * @param props - 组件属性
 * @param props.text - 正文文本
 * @param props.onTextVisibleChange - 正文实际揭示或移除时通知思考块
 */
export function StreamingBuffer({
  text,
  lang,
  onTextVisibleChange,
}: {
  text: string;
  lang?: UiLanguage;
  onTextVisibleChange: (visible: boolean) => void;
}) {
  const reducedMotion = usePrefersReducedMotion();
  const smoothText = useSmoothReveal(text, { enabled: !reducedMotion });
  const hasText = !!smoothText.trim();
  useLayoutEffect(() => {
    if (!hasText) return;
    onTextVisibleChange(true);
    return () => onTextVisibleChange(false);
  }, [hasText, onTextVisibleChange]);
  if (!hasText) return null;
  return (
    <div className="py-1">
      <div className="text-content-primary text-sm prose max-w-full select-text [overflow-wrap:anywhere]">
        <StreamMarkdownBody text={smoothText} lang={lang} />
      </div>
    </div>
  );
}
