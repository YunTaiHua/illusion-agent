/**
 * @fileoverview DOCX 预览视图
 *
 * 使用 docx-preview 把 OOXML 渲染成分页文档：每个分节是一张独立纸张，
 * 纸张保持原始尺寸与配色，外层按可用宽度等比缩放（只缩小不放大），
 * 混合页幅在同一轴线上居中。
 *
 * 本组件不持有加载指示：解析、渲染、图片与字体落定、页面尺寸测量都通过
 * onRenderState 上报给父层，由父层持续显示同一个加载节点，直到真正就绪。
 *
 * 解析与 DOM 构建在主线程完成；挂载后先让出一帧绘制，使加载态上屏后再
 * 开始重活。卸载或切换文件会中止尚未开始的任务，渲染结果直接丢弃。
 *
 * @module DocxFileView
 */

import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { renderAsync } from 'docx-preview';
import { t, type UiLanguage } from '../i18n';
import { installOfficeLinks, nextPaint, officeBytes, waitForPreviewResources } from '../utils/officePreview';
import type { PreviewRenderReporter } from './PreviewLoading';

/** 文档渲染阶段：解析中 / 已渲染待测量 / 失败。 */
type DocxStatus = 'loading' | 'rendered' | 'error';

/** 纸张等比缩放结果：scale 为缩放系数，width/height 为缩放后占位尺寸。 */
interface DocxFit {
  scale: number;
  width: number;
  height: number;
}

/**
 * DOCX 预览视图
 *
 * @param data - 文档的 base64 载荷
 * @param lang - 当前 UI 语言（错误文案本地化）
 * @param onRenderState - 渲染状态上报（loading / ready / error）
 * @returns DOCX 预览的 JSX 元素
 */
export default function DocxFileView({ data, lang, onRenderState }: {
  data: string;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}) {
  // 每个实例使用独立类名，避免多份文档的字号、编号、段落样式互相串扰。
  const instance = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const viewportRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const mountRef = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<DocxStatus>('loading');
  const [error, setError] = useState('');
  const [fit, setFit] = useState<DocxFit | null>(null);

  // 渲染管线：解码 → 渲染分页文档 → 挂载 → 等待图片/字体 → 交给外层测量。
  useEffect(() => {
    const mount = mountRef.current;
    if (!mount) return undefined;
    const controller = new AbortController();
    const { signal } = controller;
    let disposeLinks: (() => void) | undefined;
    onRenderState('loading');
    setStatus('loading');
    setError('');
    setFit(null);
    const root = document.createElement('div');
    const styles = document.createElement('div');
    const body = document.createElement('div');
    root.append(styles, body);
    // 浮动图形和制表位依赖布局测量；加载层下方仍需保持真实挂载尺寸。
    mount.replaceChildren(root);
    void (async () => {
      // 先让出一帧，保证加载态已经绘制，再开始主线程重活。
      await nextPaint(signal);
      if (signal.aborted) return;
      try {
        await renderAsync(officeBytes(data), body, styles, {
          className: `office-docx-${instance}`,
          inWrapper: true,
          breakPages: true,
          // 分页断点按 OOXML 分节保留，避免不同页边距的相邻节被合并。
          ignoreLastRenderedPageBreak: true,
          experimental: true,
          renderHeaders: true,
          renderFooters: true,
          renderFootnotes: true,
          renderEndnotes: true,
          renderChanges: false,
          renderComments: false,
          // 远端 altChunk 内容会绕过本地渲染与链接净化，预览不加载。
          renderAltChunks: false,
          useBase64URL: true,
        });
        if (signal.aborted) return;
        const wrapper = body.querySelector<HTMLElement>(`.office-docx-${instance}-wrapper`);
        if (wrapper) {
          // 标记纸张容器供样式表控制居中与间距；装饰尺寸不参与自然宽度。
          wrapper.dataset.officeDocxPages = '';
          wrapper.style.background = 'transparent';
          wrapper.style.padding = '0';
          wrapper.style.width = 'max-content';
        }
        disposeLinks = installOfficeLinks(root);
        // 图片与字体落定前纸张高度不准确，提前测量会导致缩放跳动。
        await waitForPreviewResources(root, signal);
        if (!signal.aborted) setStatus('rendered');
      } catch (reason) {
        if (signal.aborted) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        setStatus('error');
        onRenderState('error');
      }
    })();
    return () => {
      controller.abort();
      disposeLinks?.();
      root.remove();
    };
  }, [data, instance, onRenderState]);

  // 按最大自然页宽计算缩放：只缩小不放大，容器变宽不会把纸张放大糊化。
  useLayoutEffect(() => {
    if (status !== 'rendered') return undefined;
    const viewport = viewportRef.current;
    const content = contentRef.current;
    if (!viewport || !content) return undefined;
    const measure = () => {
      const width = content.offsetWidth;
      const height = content.offsetHeight;
      if (!width || !height || !viewport.clientWidth) return;
      const scale = Math.min(1, viewport.clientWidth / width);
      const next = { scale, width: width * scale, height: height * scale };
      // 亚像素抖动不触发重渲染，避免 ResizeObserver 自激循环。
      setFit((current) => current && Math.abs(current.width - next.width) < 0.5
        && Math.abs(current.height - next.height) < 0.5 && Math.abs(current.scale - next.scale) < 0.001 ? current : next);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(viewport);
    observer.observe(content);
    return () => observer.disconnect();
  }, [status]);

  // 缩放尺寸算出后才算真正就绪：此时纸张已按最终位置呈现。
  useEffect(() => {
    if (status === 'rendered' && fit) onRenderState('ready');
  }, [status, fit, onRenderState]);

  return (
    <div className="h-full min-h-0 overflow-auto preview-scroll rich-canvas p-4 docx-preview-host">
      {status === 'error' && (
        <div className="text-sm text-danger text-center p-4" role="alert">
          {t(lang, 'file_preview_office_error')}: {error}
        </div>
      )}
      <div ref={viewportRef} className="w-full min-w-0">
        <div className="relative mx-auto" style={fit ? { width: fit.width, height: fit.height } : undefined}>
          <div ref={contentRef} className="w-max" style={fit ? {
            position: 'absolute', left: 0, top: 0,
            transform: `scale(${fit.scale})`, transformOrigin: 'top left',
          } : undefined}>
            <div ref={mountRef} />
          </div>
        </div>
      </div>
    </div>
  );
}
