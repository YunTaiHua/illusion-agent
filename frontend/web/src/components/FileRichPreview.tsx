/**
 * @fileoverview 文件富文本预览入口
 *
 * 按载荷类型把预览分发到对应渲染视图：markdown/svg 支持渲染与源码双视图，
 * 图片/音视频/PDF 使用 data URL 或 blob URL，DOCX/PPTX 交给按需加载的
 * Office 渲染器。
 *
 * 本模块只负责“渲染什么”，不持有加载指示：需要准备资源的视图通过
 * onRenderState 把 loading/ready/error 上报给预览父层，由父层统一显示
 * 同一个加载节点；Markdown、SVG、图片这类同步就绪的视图无需上报。
 *
 * @module FileRichPreview
 */

import { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import { openImagePreview } from '../utils/imagePreview';
import MarkdownContent from './MarkdownContent';
import { nextPaint } from '../utils/officePreview';
import type { PreviewRenderReporter } from './PreviewLoading';
import type { FileContentPayload } from '../types/protocol';

const DocxFileView = lazy(() => import('./DocxFileView'));
const PptxFileView = lazy(() => import('./PptxFileView'));

/** 富文本可渲染类型 */
export type RichKind =
  | 'markdown' | 'svg' | 'image' | 'video' | 'audio' | 'pdf' | 'docx' | 'pptx';

/** 画布类视图统一背板 */
const CANVAS_BG_CLASS = 'rich-canvas';

/** 扩展名 → 富文本类型（后端未下发 kind 时的兜底推断） */
const EXT_RICH_KIND: Record<string, RichKind> = {
  md: 'markdown', mdx: 'markdown',
  svg: 'svg',
  png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image',
  bmp: 'image', ico: 'image', avif: 'image', apng: 'image',
  mp4: 'video', webm: 'video', mov: 'video', m4v: 'video', mkv: 'video', ogv: 'video',
  mp3: 'audio', wav: 'audio', m4a: 'audio', ogg: 'audio', opus: 'audio',
  flac: 'audio', aac: 'audio', weba: 'audio',
  pdf: 'pdf',
  docx: 'docx',
  pptx: 'pptx',
};

/** 解析载荷类型；不可渲染时回落代码视图。 */
export function resolveRichKind(payload: FileContentPayload): RichKind | null {
  const kind = payload.kind;
  if (
    kind === 'markdown' || kind === 'svg' || kind === 'image' || kind === 'video'
    || kind === 'audio' || kind === 'pdf' || kind === 'docx' || kind === 'pptx'
  ) {
    return kind;
  }
  const ext = payload.path.includes('.') ? payload.path.split('.').pop()!.toLowerCase() : '';
  return EXT_RICH_KIND[ext] ?? null;
}

/** 「渲染/源码」视图切换按钮组（markdown / svg 专用） */
export function FileViewModeToggle({ lang, payload, mode, onChange }: {
  lang: UiLanguage;
  payload: FileContentPayload;
  mode: 'preview' | 'source';
  onChange: (mode: 'preview' | 'source') => void;
}) {
  const kind = resolveRichKind(payload);
  if ((kind !== 'markdown' && kind !== 'svg') || !payload.content) return null;
  return (
    <div className="flex items-center gap-0.5 shrink-0" role="group" aria-label={t(lang, 'file_preview_view_mode')}>
      {([
        { value: 'preview' as const, key: 'file_preview_rendered' },
        { value: 'source' as const, key: 'file_preview_source' },
      ]).map((opt) => (
        <button
          key={opt.value}
          onClick={() => onChange(opt.value)}
          title={t(lang, opt.key)}
          aria-pressed={mode === opt.value}
          className={`px-2 py-1 text-[11px] font-semibold rounded-md transition-colors cursor-pointer shrink-0 ${
            mode === opt.value
              ? 'text-primary bg-[var(--badge-bg-subtle)]'
              : 'text-content-secondary glass-option-hover hover:text-content-primary'
          }`}
        >
          {t(lang, opt.key)}
        </button>
      ))}
    </div>
  );
}

/** base64 → Uint8Array（供 blob URL 使用，字节序保持原样） */
function base64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i) ?? 0;
  return bytes;
}

/**
 * base64 → Blob URL
 *
 * 解码与建 URL 放在下一次绘制之后，避免与挂载动画抢主线程；实际就绪由
 * 具体媒体元素（video/audio/iframe）的加载事件上报。资源在卸载或载荷
 * 变化时释放，返回值按数据与 MIME 匹配缓存，避免旧资源短暂串台。
 *
 * @param payload - 预览载荷
 * @param mime - 目标 MIME（决定原生控件如何解析）
 * @param onRenderState - 渲染状态上报
 * @returns 当前可用的 blob URL 或解码错误
 */
