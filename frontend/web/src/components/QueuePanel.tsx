/**
 * @fileoverview 待发送消息队列组件
 *
 * 停靠在输入框上方的待发送消息列表：任务运行中提交的消息进入队列，
 * 空闲后按顺序自动发送。每条可单独立即发送（中断当前任务并执行该项）
 * 或移除。整体沿输入区上方的玻璃卡片风格，行内采用轻量底色与纯色悬浮的圆形图标操作按钮。
 *
 * @module QueuePanel
 */

import { t, type UiLanguage } from '../i18n';
import type { QueuedInputItem } from '../types/protocol';

interface QueuePanelProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 待发送队列（空列表时不渲染） */
  items: QueuedInputItem[];
  /** 立即发送指定队列项 */
  onSendNow: (id: string) => void;
  /** 移除指定队列项 */
  onRemove: (id: string) => void;
}

const QueueGlyph = () => (
  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M9 6h11M9 12h11M9 18h11" />
    <path d="M4 6h.01M4 12h.01M4 18h.01" />
  </svg>
);

const SendNowGlyph = () => (
  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M4 19h16" />
    <path d="M12 15V4" />
    <path d="m7 9 5-5 5 5" />
  </svg>
);

const ImageGlyph = () => (
  <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <circle cx="8.5" cy="9.5" r="1.5" />
    <path d="m21 16-5-5-6 6" />
  </svg>
);

const TrashGlyph = () => (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M4 7h16" />
    <path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2" />
    <path d="m6 7 1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12" />
  </svg>
);

/**
 * QueuePanel 组件
 *
 * 停靠于输入框卡片正上方的待发送队列卡片。
 */
export function QueuePanel({ lang, items, onSendNow, onRemove }: QueuePanelProps) {
  if (items.length === 0) return null;

  return (
    <div
      data-queue-panel
      className="pointer-events-auto glass-surface rounded-2xl p-1.5 min-w-0 overflow-hidden animate-fade"
    >
      <div className="flex items-center gap-1.5 px-1.5 pb-1 pt-0.5 select-none">
        <span className="inline-flex shrink-0 items-center justify-center text-primary">
          <QueueGlyph />
        </span>
        <span className="min-w-0 flex-1 truncate text-xs font-medium text-content-secondary">
          {t(lang, 'queue_title')}
        </span>
        <span className="shrink-0 text-[10px] text-content-secondary bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full tabular-nums">
          {items.length}
        </span>
      </div>
      <div className="flex flex-col gap-0.5 max-h-[100px] overflow-y-auto scrollbar-hidden">
        {items.map((item) => (
          <div
            key={item.id}
            className="flex items-center gap-2 min-w-0 rounded-lg bg-[var(--badge-bg-subtle)] hover:bg-[var(--bg-hover)] pl-3 pr-1 py-0.5 transition-colors"
          >
            <span
              title={item.text}
              className="min-w-0 flex-1 truncate text-[13px] leading-5 text-content-primary"
            >
              {item.text || t(lang, 'queue_image_only')}
            </span>
            {item.images.length > 0 && (
              <span
                title={t(lang, 'queue_images').replace('{count}', String(item.images.length))}
                aria-label={t(lang, 'queue_images').replace('{count}', String(item.images.length))}
                className="shrink-0 inline-flex items-center gap-1 h-[18px] px-1.5 rounded-full bg-black/[0.04] dark:bg-white/[0.07] text-[10.5px] tabular-nums text-content-secondary whitespace-nowrap"
              >
                <ImageGlyph />
                {item.images.length}
              </span>
            )}
            <button
              type="button"
              title={t(lang, 'queue_send_now')}
              aria-label={t(lang, 'queue_send_now')}
              onClick={() => onSendNow(item.id)}
              className="shrink-0 inline-flex items-center justify-center w-7 h-7 rounded-full text-primary hover:bg-primary hover:text-white active:scale-95 transition-colors cursor-pointer"
            >
              <SendNowGlyph />
            </button>
            <button
              type="button"
              title={t(lang, 'queue_remove')}
              aria-label={t(lang, 'queue_remove')}
              onClick={() => onRemove(item.id)}
              className="shrink-0 inline-flex items-center justify-center w-7 h-7 rounded-full text-content-disabled hover:bg-danger hover:text-white active:scale-95 transition-colors cursor-pointer"
            >
              <TrashGlyph />
            </button>
          </div>
        ))}
      </div>
    </div>
  );
}

export default QueuePanel;
