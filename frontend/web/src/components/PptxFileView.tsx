/**
 * @fileoverview PPTX 幻灯片预览视图
 *
 * 解析演示文稿后用幻灯片渲染器还原真实版式：每页按原始尺寸绘制形状、
 * 图片、表格与图表，主画布按可用空间等比适配；左侧缩略图侧栏显示真实
 * 页面并按可见范围懒挂载，支持点击跳页与拖拽调宽。
 *
 * 本组件不持有加载指示：解析、当前页渲染、图片与字体落定都通过
 * onRenderState 上报给父层，父层在就绪前持续显示同一个加载节点。
 * 翻页同样会上报 loading，保证切换页时不出现半成品版面。
 *
 * 懒解析的幻灯片在首次渲染前需要落地形状树；卸载或切换文件会中止尚未
 * 开始的任务，并释放该次挂载创建的渲染句柄与媒体 URL。
 *
 * @module PptxFileView
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { buildPresentation, materializeSlideNodes, parseZipLazyMedia, RECOMMENDED_ZIP_LIMITS, renderSlide, type PresentationData, type SlideHandle } from '@aiden0z/pptx-renderer/browser';
import { t, type UiLanguage } from '../i18n';
import { installOfficeLinks, nextPaint, officeBytes, safeOfficeHref, waitForPreviewResources } from '../utils/officePreview';
import type { PreviewRenderReporter } from './PreviewLoading';

/**
 * 一次挂载持有的演示文稿运行态。
 *
 * presentation 是解析结果；media 缓存该次挂载创建的 blob URL；
 * handles 跟踪渲染句柄，便于在卸载时统一释放；disposed 阻止迟到任务
 * 在被卸载的实例上继续写 DOM。
 */
type Deck = {
  presentation: PresentationData;
  media: Map<string, string>;
  handles: Set<SlideHandle>;
  disposed: boolean;
};

/**
 * 单页幻灯片
 *
 * 渲染到独立挂载点，等待异步资源（EMF 转位图等）完成后上报就绪；
 * 缩略图复用时不上报状态，避免影响主画布。
 *
 * @param deck - 所属演示文稿运行态
 * @param index - 页索引（0 起）
 * @param scale - 页幅缩放系数
 * @param onNavigate - 页内链接/动作按钮跳转回调
 * @param onRenderState - 可选的渲染状态上报
 * @returns 固定宽高比的幻灯片容器
 */
function Slide({ deck, index, scale, onNavigate, onRenderState }: {
  deck: Deck;
  index: number;
  scale: number;
  onNavigate?: (index: number) => void;
  onRenderState?: PreviewRenderReporter;
}) {
  const mountRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const mount = mountRef.current;
    const slide = deck.presentation.slides[index];
    if (!mount || !slide || deck.disposed) return;
    const controller = new AbortController();
    const { signal } = controller;
    let handle: SlideHandle | undefined;
    let disposeLinks: (() => void) | undefined;
    setError('');
    onRenderState?.('loading');
    void (async () => {
      // 让出绘制帧，父层加载态先上屏，再开始同步的形状渲染。
      await nextPaint(signal);
      if (signal.aborted || deck.disposed) return;
      try {
        // 懒解析的幻灯片需要先落地形状树，否则只渲染背景与母版。
        materializeSlideNodes(deck.presentation, slide);
        handle = renderSlide(deck.presentation, slide, {
          mediaUrlCache: deck.media,
          pdfjs: false,
          onNavigate: (target) => {
            if (typeof target.slideIndex === 'number') onNavigate?.(target.slideIndex);
            else if (target.url) {
              // 文档外链只允许安全协议，并在新窗口打开，不接管主应用导航。
              const href = safeOfficeHref(target.url);
              if (href && !href.startsWith('#')) window.open(href, '_blank', 'noopener,noreferrer');
            }
          },
        });
        deck.handles.add(handle);
        mount.replaceChildren(handle.element);
        disposeLinks = installOfficeLinks(mount);
        // 异步资源（如 EMF 转位图、图表）完成前页面仍有占位或缺图。
        await handle.ready;
        if (signal.aborted || deck.disposed) return;
        await waitForPreviewResources(mount, signal);
        if (!signal.aborted && !deck.disposed) onRenderState?.('ready');
      } catch (reason) {
        if (signal.aborted || deck.disposed) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        onRenderState?.('error');
      }
    })();
    return () => {
      controller.abort();
      disposeLinks?.();
      if (handle) { handle.dispose(); deck.handles.delete(handle); handle.element.remove(); }
    };
  }, [deck, index, onNavigate, onRenderState]);
  const { width, height } = deck.presentation;
  return (
    <div className="relative shrink-0 overflow-hidden bg-white shadow-card" style={{ width: width * scale, height: height * scale }}>
      <div ref={mountRef} className="absolute left-0 top-0 origin-top-left" style={{ width, height, transform: `scale(${scale})` }} />
      {error && <div className="absolute inset-0 bg-white/90 text-danger text-xs p-2 overflow-auto" role="alert">{error}</div>}
    </div>
  );
}

