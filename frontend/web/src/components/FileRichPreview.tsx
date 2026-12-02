/**
 * @fileoverview 富文本文件预览渲染器
 *
 * 按文件类型路由到对应的富文本渲染视图：
 * - markdown / svg：渲染视图 + 源码视图双模式。源码复用 FilePreviewBody
 *   的行号代码视图（行号 + 横向滚动 + 语法高亮），「渲染/源码」切换按钮
 *   由 FileViewModeToggle 提供并放置在宿主（停靠列/弹窗）头部按钮区
 * - image：data URL 嵌入 + 棋盘格透明底，点击打开全局灯箱缩放
 * - video / audio：原生 HTML5 控件（blob URL，卸载时释放）
 * - pdf：iframe 嵌入浏览器原生 PDF 查看器
 * - docx：docx-preview 渲染（OOXML → DOM，分页样式）
 * - pptx：轻量 OOXML 解析 + 幻灯片查看器——左侧缩略图侧栏点击跳页、
 *   顶部工具栏翻页 + 页码指示、键盘翻页（←→/↑↓/PageUp/PageDown/
 *   Home/End），单页按幻灯片真实宽高比最大化适配可用空间，避免整页
 *   内容缩在卡片一角、其余面积留白
 *
 * 类型判定优先使用后端下发的 kind（_read_file_payload 分类），对无 kind
 * 的旧载荷按扩展名兜底推断，保证前后端独立升级的兼容性。
 *
 * @module FileRichPreview
 */

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { unzipSync } from 'fflate';
import { renderAsync } from 'docx-preview';
import { t, type UiLanguage } from '../i18n';
import { openImagePreview } from '../utils/imagePreview';
import MarkdownContent from './MarkdownContent';
import type { FileContentPayload } from '../types/protocol';

/** 富文本可渲染类型 */
export type RichKind =
  | 'markdown' | 'svg' | 'image' | 'video' | 'audio' | 'pdf' | 'docx' | 'pptx';

/** 画布类视图（pptx/video/docx）统一背板：底色随主题明暗切换（.rich-canvas） */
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

/**
 * 解析载荷的富文本类型
 *
 * 后端 kind 可直接使用（数据载荷已配套下发）；扩展名兜底仅做"能不能
 * 渲染"的判断，缺载荷（如超大文件未下发 data_b64）时由各视图自行提示。
 *
 * @param payload - 预览载荷
 * @returns 富文本类型；不可渲染返回 null（回落代码视图）
 */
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

/**
 * 「渲染/源码」视图切换按钮组（markdown / svg 专用）
 *
 * 供宿主（停靠列 FilePreviewPanel / 弹窗 FileViewerModal）放置在头部
 * 按钮区（复制按钮旁），样式与 CopyButton 一致（同字号/同圆角/同悬浮）。
 * 非双视图类型或无文本内容时渲染 null。
 */
export function FileViewModeToggle({ lang, payload, mode, onChange }: {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 预览载荷 */
  payload: FileContentPayload;
  /** 当前视图模式 */
  mode: 'preview' | 'source';
  /** 视图模式变更回调 */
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

/** base64 → Uint8Array（atob 按字符展开，避免依赖 Node Buffer） */
function base64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i) ?? 0;
  return bytes;
}

/**
 * base64 → Blob URL（生命周期由调用方 useEffect 清理）
 *
 * iframe/video 使用 blob URL 而非 data URL：Chromium 对 data URL 的
 * PDF/媒体内嵌有限制，blob URL 走原生查看器更稳。
 */
function useBlobUrl(payload: FileContentPayload, mime: string): string | null {
  const [url, setUrl] = useState<string | null>(null);
  const data = payload.data_b64 ?? '';
  useEffect(() => {
    if (!data) return undefined;
    try {
      const blob = new Blob([base64ToBytes(data)], { type: mime });
      const objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
      return () => URL.revokeObjectURL(objectUrl);
    } catch {
      setUrl(null);
      return undefined;
    }
  }, [data, mime]);
  return url;
}

/**
 * 富文本预览入口：按类型分发到渲染视图（纯展示，不含源码模式——
 * 源码模式由宿主持有视图状态并直接渲染 FilePreviewBody 的 CodeView，
 * 保证源码与普通代码文件同一套行号/滚动/高亮体验）
 *
 * 由 FilePreviewBody 在 diff/代码视图之前调用；返回 null 表示该载荷
 * 不属于富文本类型（调用方继续走代码视图）。
 *
 * @param props - lang + 预览载荷
 * @returns 对应渲染视图的 JSX；非富文本返回 null
 */
