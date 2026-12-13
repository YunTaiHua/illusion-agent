/**
 * @fileoverview 后台任务输出卡片（预览列 kind==='task'）
 *
 * 与文件预览完全分离：不显示路径/Diff/行号等文件语义，直接呈现任务本身——
 * - 头部：任务输出标识 + 状态徽标 + 刷新/复制/换行，下行为任务标题；
 * - 元信息：类型、退出码、终止原因（胶囊分列），截断/历史来源提示独立成行；
 * - 命令：启动命令块（历史记录压缩后可能缺失，如实提示）；
 * - 输出：ANSI 着色日志，独立边框滚动区，支持复制与换行切换。
 *
 * 数据源：web_task_output（见 ws_web_api._build_task_output_payload）。
 * 载荷未到达（undefined）显示加载；返回 null 表示任务不存在或不属于本会话。
 *
 * @module TaskOutputView
 */

import { memo, useEffect, useMemo, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import { renderAnsi } from '../utils/ansi';
import AutoScrollText from './AutoScrollText';
import PreviewLoading from './PreviewLoading';
import { CopyIcon, RefreshIcon, TerminalIcon } from './icons';
import type { TaskOutputPayload } from '../types/protocol';

/** 状态 → 本地化文案键（未知状态原样展示） */
const STATUS_LABEL_KEYS: Record<string, string> = {
  completed: 'task_status_completed',
  failed: 'task_status_failed',
  killed: 'task_status_killed',
  interrupted: 'task_status_killed',
  running: 'task_status_running',
  pending: 'task_status_pending',
};

/** 任务状态徽标配色（完成中性、失败红、其余次要） */
function statusClass(status: string): string {
  if (status === 'completed') return 'text-primary/80';
  if (status === 'failed') return 'text-danger';
  return 'text-content-secondary';
}

/** 元信息胶囊：弱化标签 + 等宽值（hint 保留原始内部标识的悬浮说明） */
function MetaPill({ label, value, hint, mono = true }: {
  label: string; value: string; hint?: string; mono?: boolean;
}) {
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full bg-[var(--badge-bg-subtle)] px-2 py-0.5 text-[10px] text-content-secondary"
      title={hint}
    >
      <span>{label}</span>
      <span className={mono ? 'font-mono text-content-primary' : 'text-content-primary'}>{value}</span>
    </span>
  );
}

/** ANSI 输出渲染（memo 化：预览列随 App 重渲染时不重复解析 12KB 日志） */
const AnsiOutput = memo(function AnsiOutput({ text }: { text: string }) {
  const rendered = useMemo(() => renderAnsi(text), [text]);
  return <>{rendered}</>;
});

interface TaskOutputViewProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 任务详情（undefined=尚未返回；null=任务不存在或不属于该会话） */
  payload?: TaskOutputPayload | null;
  /** 请求中（刷新时保留旧载荷，仅头部按钮转动） */
  loading?: boolean;
  /** 重新拉取任务详情 */
  onRefresh?: () => void;
}