/**
 * 幻灯片缩略图
 *
 * 通过 IntersectionObserver 只在进入可视区（含 160px 余量）后挂载页面，
 * 避免几十页演示文稿一次性渲染；选中项随翻页滚动到可视区。
 *
 * @param deck - 所属演示文稿运行态
 * @param index - 页索引（0 起）
 * @param width - 缩略图内容宽度（像素）
 * @param selected - 是否为当前页
 * @param root - 缩略图滚动容器（作为 observer root）
 * @param lang - 当前 UI 语言
 * @param onSelect - 点击跳页回调
 * @returns 缩略图按钮
 */
function Thumbnail({ deck, index, width, selected, root, lang, onSelect }: {
  deck: Deck; index: number; width: number; selected: boolean; root: HTMLDivElement | null; lang: UiLanguage; onSelect: () => void;
}) {
  const buttonRef = useRef<HTMLButtonElement>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const button = buttonRef.current;
    if (!button || !root) return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry?.isIntersecting === true), { root, rootMargin: '160px 0px' });
    observer.observe(button);
    return () => observer.disconnect();
  }, [root]);
  useEffect(() => { if (selected) buttonRef.current?.scrollIntoView({ block: 'nearest' }); }, [selected]);
  const scale = width / deck.presentation.width;
  return (
    <button ref={buttonRef} onClick={onSelect} title={`${t(lang, 'file_preview_slide')} ${index + 1}`} aria-current={selected ? 'page' : undefined}
      className={`block w-full rounded-md border p-0.5 cursor-pointer ${selected ? 'border-primary' : 'border-transparent hover:border-border-light'}`}>
      <div className="relative pointer-events-none overflow-hidden bg-white rounded-sm" style={{ width, height: deck.presentation.height * scale }}>
        {visible && <Slide deck={deck} index={index} scale={scale} />}
        <span className="absolute bottom-0 right-0.5 text-[8px] leading-none text-gray-500 tabular-nums">{index + 1}</span>
      </div>
    </button>
  );
}

/**
 * PPTX 幻灯片预览视图
 *
 * @param data - 演示文稿的 base64 载荷
 * @param lang - 当前 UI 语言（工具栏与错误文案本地化）
 * @param onRenderState - 渲染状态上报（loading / ready / error）
 * @returns 幻灯片查看器（工具栏 + 缩略图侧栏 + 主画布）
 */