export function RichFileView({ lang, payload }: {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 预览载荷 */
  payload: FileContentPayload;
}) {
  const kind = resolveRichKind(payload);
  if (!kind) return null;
  return (
    <>
      {kind === 'markdown' && <MarkdownFileView content={payload.content ?? ''} truncated={payload.truncated === true} lang={lang} path={payload.path} />}
      {kind === 'svg' && <SvgFileView payload={payload} />}
      {kind === 'image' && <ImageView payload={payload} lang={lang} />}
      {kind === 'video' && <VideoView payload={payload} lang={lang} />}
      {kind === 'audio' && <AudioView payload={payload} lang={lang} />}
      {kind === 'pdf' && <PdfView payload={payload} lang={lang} />}
      {kind === 'docx' && <DocxView payload={payload} lang={lang} />}
      {kind === 'pptx' && <PptxView payload={payload} lang={lang} />}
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
  // 载荷缺失（超大文件/读取失败）：提示而非空白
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

/** 视频渲染视图：blob URL + 原生控件 */
function VideoView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const url = useBlobUrl(payload, payload.mime || 'video/mp4');
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) {
    return <div className="h-full flex items-center justify-center text-sm text-content-secondary">{t(lang, 'loading')}</div>;
  }
  return (
    <div className={`h-full ${CANVAS_BG_CLASS} flex items-center justify-center p-4`}>
      {/* eslint-disable-next-line jsx-a11y/media-has-caption -- 本地文件预览无字幕源 */}
      <video src={url} controls preload="metadata" className="max-w-full max-h-full" />
    </div>
  );
}

/** 音频渲染视图：blob URL + 原生控件（居中紧凑卡片） */
function AudioView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const url = useBlobUrl(payload, payload.mime || 'audio/mpeg');
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) {
    return <div className="h-full flex items-center justify-center text-sm text-content-secondary">{t(lang, 'loading')}</div>;
  }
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
      <audio src={url} controls preload="metadata" className="w-full max-w-md" />
    </div>
  );
}

/** PDF 渲染视图：iframe 内嵌浏览器原生查看器 */
function PdfView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const url = useBlobUrl(payload, 'application/pdf');
  if (!payload.data_b64) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (!url) {
    return <div className="h-full flex items-center justify-center text-sm text-content-secondary">{t(lang, 'loading')}</div>;
  }
  // iframe 直接铺满：浏览器原生 PDF 查看器自带浅灰背板，外层再叠底色
  // 会在页幅四周形成一圈黑边
  return <iframe src={url} title={payload.path} className="w-full h-full border-0" />;
}

/** docx 渲染视图：docx-preview 渲染 OOXML（分页 + 样式还原） */
function DocxView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);
  const data = payload.data_b64 ?? '';

  useEffect(() => {
    const container = containerRef.current;
    if (!container || !data) return undefined;
    let cancelled = false;
    setError(null);
    container.innerHTML = '';
    (async () => {
      try {
        const bytes = base64ToBytes(data);
        const buffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
        // 渲染到 detached 容器再挂载，避免部分渲染态闪现
        const detached = document.createElement('div');
        await renderAsync(buffer, detached, undefined, {
          inWrapper: true,
          breakPages: true,
          renderHeaders: true,
          renderFooters: true,
          renderChanges: false,
          useBase64URL: true,
        });
        if (cancelled) return;
        container.innerHTML = '';
        container.appendChild(detached);
      } catch (exc) {
        if (!cancelled) setError(exc instanceof Error ? exc.message : String(exc));
      }
    })();
    return () => { cancelled = true; };
  }, [data]);

  if (!data) return <PreviewUnavailable lang={lang} size={payload.size} />;
  return (
    <div className={`h-full overflow-auto preview-scroll ${CANVAS_BG_CLASS} p-4 docx-preview-host`}>
      {error ? (
        <div className="h-full flex items-center justify-center text-sm text-danger">{t(lang, 'file_preview_office_error')}: {error}</div>
      ) : (
        <div ref={containerRef} className="max-w-3xl mx-auto text-content-primary" />
      )}
    </div>
  );
}