export default function TaskOutputView({ lang, payload, loading, onRefresh }: TaskOutputViewProps) {
  // shell 输出默认不换行（长日志保持原始行宽，按需手动开启）
  const [wrap, setWrap] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1500);
    return () => window.clearTimeout(timer);
  }, [copied]);

  if (payload === undefined) {
    return <PreviewLoading lang={lang} />;
  }

  if (payload === null) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 px-6 text-center">
        <TerminalIcon className="w-12 h-12 text-content-secondary opacity-30" />
        <div className="text-sm text-content-secondary">{t(lang, 'task_output_not_found')}</div>
        {onRefresh && (
          <button
            type="button"
            onClick={onRefresh}
            className="flex items-center gap-1.5 rounded-lg border border-[var(--border-medium)] px-3 py-1.5 text-xs text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer"
          >
            <RefreshIcon className="w-3.5 h-3.5" />
            {t(lang, 'refresh')}
          </button>
        )}
      </div>
    );
  }

  const output = payload.output ?? '';
  const copyOutput = () => {
    if (!navigator.clipboard) return;
    void navigator.clipboard.writeText(output).then(() => setCopied(true)).catch(() => undefined);
  };
  const statusLabel = (() => {
    const key = STATUS_LABEL_KEYS[payload.status];
    return key ? t(lang, key) : payload.status;
  })();
  // 类型/终止原因是内部标识：展示友好文案，原始值留在悬浮提示里
  const typeKey = payload.task_type === 'local_bash'
    ? 'task_type_shell'
    : (payload.task_type.includes('agent') || payload.task_type.includes('teammate'))
      ? 'task_type_agent'
      : '';
  const typeLabel = typeKey ? t(lang, typeKey) : payload.task_type;
  const reasonKey = payload.termination_reason ? `task_termination_${payload.termination_reason}` : '';
  const reasonText = reasonKey ? t(lang, reasonKey) : '';
  const reasonLabel = reasonText && reasonText !== reasonKey
    ? reasonText
    : (payload.termination_reason ?? '');
  const hasCommand = typeof payload.command === 'string' && payload.command.trim().length > 0;

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* 头部：标识 + 状态 + 操作；标题单独一行（shell 任务标题通常是长命令） */}
      <div className="shrink-0 border-b border-border-light px-4 pt-3 pb-3">
        <div className="flex items-center gap-2">
          <TerminalIcon className="w-4 h-4 shrink-0 text-primary" />
          <span className="font-body text-xs font-medium text-content-secondary">
            {t(lang, 'task_output')}
          </span>
          <span className="flex-1" />
          <span
            className={`shrink-0 rounded-full bg-[var(--badge-bg-subtle)] px-2 py-0.5 text-[10px] font-medium ${statusClass(payload.status)}`}
          >
            {statusLabel}
          </span>
          {onRefresh && (
            <button
              type="button"
              onClick={onRefresh}
              title={t(lang, 'refresh')}
              aria-label={t(lang, 'refresh')}
              className="shrink-0 rounded-md p-1 text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer"
            >
              <RefreshIcon className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            </button>
          )}
          <button
            type="button"
            onClick={copyOutput}
            disabled={!output || !navigator.clipboard}
            title={copied ? t(lang, 'copied') : t(lang, 'copy_result')}
            aria-label={copied ? t(lang, 'copied') : t(lang, 'copy_result')}
            className="shrink-0 rounded-md p-1 text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <CopyIcon className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setWrap((v) => !v)}
            title={wrap ? t(lang, 'disable_wrap') : t(lang, 'enable_wrap')}
            aria-label={wrap ? t(lang, 'disable_wrap') : t(lang, 'enable_wrap')}
            aria-pressed={wrap}
            className="shrink-0 w-6 h-6 flex items-center justify-center rounded-md text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer"
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M4 6h16M4 11h12a4 4 0 0 1 0 8h-4m3-3-3 3 3 3M4 16h3" />
            </svg>
          </button>
        </div>

        {/* 标题（shell 任务通常就是命令文本，过长时悬浮自动滚动） */}
        <AutoScrollText className="mt-1.5 text-sm font-semibold text-content-primary" title={payload.title || payload.task_id}>
          {payload.title || payload.task_id}
        </AutoScrollText>

        {/* 元信息胶囊：类型 / 退出码 / 终止原因（缺失项不渲染） */}
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <MetaPill label={t(lang, 'task_output_type')} value={typeLabel} hint={payload.task_type} />
          {payload.exit_code !== null && payload.exit_code !== undefined && (
            <MetaPill label={t(lang, 'task_output_exit_code')} value={String(payload.exit_code)} />
          )}
          {payload.termination_reason && (
            <MetaPill
              label={t(lang, 'task_output_termination')}
              value={reasonLabel}
              hint={payload.termination_reason ?? undefined}
            />
          )}
        </div>

        {/* 终止详情（失败原因等；与终止原因分列，避免胶囊过宽） */}
        {payload.termination_detail && (
          <div className="mt-1 break-words text-[10px] text-content-disabled">
            {payload.termination_detail}
          </div>
        )}

        {/* 数据完整性提示：截断与历史回退各占一行，避免与元信息混排 */}
        {payload.truncated && (
          <div className="mt-2 text-[10px] text-warning">
            {t(lang, 'task_output_truncated')}
          </div>
        )}
        {payload.source === 'history' && (
          <div className="mt-1 text-[10px] text-content-disabled">
            {/* 历史任务命令缺失时只保留这一行说明，避免两句同义提示叠加 */}
            {hasCommand ? t(lang, 'task_output_history_hint') : t(lang, 'task_output_command_missing')}
          </div>
        )}

        {/* 启动命令（历史记录压缩后可能缺失，缺失说明已在上方给出） */}
        {hasCommand && (
          <div className="mt-3">
            <div className="mb-1 font-body text-xs font-medium text-content-secondary">
              {t(lang, 'task_output_command')}
            </div>
            <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-border-light bg-[var(--bg-card-alt)] px-2.5 py-2 font-mono text-[11px] leading-relaxed text-content-primary select-text">
              {payload.command}
            </pre>
          </div>
        )}
      </div>

      {/* 输出区：独立分区标题 + 带边框滚动容器（ANSI 着色） */}
      <div className="flex shrink-0 items-center justify-between px-4 pt-2.5 pb-1.5">
        <span className="font-body text-xs font-medium text-content-secondary">
          {t(lang, 'task_output_output')}
        </span>
      </div>
      <div
        className={`mx-3 mb-3 flex-1 min-h-0 overflow-auto preview-scroll rounded-lg border border-border-light bg-[var(--bg-card-alt)] px-3 py-2 font-mono text-xs leading-relaxed select-text ${
          wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre'
        }`}
        style={{ fontVariantLigatures: 'none' }}
      >
        {output ? <AnsiOutput text={output} /> : <span className="text-content-disabled">{t(lang, 'task_output_empty')}</span>}
      </div>
    </div>
  );
}
