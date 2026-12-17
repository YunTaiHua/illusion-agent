/**
 * @fileoverview 输入框工具行的上下文用量
 *
 * 圆环与浮层读取同一份会话快照。窗口占比包含新增消息的估算值，
 * 最近一次 API 调用的分项与会话累积用量分开展示。
 *
 * @module ContextUsage
 */

import { useId, useLayoutEffect, useRef, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { t, type UiLanguage } from '../i18n';
import type { StatusPayload } from '../types/protocol';
import { ContextRingIcon } from './icons';

/**
 * 将 token 数量缩写为工具提示与用量浮层共用的短格式
 *
 * @param count - token 数量
 * @returns 不足一千时显示原值，否则以 k / M 为单位保留一位小数
 */
function formatTokens(count: number): string {
  if (count >= 1_000_000) return `${(count / 1_000_000).toFixed(1)}M`;
  if (count >= 1_000) return `${(count / 1_000).toFixed(1)}k`;
  return String(count);
}

/**
 * 将字节数缩写为媒体占用的展示格式
 *
 * @param bytes - 字节数
 * @returns 不足 1KB 时显示原值，否则以 KB / MB 为单位
 */
function formatBytes(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)}KB`;
  return `${bytes}B`;
}

/**
 * API 用量分项
 *
 * @param props.lang - 当前 UI 语言
 * @param props.cached - 缓存读取与写入的 token 总数
 * @param props.input - 未缓存的输入 token 数
 * @param props.output - 输出 token 数
 * @param props.cacheRead - 最近一次调用的缓存读取量；累积用量不传此项
 * @param props.title - 区块标题；未传时累积用量使用默认标题，最近一次调用使用传入标题
 * @returns 最近一次调用或累积用量的明细，无分项数据时不占位
 */
function TokenBreakdown({ lang, cached, input, output, cacheRead, title }: {
  lang: UiLanguage;
  cached: number;
  input: number;
  output: number;
  cacheRead?: number;
  title?: string;
}) {
  if (!cached && !input && !output) return null;
  const cumulative = cacheRead === undefined;
  // 命中率的分母包含缓存写入和未缓存输入，不含输出。
  const totalInput = cached + input;
  const hitRate = !cumulative && totalInput > 0 ? Math.round(cacheRead * 1000 / totalInput) / 10 : 0;
  const heading = title ?? (cumulative ? t(lang, 'cumulativeApiUsage') : null);

  return (
    <div className="border-t border-border-light mt-3 pt-3">
      {heading && <h3 className="font-semibold text-content-primary mb-2">{heading}</h3>}
      <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1.5 [&>dd]:text-right [&>dd]:text-content-primary">
        <dt>{t(lang, 'inputCachedLabel')}</dt>
        <dd>{formatTokens(cached)}{cumulative && ' ↓'}</dd>
        <dt>{t(lang, 'inputUncachedLabel')}</dt>
        <dd>{formatTokens(input)}{cumulative && ' ↓'}</dd>
        <dt>{t(lang, 'outputLabel')}</dt>
        <dd>{formatTokens(output)}{cumulative && ' ↑'}</dd>
        {!cumulative && <><dt>{t(lang, 'cacheHitRate')}</dt><dd>{hitRate.toFixed(1)}%</dd></>}
      </dl>
    </div>
  );
}

/**
 * 上下文用量入口（发送/停止按钮左侧）
 *
 * @param props.lang - 当前 UI 语言
 * @param props.status - 活跃会话的用量快照
 * @param props.open - 是否正在显示用量浮层
 * @param props.onMenuOpen - 与输入框、工具栏共用的互斥菜单开关
 * @param props.toolbarRef - 工具行引用，用于跟随侧栏宽度变化重新定位
 * @returns 用量圆环及其锚定浮层
 */
export default function ContextUsage({ lang, status, open, onMenuOpen, toolbarRef }: {
  lang: UiLanguage;
  status: StatusPayload;
  open: boolean;
  onMenuOpen: (key: string | null) => void;
  toolbarRef: RefObject<HTMLDivElement>;
}) {
  const panelId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const capacity = Number(status.context_window ?? 0);
  const used = Number(status.context_tokens ?? 0);
  const percent = capacity > 0 ? Math.min(100, Math.round(used * 1000 / capacity) / 10) : 0;
  const color = percent >= 95 ? 'var(--error)' : percent >= 80 ? 'var(--warning)' : 'var(--primary)';
  const windowLabel = t(lang, 'context_window');
  const summary = `${formatTokens(used)} / ${formatTokens(capacity)}`;
  // 有真实用量时只展示实测分项；压缩后锚点失效，才展示本地估算组成
  const hasMeasured = (status.context_confidence ?? 'measured') !== 'estimated';
  // 估算态在百分比与总量前加 ~，与终端状态栏语义一致；占用为 0（新会话）时不加
  const estimated = !hasMeasured && used > 0;
  const percentText = `${estimated ? '~' : ''}${percent.toFixed(1)}%`;
  const title = capacity > 0 ? `${windowLabel}: ${percentText} (${estimated ? '~' : ''}${summary})` : windowLabel;
  const cacheRead = Number(status.context_cache_read ?? 0);
  const trigger = Number(status.context_trigger ?? 0);
  const breakdown = status.context_breakdown;
  // 没有任何组成数据（新会话）时不渲染估算面板，与最初行为保持一致
  const breakdownTotal = breakdown
    ? Number(breakdown.system ?? 0) + Number(breakdown.tools ?? 0) + Number(breakdown.messages ?? 0)
    : 0;
  const hasBreakdown = !hasMeasured && breakdownTotal > 0;
  const mediaCount = Number(status.context_media_count ?? 0);
  const mediaBytes = Number(status.context_media_bytes ?? 0);
  const triggerPct = capacity > 0 && trigger > 0 ? Math.round(trigger * 1000 / capacity) / 10 : 0;

  // 欢迎态的输入框位于滚动容器内，用 Portal 避免浮层被裁剪。
  // 首帧绘制前对齐圆环右缘，朝空间较大的一侧展开，矮窗口允许浮层内部滚动。
  useLayoutEffect(() => {
    const trigger = triggerRef.current;
    const panel = panelRef.current;
    if (!open || !trigger || !panel) return;

    // 桌面壳的原生拖拽区不能接收浮层点击，顶部边界从标题栏下方算起。
    const titleBar = document.querySelector('.app-titlebar');
    const position = () => {
      const rect = trigger.getBoundingClientRect();
      const gap = 8;
      const topEdge = titleBar?.getBoundingClientRect().bottom ?? 0;
      const left = Math.min(rect.right, window.innerWidth - gap) - panel.offsetWidth;
      const above = rect.top - topEdge;
      const below = window.innerHeight - rect.bottom;
      const showAbove = above >= below;
      panel.style.left = `${Math.max(gap, left)}px`;
      panel.style.top = showAbove ? 'auto' : `${rect.bottom + gap}px`;
      panel.style.bottom = showAbove ? `${window.innerHeight - rect.top + gap}px` : 'auto';
      panel.style.maxHeight = `${Math.max(0, Math.max(above, below) - 2 * gap)}px`;
    };
    const onScroll = (event: Event) => {
      // 忽略流式消息自动滚动和浮层自身滚动，只跟随包含圆环的滚动区。
      if (!(event.target instanceof Node) || !event.target.contains(trigger)) return;
      // 圆环滚出视口后浮层已无锚点，直接收起而不是把它留在半空
      const rect = trigger.getBoundingClientRect();
      if (rect.bottom < 0 || rect.top > window.innerHeight) {
        onMenuOpen(null);
        return;
      }
      position();
    };
    const onOutside = (event: Event) => {
      const target = event.target as Node;
      if (!trigger.contains(target) && !panel.contains(target)) onMenuOpen(null);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.isComposing) onMenuOpen(null);
    };

    position();
    // 侧栏动画和停靠预览会改变工具行宽度，但不一定触发窗口 resize。
    const observer = new ResizeObserver(position);
    if (toolbarRef.current) observer.observe(toolbarRef.current);
    window.addEventListener('resize', position);
    document.addEventListener('scroll', onScroll, true);
    document.addEventListener('pointerdown', onOutside, true);
    document.addEventListener('focusin', onOutside);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', position);
      document.removeEventListener('scroll', onScroll, true);
      document.removeEventListener('pointerdown', onOutside, true);
      document.removeEventListener('focusin', onOutside);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open, onMenuOpen, toolbarRef]);

  return (
    <>
      {/* 无底色：圆环直接落在输入卡片上，与输入框底融为一体 */}
      <button ref={triggerRef} type="button" title={title} aria-label={title}
        aria-expanded={open} aria-controls={open ? panelId : undefined}
        onClick={() => onMenuOpen(open ? null : 'usage')}
        className={`shrink-0 w-8 h-8 flex items-center justify-center rounded-full transition-colors cursor-pointer ${open ? 'text-content-primary' : 'text-content-secondary hover:text-content-primary'}`}>
        <ContextRingIcon percent={percent} color={color} />
      </button>
      {open && createPortal(
        <div ref={panelRef} id={panelId} role="region" aria-label={windowLabel}
          className="fixed z-40 w-[260px] max-w-[calc(100vw-16px)] overflow-y-auto overscroll-contain dropdown-scroll bg-surface-card-alt border border-border-medium rounded-2xl shadow-card p-4 text-xs text-content-secondary tabular-nums animate-fade">
          <div className="flex items-center justify-between text-[13px] font-semibold text-content-primary">
            <h3>{windowLabel}</h3>
            {capacity > 0 && (
              <span className={percent >= 95 ? 'text-danger' : undefined}>{percentText}</span>
            )}
          </div>
          {capacity > 0 ? (
            <>
              <div className="my-2 h-1.5 rounded-full overflow-hidden bg-[var(--badge-bg-subtle)]">
                <div className="h-full rounded-full transition-[width] duration-300" style={{ width: `${percent}%`, backgroundColor: color }} />
              </div>
              <div className="flex flex-wrap justify-between gap-1">
                <span>{estimated ? '~' : ''}{summary}</span>
                <span>{t(lang, 'remaining')} {formatTokens(Math.max(0, capacity - used))}</span>
              </div>
            </>
          ) : (
            <p className="mt-2">{t(lang, 'usage_unavailable')}</p>
          )}
          {/* 最近一次 API 调用与会话累积量互不替代，首次调用前只显示窗口汇总 */}
          {capacity > 0 && used > 0 && triggerPct > 0 && (
            <div className="mt-2 flex flex-wrap justify-between gap-1 text-[11px] text-content-disabled">
              <span>{t(lang, 'contextCompactionTrigger')}</span>
              <span>{triggerPct.toFixed(1)}%</span>
            </div>
          )}
          {hasMeasured ? (
            /* 有实测数据：只展示真实输入/输出/缓存分项 */
            <TokenBreakdown lang={lang} title={t(lang, 'lastApiUsage')}
              cached={cacheRead + Number(status.context_cache_creation ?? 0)}
              input={Number(status.context_input ?? 0)} output={Number(status.context_output ?? 0)} cacheRead={cacheRead} />
          ) : hasBreakdown && breakdown ? (
            /* 压缩后或无实测数据：展示本地估算的上下文组成 */
            <div className="mt-2 border-t border-border-light pt-3">
              <h3 className="font-semibold text-content-primary mb-2">{t(lang, 'contextBreakdown')}</h3>
              <dl className="grid grid-cols-[1fr_auto] gap-x-3 gap-y-1.5 [&>dd]:text-right [&>dd]:text-content-primary">
                <dt>{t(lang, 'contextBreakdownSystem')}</dt>
                <dd>{formatTokens(Number(breakdown.system ?? 0))}</dd>
                <dt>{t(lang, 'contextBreakdownTools')}</dt>
                <dd>{formatTokens(Number(breakdown.tools ?? 0))}</dd>
                <dt>{t(lang, 'contextBreakdownMessages')}</dt>
                <dd>{formatTokens(Number(breakdown.messages ?? 0))}</dd>
                {mediaCount > 0 && (
                  <>
                    <dt>{t(lang, 'contextBreakdownMedia')}</dt>
                    <dd>{mediaCount} · {formatBytes(mediaBytes)}</dd>
                  </>
                )}
              </dl>
            </div>
          ) : null}
          <TokenBreakdown lang={lang} cached={Number(status.cache_read_input_tokens ?? 0) + Number(status.cache_creation_input_tokens ?? 0)}
            input={Number(status.input_tokens ?? 0)} output={Number(status.output_tokens ?? 0)} />
        </div>,
        document.body,
      )}
    </>
  );
}