// ---- pptx 幻灯片查看器（OOXML 解析） ----

/** 幻灯片文本段落（a:p 内的文本串接） */
interface SlideParagraph {
  text: string;
  /** 是否为标题占位符文本（ph type=title/ctrTitle） */
  isTitle: boolean;
}

/** 幻灯片图片（rels 解析后的 data URL） */
interface SlideImage {
  dataUrl: string;
}

/** 解析后的单张幻灯片 */
interface SlideContent {
  paragraphs: SlideParagraph[];
  images: SlideImage[];
}

/** 幻灯片文档布局：页序列 + 幻灯片真实宽高比（p:sldSz，缺省 16:9） */
interface SlideDeck {
  slides: SlideContent[];
  ratio: number;
}

/** 提取 XML 元素内的本地名（兼容命名空间前缀差异） */
function localName(el: Element): string {
  return el.localName;
}

/** 直接子级中按本地名筛选 */
function childrenByLocal(parent: Element, name: string): Element[] {
  return Array.from(parent.children).filter((c) => localName(c) === name);
}

/** 深度遍历按本地名筛选（OOXML 层级深，p:sp/p:pic 嵌套于 p:spTree 等容器） */
function descendantsByLocal(root: Element, name: string): Element[] {
  const out: Element[] = [];
  const walk = (el: Element) => {
    for (const c of Array.from(el.children)) {
      if (localName(c) === name) out.push(c);
      walk(c);
    }
  };
  walk(root);
  return out;
}

/** 提取形状文本段落：txBody → a:p → a:t 串接；占位符类型判定标题 */
function extractParagraphs(sp: Element): SlideParagraph[] {
  const paragraphs: SlideParagraph[] = [];
  const txBodies = descendantsByLocal(sp, 'txBody');
  const ph = sp.querySelector('ph');
  const phType = ph?.getAttribute('type') ?? '';
  const isTitle = phType === 'title' || phType === 'ctrTitle';
  for (const txBody of txBodies) {
    for (const p of childrenByLocal(txBody, 'p')) {
      const text = Array.from(p.getElementsByTagNameNS('*', '*'))
        .filter((el) => localName(el) === 't')
        .map((el) => el.textContent ?? '')
        .join('');
      if (text.trim()) paragraphs.push({ text, isTitle });
    }
  }
  return paragraphs;
}

/** 解析单张幻灯片 XML + 对应 rels → 文本段落与图片 data URL */
function parseSlide(
  slideXml: string,
  relsXml: string | null,
  media: Record<string, Uint8Array>,
): SlideContent {
  const doc = new DOMParser().parseFromString(slideXml, 'application/xml');
  const paragraphs: SlideParagraph[] = [];
  const images: SlideImage[] = [];

  // rels：rId → media 文件路径
  const relMap = new Map<string, string>();
  if (relsXml) {
    const relsDoc = new DOMParser().parseFromString(relsXml, 'application/xml');
    for (const rel of Array.from(relsDoc.getElementsByTagNameNS('*', '*'))) {
      if (localName(rel) === 'Relationship') {
        const id = rel.getAttribute('Id');
        const target = rel.getAttribute('Target') ?? '';
        if (id && target.includes('/media/')) {
          relMap.set(id, target.replace('../', 'ppt/').replace(/^\/+/, ''));
        }
      }
    }
  }

  // 文本（p:sp 形状）
  for (const sp of descendantsByLocal(doc.documentElement, 'sp')) {
    paragraphs.push(...extractParagraphs(sp));
  }

  // 图片（p:pic → a:blip r:embed）
  for (const pic of descendantsByLocal(doc.documentElement, 'pic')) {
    const blip = descendantsByLocal(pic, 'blip')[0];
    const rid = blip?.getAttributeNS('http://schemas.openxmlformats.org/officeDocument/2006/relationships', 'embed')
      ?? blip?.getAttribute('r:embed');
    if (!rid) continue;
    const target = relMap.get(rid);
    if (!target) continue;
    const bytes = media[target];
    if (!bytes) continue;
    const ext = target.split('.').pop()?.toLowerCase() ?? 'png';
    const mime = ext === 'jpg' || ext === 'jpeg' ? 'image/jpeg'
      : ext === 'gif' ? 'image/gif' : ext === 'webp' ? 'image/webp' : 'image/png';
    let bin = '';
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i] ?? 0);
    images.push({ dataUrl: `data:${mime};base64,${btoa(bin)}` });
  }

  return { paragraphs, images };
}