export default function PptxFileView({ data, lang, onRenderState }: {
  data: string;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}) {
  const [deck, setDeck] = useState<Deck | null>(null);
  const [error, setError] = useState('');
  const [current, setCurrent] = useState(0);
  const [thumbsOpen, setThumbsOpen] = useState(true);
  const [thumbsWidth, setThumbsWidth] = useState(160);
  const [thumbsRoot, setThumbsRoot] = useState<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLDivElement>(null);
  const viewerRef = useRef<HTMLDivElement>(null);
  const [box, setBox] = useState({ width: 0, height: 0 });

  // 解析管线：解压 → 构建版式 → 交给主画布渲染。切换文件时释放旧资源。
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let opened: Deck | undefined;
    onRenderState('loading');
    const disposeOpened = () => {
      if (!opened) return;
      opened.disposed = true;
      for (const handle of opened.handles) handle.dispose();
      opened.handles.clear();
      for (const url of opened.media.values()) URL.revokeObjectURL(url);
      opened.media.clear();
    };
    setDeck(null);
    setCurrent(0);
    setError('');
    void (async () => {
      // 先让出一帧，保证加载态已经绘制，再开始解压与解析。
      await nextPaint(signal);
      if (signal.aborted) return;
      try {
        const files = await parseZipLazyMedia(officeBytes(data).buffer, RECOMMENDED_ZIP_LIMITS);
        if (signal.aborted) return;
        // 懒解析：页面形状在首次渲染时再落地，缩短打开大文件的等待。
        const presentation = buildPresentation(files, { lazySlides: true });
        if (!(presentation.width > 0 && presentation.height > 0)) throw new Error('Invalid slide size');
        opened = { presentation, media: new Map(), handles: new Set(), disposed: false };
        setDeck(opened);
        // 空演示文稿没有页面可渲染，解析完成即视为就绪。
        if (presentation.slides.length === 0) onRenderState('ready');
      } catch (reason) {
        if (signal.aborted) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        onRenderState('error');
      }
    })();
    return () => {
      controller.abort();
      disposeOpened();
    };
  }, [data, onRenderState]);

  const count = deck?.presentation.slides.length ?? 0;
  const goTo = useCallback((index: number) => setCurrent(Math.max(0, Math.min(count - 1, index))), [count]);
  const page = Math.min(current, Math.max(0, count - 1));

  // 翻页时重新进入加载态：等新页渲染完成后再揭开加载层。
  useLayoutEffect(() => {
    if (deck && count) onRenderState('loading');
  }, [deck, page, count, onRenderState]);

  // 主画布可用空间测量：页幅按真实宽高比取最大适配尺寸。
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const measure = () => setBox({ width: Math.max(0, canvas.clientWidth - 32), height: Math.max(0, canvas.clientHeight - 32) });
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, []);

  const scale = deck ? Math.max(0, Math.min(box.width / deck.presentation.width, box.height / deck.presentation.height)) : 0;

  /**
   * 缩略图侧栏拖拽调宽。
   *
   * 使用 Pointer Capture，使拖拽期间事件始终派发给拖拽条自身；宽度限制在
   * 96~280px，主画布由 ResizeObserver 自动重测。
   */
  const resizeThumbs = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const element = event.currentTarget;
    element.setPointerCapture(event.pointerId);
    const startX = event.clientX;
    const startWidth = thumbsWidth;
    const move = (next: PointerEvent) => setThumbsWidth(Math.max(96, Math.min(280, startWidth + next.clientX - startX)));
    const end = () => {
      element.removeEventListener('pointermove', move);
      element.removeEventListener('pointerup', end);
      element.removeEventListener('pointercancel', end);
      element.removeEventListener('lostpointercapture', end);
    };
    element.addEventListener('pointermove', move);
    element.addEventListener('pointerup', end);
    element.addEventListener('pointercancel', end);
    element.addEventListener('lostpointercapture', end);
  };
  const buttonClass = 'w-6 h-6 flex items-center justify-center rounded-md text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed';
  return (
    <div ref={viewerRef} className="h-full min-h-0 flex flex-col outline-none" tabIndex={0}
      onPointerDownCapture={() => viewerRef.current?.focus({ preventScroll: true })}
      onKeyDown={(event) => {
        // 键盘翻页：输入控件聚焦或带修饰键时不拦截。
        if (event.ctrlKey || event.metaKey || event.altKey || !count) return;
        const target = event.target as HTMLElement;
        if (target.matches('input, textarea, [contenteditable="true"]')) return;
        const delta = ['ArrowRight', 'ArrowDown', 'PageDown', ' '].includes(event.key) ? 1
          : ['ArrowLeft', 'ArrowUp', 'PageUp'].includes(event.key) ? -1 : 0;
        if (delta || event.key === 'Home' || event.key === 'End') {
          event.preventDefault();
          event.stopPropagation();
          goTo(event.key === 'Home' ? 0 : event.key === 'End' ? count - 1 : page + delta);
        }
      }}>
      {/* 工具栏：缩略图折叠居左，页码与翻页居中，右侧等宽占位保证居中 */}
      <div className="flex items-center gap-1 px-2 py-1 border-b border-border-light bg-surface-card shrink-0 select-none">
        <button className={`${buttonClass} ${thumbsOpen ? 'text-primary bg-[var(--badge-bg-subtle)]' : ''}`} onClick={() => setThumbsOpen((open) => !open)}
          title={t(lang, 'file_preview_thumbs')} aria-label={t(lang, 'file_preview_thumbs')} aria-pressed={thumbsOpen}>
          <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round"><path d="M3 3.5h1M3 8h1M3 12.5h1M6.5 3.5h7M6.5 8h7M6.5 12.5h7" /></svg>
        </button>
        <div className="flex-1 min-w-0 flex items-center justify-center gap-1">
          <button className={buttonClass} disabled={page === 0 || !count} onClick={() => goTo(page - 1)} title={t(lang, 'file_preview_prev_slide')} aria-label={t(lang, 'file_preview_prev_slide')}>
            <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="M10 3L5 8l5 5" /></svg>
          </button>
          <span className="px-1 text-xs text-content-secondary tabular-nums whitespace-nowrap">{t(lang, 'file_preview_slide')} {count ? page + 1 : 0} / {count}</span>
          <button className={buttonClass} disabled={page >= count - 1} onClick={() => goTo(page + 1)} title={t(lang, 'file_preview_next_slide')} aria-label={t(lang, 'file_preview_next_slide')}>
            <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8"><path d="M6 3l5 5-5 5" /></svg>
          </button>
        </div>
        <div className="w-6 h-6 shrink-0" aria-hidden="true" />
      </div>
      <div className="flex-1 flex min-h-0">
        {/* 缩略图侧栏：懒挂载真实页面，点击跳页，右缘拖拽条调宽 */}
        {thumbsOpen && deck && count > 0 && <>
          <div ref={setThumbsRoot} style={{ width: thumbsWidth }} className="shrink-0 overflow-y-auto preview-scroll border-r border-border-light bg-surface-card p-1.5 space-y-1.5 select-none">
            {deck.presentation.slides.map((_, index) => <Thumbnail key={index} deck={deck} index={index} width={Math.max(1, thumbsWidth - 24)} selected={index === page} root={thumbsRoot} lang={lang} onSelect={() => goTo(index)} />)}
          </div>
          <div onPointerDown={resizeThumbs} title={t(lang, 'file_preview_thumbs_resize')} className="shrink-0 relative z-10 w-1 -ml-0.5 cursor-col-resize hover:bg-primary/30 transition-colors" />
        </>}
        {/* 主画布：单页按真实宽高比最大化适配；加载与错误由父层/本层状态承担 */}
        <div ref={canvasRef} className="flex-1 min-w-0 rich-canvas flex items-center justify-center p-4 overflow-hidden">
          {error ? <div className="text-sm text-danger text-center break-words" role="alert">{t(lang, 'file_preview_office_error')}: {error}</div>
            : !deck ? null
              : !count ? <div className="text-sm text-content-secondary">{t(lang, 'file_preview_slide_empty')}</div>
                : scale > 0 && <Slide deck={deck} index={page} scale={scale} onNavigate={goTo} onRenderState={onRenderState} />}
        </div>
      </div>
    </div>
  );
}