function useBlobUrl(payload: FileContentPayload, mime: string, onRenderState: PreviewRenderReporter): { url: string | null; error: string } {
  const [resource, setResource] = useState<{ data: string; mime: string; url: string | null; error: string } | null>(null);
  const data = payload.data_b64 ?? '';
  useEffect(() => {
    if (!data) return undefined;
    const controller = new AbortController();
    const { signal } = controller;
    let objectUrl: string | undefined;
    onRenderState('loading');
    void (async () => {
      await nextPaint(signal);
      if (signal.aborted) return;
      try {
        const blob = new Blob([base64ToBytes(data)], { type: mime });
        objectUrl = URL.createObjectURL(blob);
        setResource({ data, mime, url: objectUrl, error: '' });
      } catch (reason) {
        setResource({ data, mime, url: null, error: String(reason) });
        onRenderState('error');
      }
    })();
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [data, mime, onRenderState]);
  return resource?.data === data && resource.mime === mime ? resource : { url: null, error: '' };
}

/**
 * 富文本预览入口
 *
 * 源码模式由宿主持有，这里只负责渲染视图；需要异步准备资源的类型
 * （DOCX/PPTX、音视频、PDF）把状态上报给父层，父层据此维持加载层。
 *
 * @param lang - 当前 UI 语言
 * @param payload - 预览载荷
 * @param onRenderState - 子视图渲染状态上报
 * @returns 对应渲染视图；非富文本返回 null
 */
export function RichFileView({ lang, payload, onRenderState }: {
  lang: UiLanguage;
  payload: FileContentPayload;
  onRenderState: PreviewRenderReporter;
}) {
  const kind = resolveRichKind(payload);
  if (!kind) return null;
  if (kind === 'docx' || kind === 'pptx') {
    if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
    return (
      <Suspense fallback={null}>
        {kind === 'docx'
          ? <DocxFileView key={payload.path} data={payload.data_b64} lang={lang} onRenderState={onRenderState} />
          : <PptxFileView key={payload.path} data={payload.data_b64} lang={lang} onRenderState={onRenderState} />}
      </Suspense>
    );
  }
  return (
    <>
      {kind === 'markdown' && <MarkdownFileView content={payload.content ?? ''} truncated={payload.truncated === true} lang={lang} path={payload.path} />}
      {kind === 'svg' && <SvgFileView payload={payload} />}
      {kind === 'image' && <ImageView payload={payload} lang={lang} />}
      {kind === 'video' && <VideoView payload={payload} lang={lang} onRenderState={onRenderState} />}
      {kind === 'audio' && <AudioView payload={payload} lang={lang} onRenderState={onRenderState} />}
      {kind === 'pdf' && <PdfView payload={payload} lang={lang} onRenderState={onRenderState} />}
    </>
  );
}

/** 文档首部 YAML frontmatter：整块按原文展示，保留换行并正确分行 */
function splitFrontmatter(content: string): { frontmatter: string | null; body: string } {
  const normalized = content.replace(/^\uFEFF/, '');
  const match = /^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(normalized);
  if (!match) return { frontmatter: null, body: normalized };
  return { frontmatter: match[1] ?? '', body: normalized.slice(match[0].length) };
}

/** markdown 渲染视图（与聊天共用插件链、消毒策略与媒体渲染） */
function MarkdownFileView({ content, truncated, lang, path }: {
  content: string;
  truncated: boolean;
  lang: UiLanguage;
  path: string;
}) {
  const { frontmatter, body } = useMemo(() => splitFrontmatter(content), [content]);
  const docDir = useMemo(() => {
    const normalized = path.replace(/\\/g, '/');
    const cut = normalized.lastIndexOf('/');
    return cut >= 0 ? normalized.slice(0, cut) : '';
  }, [path]);
  return (
    <div className="h-full overflow-auto preview-scroll px-8 py-5">
      <div className="mx-auto max-w-3xl select-text">
        {frontmatter !== null && (
          <pre className="mb-4 whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg border border-border-light bg-surface-card-alt px-3.5 py-3 font-mono text-[11px] leading-relaxed text-content-secondary">
            {frontmatter}
          </pre>
        )}
        <MarkdownContent
          text={body}
          lang={lang}
          docDir={docDir}
          className="prose max-w-3xl select-text [overflow-wrap:anywhere]"
        />
        {truncated && (
          <div className="mt-2 text-xs text-content-disabled">{t(lang, 'truncated_label')}</div>
        )}
      </div>
    </div>
  );
}

/** svg 渲染视图：内容经 data URL 内嵌 */
function SvgFileView({ payload }: {
  payload: FileContentPayload;
}) {
  const dataUrl = useMemo(
    () => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(payload.content ?? '')}`,
    [payload.content],
  );
  return (
    <div className="h-full overflow-auto preview-scroll flex items-center justify-center p-6 image-checkerboard">
      <img
        src={dataUrl}
        alt={payload.path}
        className="max-w-full max-h-full object-contain cursor-zoom-in"
        onClick={() => openImagePreview(dataUrl)}
      />
    </div>
  );
}

/** 图片渲染视图：base64 data URL，点击打开灯箱（缩放/全屏） */
function ImageView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const dataUrl = useMemo(
    () => `data:${payload.mime || 'application/octet-stream'};base64,${payload.data_b64 ?? ''}`,
    [payload.mime, payload.data_b64],
  );
  if (!payload.data_b64) {
    return <PreviewUnavailable lang={lang} size={payload.size} />;
  }
  return (
    <div className="h-full overflow-auto preview-scroll flex items-center justify-center p-6 image-checkerboard">
      <img
        src={dataUrl}
        alt={payload.path}
        className="max-w-full max-h-full object-contain cursor-zoom-in"
        onClick={() => openImagePreview(dataUrl)}
      />
    </div>
  );
}

/**
 * 视频渲染视图
 *
 * blob URL 交给原生控件播放，元数据加载完成才算就绪；解码失败在视图内
 * 直接展示错误，不再回到加载态。
 */
function VideoView({ payload, lang, onRenderState }: {
  payload: FileContentPayload;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}) {
  const { url, error } = useBlobUrl(payload, payload.mime || 'video/mp4', onRenderState);
  if (error) return <div role="alert" className="p-4 text-danger">{error}</div>;
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) return null;
  return (
    <div className={`h-full ${CANVAS_BG_CLASS} flex items-center justify-center p-4`}>
      {/* eslint-disable-next-line jsx-a11y/media-has-caption -- 本地文件预览无字幕源 */}
      <video key={url} src={url} controls preload="metadata" onLoadedMetadata={() => onRenderState('ready')} onError={() => onRenderState('error')} className="max-w-full max-h-full" />
    </div>
  );
}

/**
 * 音频渲染视图
 *
 * blob URL 交给原生控件播放，元数据加载完成才算就绪；解码失败在视图内
 * 直接展示错误，不再回到加载态。
 */
function AudioView({ payload, lang, onRenderState }: {
  payload: FileContentPayload;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}) {
  const { url, error } = useBlobUrl(payload, payload.mime || 'audio/mpeg', onRenderState);
  if (error) return <div role="alert" className="p-4 text-danger">{error}</div>;
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) return null;
  return (
    <div className="h-full flex flex-col items-center justify-center gap-3 p-6">
      <div className="w-16 h-16 rounded-2xl bg-primary/10 flex items-center justify-center">
        <svg className="w-7 h-7 text-primary" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
          <path d="M9 18V5l12-2v13" />
          <circle cx="6" cy="18" r="3" />
          <circle cx="18" cy="16" r="3" />
        </svg>
      </div>
      {/* eslint-disable-next-line jsx-a11y/media-has-caption -- 本地文件预览无字幕源 */}
      <audio key={url} src={url} controls preload="metadata" onLoadedMetadata={() => onRenderState('ready')} onError={() => onRenderState('error')} className="w-full max-w-md" />
    </div>
  );
}

/**
 * PDF 渲染视图
 *
 * 以 iframe 内嵌浏览器原生查看器；iframe onLoad 视为就绪。原生查看器自带
 * 背板，iframe 铺满父容器即可，避免外层再叠底色形成色带。
 */
function PdfView({ payload, lang, onRenderState }: {
  payload: FileContentPayload;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}) {
  const { url, error } = useBlobUrl(payload, 'application/pdf', onRenderState);
  if (error) return <div role="alert" className="p-4 text-danger">{error}</div>;
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) return null;
  // 原生查看器已有背板，iframe 铺满避免外层色带。
  return <iframe key={url} src={url} title={payload.path} onLoad={() => onRenderState('ready')} onError={() => onRenderState('error')} className="w-full h-full border-0" />;
}

/** 富文本载荷缺失提示（超大文件 / 读取降级） */
function PreviewUnavailable({ lang, size }: {
  lang: UiLanguage;
  size?: number;
}) {
  return (
    <div className="h-full flex flex-col items-center justify-center gap-1.5 text-center px-8">
      <div className="text-sm text-content-secondary">{t(lang, 'file_preview_too_large')}</div>
      {size != null && size > 0 && (
        <div className="text-xs text-content-disabled">
          {size > 1024 * 1024
            ? `${(size / 1024 / 1024).toFixed(1)} MB`
            : `${Math.max(1, Math.round(size / 1024))} KB`}
        </div>
      )}
    </div>
  );
}