/** 解包 pptx → 幻灯片页序列 + 真实宽高比（p:sldSz cx/cy） */
function parseDeck(b64: string): SlideDeck {
  const files = unzipSync(base64ToBytes(b64));
  // 幻灯片按编号排序（slide1/slide2/...，字典序会导致 slide10 < slide2）
  const slideEntries = Object.keys(files)
    .filter((name) => /^ppt\/slides\/slide\d+\.xml$/.test(name))
    .sort((a, b) => {
      const na = parseInt(a.match(/slide(\d+)\.xml/)![1]!, 10);
      const nb = parseInt(b.match(/slide(\d+)\.xml/)![1]!, 10);
      return na - nb;
    });
  const media: Record<string, Uint8Array> = {};
  for (const [name, bytes] of Object.entries(files)) {
    if (name.startsWith('ppt/media/')) media[name] = bytes;
  }
  const slides = slideEntries.map((name) => {
    const relsName = name.replace('ppt/slides/', 'ppt/slides/_rels/') + '.rels';
    return parseSlide(
      new TextDecoder().decode(files[name]),
      files[relsName] ? new TextDecoder().decode(files[relsName]) : null,
      media,
    );
  });
  // 幻灯片真实宽高比：p:sldSz 的 cx/cy（EMU），解析失败回落 16:9
  let ratio = 16 / 9;
  const pres = files['ppt/presentation.xml'];
  if (pres) {
    const presXml = new TextDecoder().decode(pres);
    const cx = parseInt(presXml.match(/cx="(\d+)"/)?.[1] ?? '', 10);
    const cy = parseInt(presXml.match(/cy="(\d+)"/)?.[1] ?? '', 10);
    if (Number.isFinite(cx) && Number.isFinite(cy) && cx > 0 && cy > 0) {
      ratio = cx / cy;
    }
  }
  return { slides, ratio };
}

/**
 * pptx 幻灯片查看器
 *
 * 单页主画布（按真实宽高比最大化适配可用空间，文字随页幅等比缩放）+
 * 左侧缩略图侧栏（点击跳页，可经工具栏按钮折叠/展开；折叠后画布自动
 * 重测占满全宽）+ 顶部工具栏（前后翻页 + 页码指示）+ 键盘翻页
 * （←→/↑↓/PageUp/PageDown/Home/End；输入框聚焦时不拦截）。
 */
function PptxView({ payload, lang }: {
  payload: FileContentPayload;
  lang: UiLanguage;
}) {
  const [error, setError] = useState<string | null>(null);
  const [current, setCurrent] = useState(0);
  const [box, setBox] = useState({ w: 0, h: 0 });
  const [thumbsOpen, setThumbsOpen] = useState(true);
  const [thumbsWidth, setThumbsWidth] = useState(160);
  const data = payload.data_b64 ?? '';
  const canvasAreaRef = useRef<HTMLDivElement>(null);
  const thumbsRef = useRef<HTMLDivElement>(null);

  const deck = useMemo<SlideDeck | null>(() => {
    if (!data) return null;
    try {
      setError(null);
      return parseDeck(data);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
      return null;
    }
  }, [data]);

  const slides = deck?.slides ?? [];
  const ratio = deck?.ratio ?? 16 / 9;

  // 切换文件重置页码
  useEffect(() => { setCurrent(0); }, [payload.path]);

  // 键盘翻页：查看器挂载期间生效；输入控件聚焦或带修饰键时不拦截
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)) return;
      if (e.key === 'ArrowRight' || e.key === 'ArrowDown' || e.key === 'PageDown' || e.key === ' ') {
        e.preventDefault();
        setCurrent((c) => Math.min(c + 1, Math.max(slides.length - 1, 0)));
      } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp' || e.key === 'PageUp') {
        e.preventDefault();
        setCurrent((c) => Math.max(c - 1, 0));
      } else if (e.key === 'Home') {
        e.preventDefault();
        setCurrent(0);
      } else if (e.key === 'End') {
        e.preventDefault();
        setCurrent(Math.max(slides.length - 1, 0));
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [slides.length]);

  // 主画布可用空间测量 → 幻灯片页按真实宽高比最大化适配
  useLayoutEffect(() => {
    const el = canvasAreaRef.current;
    if (!el) return undefined;
    const measure = () => {
      const rect = el.getBoundingClientRect();
      let w = rect.width;
      let h = w / ratio;
      if (h > rect.height) {
        h = rect.height;
        w = h * ratio;
      }
      setBox({ w: Math.max(0, Math.floor(w)), h: Math.max(0, Math.floor(h)) });
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ratio]);

  // 激活缩略图滚动到可视区（键盘/按钮翻页时跟随）
  useEffect(() => {
    thumbsRef.current?.children[current]?.scrollIntoView({ block: 'nearest' });
  }, [current, slides.length]);

  // 缩略图侧栏拖拽调宽：Pointer Capture 使拖拽期间事件始终派发给拖拽条
  // 自身（宽限 96~280px，跨页幅布局的画布由 ResizeObserver 自动重测）
  const startThumbResize = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    const el = e.currentTarget;
    el.setPointerCapture(e.pointerId);
    const startX = e.clientX;
    const startW = thumbsWidth;
    const onMove = (ev: PointerEvent) => {
      setThumbsWidth(Math.max(96, Math.min(280, startW + (ev.clientX - startX))));
    };
    const onUp = () => {
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
  };

  if (!data) return <PreviewUnavailable lang={lang} size={payload.size} />;
  if (error) {
    return <div className="h-full flex items-center justify-center text-sm text-danger px-6 text-center">{t(lang, 'file_preview_office_error')}: {error}</div>;
  }
  if (slides.length === 0) {
    return <div className="h-full flex items-center justify-center text-sm text-content-secondary">{t(lang, 'file_preview_slide_empty')}</div>;
  }

  const page = Math.min(current, slides.length - 1);
  const slide = slides[page]!;
  // 文字随页幅等比缩放（按页高比例取字号，设下限保证小页可读）
  const titleSize = Math.max(10, Math.round(box.h * 0.075));
  const bodySize = Math.max(9, Math.round(box.h * 0.048));

  return (
    <div className="h-full flex flex-col min-h-0">
      {/* 工具栏：缩略图折叠居左（列表式图标），页码指示居中——两侧等宽
          占位保证居中不受左按钮宽度影响 */}
      <div className="flex items-center gap-1 px-2 py-1 border-b border-border-light bg-surface-card shrink-0 select-none">
        <button
          onClick={() => setThumbsOpen((v) => !v)}
          title={t(lang, 'file_preview_thumbs')}
          aria-label={t(lang, 'file_preview_thumbs')}
          aria-pressed={thumbsOpen}
          className={`w-6 h-6 flex items-center justify-center rounded-md transition-colors cursor-pointer shrink-0 ${
            thumbsOpen
              ? 'text-primary bg-[var(--badge-bg-subtle)]'
              : 'text-content-secondary glass-option-hover hover:text-content-primary'
          }`}
        >
          {/* 列表式图标：左侧三点 + 右侧三横（缩略图列表语义） */}
          <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
            <circle cx="3" cy="3.5" r="0.9" fill="currentColor" stroke="none" />
            <circle cx="3" cy="8" r="0.9" fill="currentColor" stroke="none" />
            <circle cx="3" cy="12.5" r="0.9" fill="currentColor" stroke="none" />
            <path d="M6.5 3.5h7M6.5 8h7M6.5 12.5h7" />
          </svg>
        </button>
        <div className="flex-1 min-w-0 flex items-center justify-center gap-1">
          <button
            onClick={() => setCurrent((c) => Math.max(c - 1, 0))}
            disabled={page === 0}
            title={t(lang, 'file_preview_prev_slide')}
            aria-label={t(lang, 'file_preview_prev_slide')}
            className="w-6 h-6 flex items-center justify-center rounded-md text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d="M10 3L5 8l5 5" />
            </svg>
          </button>
          <span className="px-1 text-xs text-content-secondary tabular-nums whitespace-nowrap">
            {t(lang, 'file_preview_slide')} {page + 1} / {slides.length}
          </span>
          <button
            onClick={() => setCurrent((c) => Math.min(c + 1, slides.length - 1))}
            disabled={page >= slides.length - 1}
            title={t(lang, 'file_preview_next_slide')}
            aria-label={t(lang, 'file_preview_next_slide')}
            className="w-6 h-6 flex items-center justify-center rounded-md text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <svg className="w-3.5 h-3.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d="M6 3l5 5-5 5" />
            </svg>
          </button>
        </div>
        {/* 右占位：与左侧折叠按钮等宽，保证页码严格居中 */}
        <div className="w-6 h-6 shrink-0" aria-hidden="true" />
      </div>

      <div className="flex-1 flex min-h-0">
        {/* 缩略图侧栏：点击跳页；激活项高亮并随翻页滚动到可视区（可折叠，
            右缘拖拽条调宽 96~280px，拖拽条不占侧栏内容宽度） */}
        {thumbsOpen && (
          <>
            <div
              ref={thumbsRef}
              style={{ width: thumbsWidth }}
              className="shrink-0 overflow-y-auto preview-scroll border-r border-border-light bg-surface-card p-1.5 space-y-1.5 select-none"
            >
          {slides.map((s, i) => (
            <button
              key={i}
              onClick={() => setCurrent(i)}
              title={`${t(lang, 'file_preview_slide')} ${i + 1}`}
              className={`block w-full rounded-md border p-0.5 transition-colors cursor-pointer ${
                i === page ? 'border-primary' : 'border-transparent hover:border-border-light'
              }`}
            >
              <div className="relative w-full aspect-video rounded-sm overflow-hidden bg-white">
                {s.images.length > 0 ? (
                  <img src={s.images[0]!.dataUrl} alt="" className="absolute inset-0 w-full h-full object-contain" />
                ) : (
                  <div className="absolute inset-0 px-1 pt-1 overflow-hidden">
                    <div className="text-[6px] leading-[1.3] text-gray-700 font-semibold line-clamp-3 break-all">
                      {s.paragraphs.find((p) => p.isTitle)?.text ?? s.paragraphs[0]?.text ?? ''}
                    </div>
                  </div>
                )}
                <span className="absolute bottom-0 right-0.5 text-[8px] leading-none text-gray-500 tabular-nums">{i + 1}</span>
              </div>
            </button>
          ))}
            </div>
            {/* 侧栏宽度拖拽条（透明热区，悬浮提示可调；折叠时不渲染） */}
            <div
              onPointerDown={startThumbResize}
              title={t(lang, 'file_preview_thumbs_resize')}
              className="shrink-0 relative z-10 w-1 -ml-0.5 cursor-col-resize hover:bg-primary/30 transition-colors"
            />
          </>
        )}

        {/* 主画布：单页幻灯片按真实宽高比最大化适配 */}
        <div ref={canvasAreaRef} className={`flex-1 min-w-0 ${CANVAS_BG_CLASS} flex items-center justify-center p-4 overflow-hidden`}>
          {box.w > 0 && (
            <div className="bg-white shadow-card overflow-hidden" style={{ width: box.w, height: box.h }}>
              <div className="w-full h-full flex flex-col justify-center gap-[2%] px-[5%] py-[4%]">
                {slide.paragraphs.length > 0 && (
                  <div className="min-h-0 flex flex-col justify-center gap-[1.5%] overflow-hidden">
                    {slide.paragraphs.map((p, i) => (
                      <p
                        key={i}
                        className={p.isTitle ? 'font-semibold text-gray-900 leading-snug' : 'text-gray-600 leading-relaxed break-words'}
                        style={p.isTitle ? { fontSize: `${titleSize}px` } : { fontSize: `${bodySize}px` }}
                      >
                        {p.text}
                      </p>
                    ))}
                  </div>
                )}
                {slide.images.length > 0 && (
                  <div className="flex-1 min-h-0 flex items-center justify-center gap-[3%] flex-wrap overflow-hidden">
                    {slide.images.map((img, i) => (
                      <img
                        key={i}
                        src={img.dataUrl}
                        alt={`${t(lang, 'file_preview_slide')} ${page + 1}`}
                        className="max-w-full max-h-full object-contain cursor-zoom-in"
                        onClick={() => openImagePreview(img.dataUrl)}
                      />
                    ))}
                  </div>
                )}
                {slide.paragraphs.length === 0 && slide.images.length === 0 && (
                  <div className="w-full h-full flex items-center justify-center text-xs text-gray-300">
                    {t(lang, 'file_preview_slide_empty')}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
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
