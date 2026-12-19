/**
 * @fileoverview 文件预览组件（弹窗 + 共享渲染体）
 *
 * 文件内容的两种查看形态：
 * - FileViewerModal：全屏遮罩弹窗（右栏停靠列不够看时的放大视图）
 * - FilePreviewBody：共享渲染体（加载/错误/二进制/行号 + hljs 高亮代码/
 *   diff 着色），供弹窗与右栏停靠列（FilePreviewPanel）复用
 *
 * 滚动结构：单一滚动容器承载行号列（sticky left）与代码，纵向滚动时
 * 行号与内容同步翻动，横向滚动时行号列固定可见。
 *
 * 加载结构：FilePreviewBody 是预览加载层的唯一持有者。读取载荷、等待
 * 渲染器代码块、渲染文档与准备媒体共用同一个覆盖层；子视图通过
 * onRenderState 上报就绪/失败，旧载荷的迟到结果不会提前揭开新载荷的
 * 加载层。
 *
 * @module FileViewerModal
 */

import { Component, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import hljs from 'highlight.js/lib/common';
import { t, type UiLanguage } from '../i18n';
import { FileIcon as FileGlyphIcon } from './icons';
import { FileViewModeToggle, RichFileView, resolveRichKind } from './FileRichPreview';
import PreviewLoading, { type PreviewRenderReporter, type PreviewRenderState } from './PreviewLoading';
import type { FileContentPayload } from '../types/protocol';

/** 本地化会话文件预览错误码：后端下发错误码（如 session_not_found），
 *  前端经 i18n 文案展示；未知/系统错误原文（raw）原样返回。 */
function locPreviewError(lang: UiLanguage, raw: string): string {
  const key = `session_file_${raw}`;
  const localized = t(lang, key);
  return localized === key ? raw : localized;
}

/** 扩展名 → hljs 语言名（common 子集内） */
const EXT_LANG: Record<string, string> = {
  ts: 'typescript', tsx: 'typescript',
  js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  py: 'python', pyi: 'python',
  json: 'json', jsonc: 'json',
  md: 'markdown', mdx: 'markdown',
  css: 'css', scss: 'scss', less: 'less',
  html: 'xml', xml: 'xml', svg: 'xml',
  rs: 'rust', go: 'go', java: 'java',
  c: 'c', h: 'c', cpp: 'cpp', hpp: 'cpp', cc: 'cpp', cxx: 'cpp',
  sh: 'bash', bash: 'bash', zsh: 'bash',
  yml: 'yaml', yaml: 'yaml', toml: 'ini', ini: 'ini',
  sql: 'sql', rb: 'ruby', php: 'php', swift: 'swift',
  kt: 'kotlin', r: 'r', lua: 'lua',
};

/** 拆分文件相对路径：[目录(含尾斜杠), 文件名] */
export function splitFilePath(path: string): [string, string] {
  const sep = path.lastIndexOf('/');
  return sep >= 0 ? [path.slice(0, sep + 1), path.slice(sep + 1)] : ['', path];
}

/**
 * 文件预览弹窗组件（遮罩态）
 *
 * 关闭行为由 onClose 决定（App 接线：返回停靠列）。
 *
 * @param props - 组件属性
 * @returns 返回预览弹窗的 JSX 元素（payload 为 null 时返回 null）
 */
export default function FileViewerModal({ lang, payload, loading, onClose, rootDirLabel }: {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 预览载荷（null = 关闭） */
  payload: FileContentPayload | null;
  /** 内容读取中 */
  loading: boolean;
  /** 关闭预览 */
  onClose: () => void;
  /** 工作区根目录标识：路径无目录前缀（根目录文件）时头部补全路径展示 */
  rootDirLabel?: string | null;
}) {
  // Esc 关闭
  useEffect(() => {
    if (!payload) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [payload, onClose]);

  // md/svg 渲染/源码双视图状态：切换文件时重置回渲染视图
  const [viewMode, setViewMode] = useState<'preview' | 'source'>('preview');
  useEffect(() => { setViewMode('preview'); }, [payload?.path]);

  if (!payload) return null;

  const [dir, filename] = splitFilePath(payload.path);
  // 已删除/不存在文件：正文区已有居中空态卡片（图标 + 标题 + 路径 + 提示），
  // 头部左上角不再重复渲染同一错误文案
  const showMetaLine =
    payload.error !== 'file_deleted' && payload.error !== 'file_not_found';

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-6"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="file-viewer-card relative bg-surface-card border border-border-light rounded-2xl shadow-card w-full max-w-5xl h-[82vh] flex flex-col overflow-hidden modal-origin-center animate-scale-in"
      >
        {/* 头部：路径 + 关闭 */}
        <div className="px-5 py-3 border-b border-border-light flex items-center gap-3 shrink-0">
          <div className="flex-1 min-w-0">
            <div className="text-sm font-semibold text-content-primary truncate">
              {(dir || rootDirLabel) && <span className="text-content-disabled font-normal">{dir || rootDirLabel}</span>}
              {filename}
            </div>
            {showMetaLine && <PreviewMetaLine lang={lang} payload={payload} />}
          </div>
          {/* 视图切换/复制按钮区（md/svg 的「渲染/源码」与复制同风格同排） */}
          <FileViewModeToggle lang={lang} payload={payload} mode={viewMode} onChange={setViewMode} />
          <CopyButton lang={lang} payload={payload} />
          <button
            onClick={onClose}
            title={t(lang, 'image_preview_close')}
            aria-label={t(lang, 'image_preview_close')}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-content-secondary glass-option-hover hover:text-content-primary transition-colors cursor-pointer shrink-0"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
              <path d="M18 6L6 18M6 6l12 12" />
            </svg>
          </button>
        </div>

        {/* 主体：共享渲染体（滚动条贴住弹窗边缘，不再留间隙；允许自由选中文本） */}
        <div className="flex-1 min-h-0 overflow-hidden select-text">
          <FilePreviewBody lang={lang} payload={payload} loading={loading} viewMode={viewMode} />
        </div>
      </div>
    </div>
  );
}

/**
 * 文件预览共享渲染体
 *
 * 按载荷状态渲染：读取中 / 错误 / 二进制提示 / diff 着色视图 /
 * 行号 + 语法高亮代码；markdown/svg 支持「渲染/源码」双视图（源码
 * 即下方 CodeView，与普通代码文件同一套行号/滚动/高亮），富文本
 * 二进制（图片/音视频/pdf/docx/pptx）按 base64 载荷路由到富文本渲染。
 * 弹窗与右栏停靠列共用，填充父容器（父级需提供确定高度并自带
 * 滚动条间隙内边距）。
 *
 * 加载层由本组件独占：reading（读取载荷）或 awaitingRenderer（需要异步
 * 渲染的富文本尚未就绪）期间，内容对用户不可见、覆盖层显示统一加载指示；
 * 载荷切换会递增渲染代次，只接受同代次的就绪/失败上报。
 */
export function FilePreviewBody({ lang, payload, loading, viewMode = 'preview' }: {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 预览载荷 */
  payload: FileContentPayload;
  /** 内容读取中 */
  loading: boolean;
  /** md/svg 双视图当前模式（默认渲染视图；由宿主头部按钮区切换） */
  viewMode?: 'preview' | 'source';
}) {
  const kind = resolveRichKind(payload);
  // 读取载荷：载荷还没到（或只有占位路径），父层只需等待读取。
  const reading = loading && !payload.error && payload.binary === undefined;
  // 需要异步渲染的富文本：载荷已到，但子视图尚未完成解析与首屏渲染。
  const awaitingRenderer = !reading && !payload.error && !!payload.data_b64
    && (kind === 'docx' || kind === 'pptx' || kind === 'video' || kind === 'audio' || kind === 'pdf');
  // 渲染代次随载荷切换递增；即使切回同一份载荷，也不能沿用上一代的就绪结果。
  const [rendered, setRendered] = useState<{ payload: FileContentPayload; revision: number; state: PreviewRenderState }>(() => ({
    payload, revision: 0, state: 'loading',
  }));
  if (rendered.payload !== payload) {
    setRendered({ payload, revision: rendered.revision + 1, state: 'loading' });
  }
  const revision = rendered.revision;
  const onRenderState = useCallback<PreviewRenderReporter>((state) => {
    // 即使切回同一份载荷，也必须匹配本次渲染代次，不能被旧任务提前揭幕。
    setRendered((current) => current.payload === payload && current.revision === revision && current.state !== state
      ? { ...current, state } : current);
  }, [payload, revision]);
  const pending = reading || (awaitingRenderer && (rendered.payload !== payload || rendered.state === 'loading'));
  // 画布类视图用浅灰背板承接加载层，其余用卡片底色，避免加载时闪白。
  const canvas = kind === 'docx' || kind === 'pptx' || kind === 'video';

  return (
    <div className="relative h-full min-h-0" aria-busy={pending}>
      {/* 内容始终挂载（渲染需要真实布局尺寸），未就绪时隐藏但保留占位高度 */}
      <div className="h-full min-h-0" aria-hidden={pending || undefined} style={{ visibility: pending ? 'hidden' : 'visible' }}>
        {!reading && (
          <PreviewRenderBoundary key={revision} lang={lang} onRenderState={onRenderState}>
            <FilePreviewContent lang={lang} payload={payload} viewMode={viewMode} onRenderState={onRenderState} />
          </PreviewRenderBoundary>
        )}
      </div>
      {/* 唯一加载层：覆盖内容区，内存与视觉都只保留一个指示节点 */}
      {pending && (
        <div className={`absolute inset-0 z-10 ${canvas ? 'rich-canvas' : 'bg-surface-card'}`}>
          <PreviewLoading lang={lang} />
        </div>
      )}
    </div>
  );
}

/**
 * 预览渲染错误边界
 *
 * 富文本渲染器是命令式 DOM 操作，异常可能直接抛在渲染阶段；这里把错误
 * 收敛成一条可见提示，并向父层上报 error，避免加载层永远不消失。
 */
class PreviewRenderBoundary extends Component<{
  children: ReactNode;
  lang: UiLanguage;
  onRenderState: PreviewRenderReporter;
}, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error): { error: Error } {
    return { error };
  }

  componentDidCatch(): void {
    this.props.onRenderState('error');
  }

  render(): ReactNode {
    return this.state.error ? (
      <div className="h-full flex items-center justify-center text-sm text-danger px-6 text-center" role="alert">
        {t(this.props.lang, 'file_preview_office_error')}: {this.state.error.message}
      </div>
    ) : this.props.children;
  }
}

/**
 * 预览内容分发
 *
 * 只负责按载荷选择视图（错误 / diff / 源码 / 富文本 / 代码），本身不渲染
 * 加载态；需要异步准备资源的视图会拿到 onRenderState 并上报状态。
 *
 * @param lang - 当前 UI 语言
 * @param payload - 预览载荷
 * @param viewMode - md/svg 的渲染或源码视图
 * @param onRenderState - 子视图渲染状态上报
 * @returns 对应内容视图
 */
function FilePreviewContent({ lang, payload, viewMode, onRenderState }: {
  lang: UiLanguage;
  payload: FileContentPayload;
  viewMode: 'preview' | 'source';
  onRenderState: PreviewRenderReporter;
}) {
  const content = payload.content ?? '';
  const isDiff = payload.kind === 'diff';
  const richKind = resolveRichKind(payload);

  if (payload.error) {
    // 文件已删除/不存在：美化空态（图标 + 标题 + 路径 + 提示），替代裸错误文案；
    // file_not_found（按路径打开但路径无对应文件）标题区分于"已被删除"
    if (payload.error === 'file_deleted' || payload.error === 'file_not_found') {
      return (
        <DeletedFileView
          path={payload.path}
          lang={lang}
          title={t(lang, payload.error === 'file_deleted' ? 'file_deleted_title' : 'session_file_file_not_found')}
        />
      );
    }
    // preview_too_large：富文本二进制超过预览上限——载荷仍带 kind，
    // 交给富文本视图展示"文件过大 + 大小"卡片，其余错误文案直接展示
    if (payload.error !== 'preview_too_large') {
      return <div className="h-full flex items-center justify-center text-sm text-danger px-6 text-center">{locPreviewError(lang, payload.error)}</div>;
    }
  }
  // 不可渲染二进制（无 data_b64 载荷）：维持"二进制文件"提示；
  // 可渲染类型（richKind 非空）继续走富文本视图展示"过大"卡片
  if (payload.binary && !payload.data_b64 && !richKind) {
    return <div className="h-full flex items-center justify-center text-sm text-content-secondary">{t(lang, 'binary_file')}</div>;
  }

  if (isDiff) {
    return <DiffView content={content} emptyHint={t(lang, 'git_no_changes')} truncated={payload.truncated === true} truncatedLabel={t(lang, 'truncated_label')} />;
  }

  // md/svg 源码模式：直接复用代码视图（行号 + 横向滚动 + 语法高亮）
  if ((richKind === 'markdown' || richKind === 'svg') && viewMode === 'source' && payload.content) {
    return <CodeView content={payload.content} path={payload.path} truncated={payload.truncated === true} truncatedLabel={t(lang, 'truncated_label')} />;
  }

  // 富文本渲染路由（按 resolveRichKind 判定；JSX 元素恒非 null，
  // 不可用元素本身做判据）；非富文本回落代码高亮视图
  if (richKind) {
    return <RichFileView lang={lang} payload={payload} onRenderState={onRenderState} />;
  }

  return <CodeView content={content} path={payload.path} truncated={payload.truncated === true} truncatedLabel={t(lang, 'truncated_label')} />;
}

/**
 * 文件已删除/不存在的预览空态
 *
 * 居中卡片式布局：文件剪影图标 + 标题 + 完整路径（目录弱化）+ 提示文案，
 * 替代裸错误文本。
 */
function DeletedFileView({ path, lang, title }: {
  path: string;
  lang: UiLanguage;
  title: string;
}) {
  const [dir, name] = splitFilePath(path);
  return (
    <div className="h-full flex flex-col items-center justify-center gap-1.5 text-center px-8 select-none">
      <FileGlyphIcon className="w-9 h-9 text-content-disabled mb-1" />
      <div className="text-sm font-semibold text-content-primary">{title}</div>
      <div className="text-xs text-content-secondary max-w-md truncate" title={path}>
        {dir && <span className="text-content-disabled">{dir}</span>}
        {name}
      </div>
      <div className="text-xs text-content-disabled mt-1">{t(lang, 'file_deleted_hint')}</div>
    </div>
  );
}

/**
 * 纵向滚动条存在性检测（代码/diff 内容区共用）
 *
 * 溢出裁剪发生在 padding box，scrollbar-gutter 拦不住横向溢出的内容——
 * 无纵向滚动条时文字会一直画进预留槽。渐隐层必须知道自己该让位
 * （有滚动条：right 8px）还是贴边（无滚动条：right 0 盖住预留槽）。
 */
function useHasVScrollbar(ref: React.RefObject<HTMLDivElement | null>): boolean {
  const [has, setHas] = useState(false);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setHas(el.scrollHeight > el.clientHeight + 1);
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    // 内容增减（首帧高亮/字体加载/截断标记）同样改变 scrollHeight
    if (el.firstElementChild) ro.observe(el.firstElementChild);
    return () => ro.disconnect();
  }, [ref]);
  return has;
}

/**
 * 右缘渐隐层（代码/diff 内容区共用）
 *
 * 绝对定位的渐变层盖在内容右缘，提示"横向还有更多内容"；常驻渲染——
 * 内容不超宽时该区域只有代码列的右内边距空白，渐变不可见。
 * right 由调用方按纵向滚动条存在性传入：有滚动条让位 8px（滚动条宽度，
 * .preview-scroll ::-webkit-scrollbar width）；无滚动条贴 0，把预留槽
 * 一起盖进渐变，避免"渐隐结束后文字又在槽里回显"。
 * bottom 10px = 横向滚动条高度（横向溢出必然伴随横向滚动条，渐隐可见时
 * 该值恒正确）。
 */
function RightFadeOverlay({ right }: { right: number }) {
  return (
    <div
      aria-hidden="true"
      className="pointer-events-none absolute top-0 bottom-[10px] w-7"
      style={{ right, background: 'linear-gradient(to right, transparent, var(--bg-card))' }}
    />
  );
}

/**
 * 把整段高亮 HTML 拆成逐逻辑行（跨行 span 在行尾闭合、下一行重新打开）。
 *
 * hljs 生成的标签可能跨行（多行字符串/注释）：按行渲染行号时不能简单
 * split('\n')，否则每行的 span 栈会错位、后续行整片丢失高亮。这里在
 * 每个换行处按当前打开标签栈补闭合，并在下一行原样重开（保留 class）。
 *
 * 输入契约：只接受 hljs.highlight 的输出或 escapeHtml 后的纯文本——
 * 标签解析按「下一个 >」终结、不支持属性值含 > / HTML 注释 / 跨行标签，
 * 传入任意原始 HTML 会破坏 span 栈。行数与 content.split('\n') 严格一致。
 *
 * @param html - 完整高亮 HTML（或转义后的纯文本）
 * @returns 每个逻辑行对应的 HTML 片段
 */
function splitHtmlLines(html: string): string[] {
  if (!html) return [];
  const lines: string[] = [];
  const stack: string[] = [];
  let current = '';
  let index = 0;
  const closeStack = () => stack.slice().reverse()
    .map((tag) => `</${tag.match(/^<\s*([a-zA-Z0-9-]+)/)?.[1] ?? 'span'}>`)
    .join('');
  while (index < html.length) {
    const ch = html[index]!;
    if (ch === '<') {
      const end = html.indexOf('>', index);
      if (end < 0) {
        current += html.slice(index);
        break;
      }
      const tag = html.slice(index, end + 1);
      current += tag;
      if (/^<\//.test(tag)) {
        stack.pop();
      } else if (!/\/>$/.test(tag) && !/^<\s*(br|hr|img|input|wbr)\b/i.test(tag)) {
        stack.push(tag);
      }
      index = end + 1;
      continue;
    }
    if (ch === '\n') {
      lines.push(current + closeStack());
      current = stack.join('');
      index += 1;
      continue;
    }
    current += ch;
    index += 1;
  }
  lines.push(current + closeStack());
  return lines;
}

/** 行号槽宽度：按最大行号位数自适应（千行 4 位、万行 5 位……），
 *  全列统一同一宽度（恒定不突变），数字右缘留 12px 呼吸 */
function gutterWidth(maxLineNo: number): number {
  return 24 + String(maxLineNo).length * 9;
}

/** 行号槽底色：内容文字色 7% 混入卡片底（中性色阶，不偏绿）；sticky 层
 *  必须不透明，否则横向滚动时内容会从行号格下穿透 */
const GUTTER_BG = 'color-mix(in srgb, var(--text-primary) 7%, var(--bg-card))';

/**
 * 行号槽格（sticky 固定左侧，逐行自带不透明底色）
 *
 * 行号槽底色必须按「行」铺而不是整列绝对定位块：横向滚动时绝对定位块
 * 会随内容卷走，与 sticky 行号格错位（顶部/底部留白区的底色槽块会
 * 出现位移）。每一行（含留白行）都是独立 flex 行，行号格 sticky 固定，
 * 与 DiffView 的行号格结构保持一致。
 */
function GutterCell({ width, className = '', children }: {
  width: number;
  /** 附加样式类（对齐/文字色等；底色由组件统一提供） */
  className?: string;
  children?: ReactNode;
}) {
  return (
    <span
      aria-hidden="true"
      className={`sticky left-0 z-10 shrink-0 select-none tabular-nums ${className}`}
      style={{ width, backgroundColor: GUTTER_BG }}
    >
      {children}
    </span>
  );
}

/**
 * 代码视图：单一滚动容器（行号列 sticky left + 代码），
 * 纵向滚动行号同步翻动，横向滚动行号固定可见。
 *
 * 逐逻辑行渲染（行号格 + 内容格同行）：换行模式下内容格内部折行，行号
 * 始终与逻辑行首行对齐；不换行与换行共用同一行结构，只有内容格的
 * white-space 不同——两种模式的行号槽、内边距、字号、行高完全一致。
 * 顶部/底部留白同样以 flex 行渲染（行号格 sticky 且带底色），横向滚动
 * 时留白区的行号槽底色与行号格一同固定。
 * 字号/行高与全局 pre code.hljs 规则（13px / 1.7）严格一致。
 */
export function CodeView({ content, path, truncated, truncatedLabel, wrap = false, autoFollow = false, showFade = true, autoHeight = false, startLine = 1 }: {
  content: string;
  path: string;
  truncated: boolean;
  truncatedLabel: string;
  /** 自动换行（工具结果卡使用；文件预览保持不换行） */
  wrap?: boolean;
  /** 流式内容追加时，用户位于底部附近则自动跟随 */
  autoFollow?: boolean;
  /** 显示右侧横向溢出渐隐（工具卡关闭以获得贴边滚动条） */
  showFade?: boolean;
  /** 高度随内容自适应（工具卡）；文件预览保持填满容器 */
  autoHeight?: boolean;
  /** 首行行号（工具输出可能从文件中间 offset 开始） */
  startLine?: number;
}) {
  const lines = useMemo(() => (content ? content.split('\n') : []), [content]);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const hasVScrollbar = useHasVScrollbar(scrollerRef);
  useEffect(() => {
    const el = scrollerRef.current;
    if (!el || !autoFollow) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight >= 80) return;
    // 每帧最多触底一次，避免逐 token 滚动造成抖动
    requestAnimationFrame(() => {
      const target = scrollerRef.current;
      if (target && target.scrollHeight - target.scrollTop - target.clientHeight < 80) {
        target.scrollTop = target.scrollHeight;
      }
    });
  }, [content, autoFollow]);

  const highlightedHtml = useMemo(() => {
    if (!content) return null;
    const ext = path.includes('.') ? path.split('.').pop()!.toLowerCase() : '';
    const language = EXT_LANG[ext];
    try {
      if (language && hljs.getLanguage(language)) {
        return hljs.highlight(content, { language, ignoreIllegals: true }).value;
      }
      return hljs.highlight(content, { language: 'plaintext', ignoreIllegals: true }).value;
    } catch {
      return null;
    }
  }, [content, path]);
  const lineHtml = useMemo(
    () => splitHtmlLines(highlightedHtml ?? escapeHtml(content)),
    [highlightedHtml, content],
  );

  if (lines.length === 0) {
    return <div className="h-full" />;
  }

  // 行号槽宽度按最大行号位数自适应（千行文件 4 位、万行 5 位……）
  const gutterW = gutterWidth(startLine + lines.length - 1);

  return (
    <div className={autoHeight ? "relative" : "relative h-full"}>
      <div
        ref={scrollerRef}
        className={`${autoHeight ? "max-h-72" : "h-full"} preview-scroll overflow-auto`}
        /* 恒定预留纵向滚动条位置：内容不满一屏时右侧同样留白，
            打开不同文件时内容右缘不左右跳动 */
        style={{ scrollbarGutter: 'stable' }}
      >
        <div className={`${wrap ? 'w-full' : 'w-max'} min-w-full min-h-full font-mono text-[13px] leading-[1.7]`}>
          {/* 顶部留白行：与代码行同构（flex 行 + sticky 行号格），横向滚动时
              留白区的行号槽底色与行号格一起固定，不被内容卷走 */}
          <div className="flex h-3" aria-hidden="true">
            <GutterCell width={gutterW} />
          </div>
          {lines.map((_, i) => (
            <div key={i} className="flex">
              {/* 行号格：sticky 固定左侧；每个逻辑行一格，与首行对齐 */}
              <GutterCell width={gutterW} className="text-right pr-3 text-content-disabled">
                {startLine + i}
              </GutterCell>
              {/* 内容格：不换行 whitespace-pre / 换行 whitespace-pre-wrap；
                  两者除折行行为外排版完全相同 */}
              <span
                className={`block pl-3 pr-8 text-content-primary ${wrap ? 'flex-1 whitespace-pre-wrap break-words [overflow-wrap:anywhere]' : 'whitespace-pre'}`}
                dangerouslySetInnerHTML={{ __html: lineHtml[i] ?? '' }}
              />
            </div>
          ))}
          {truncated && (
            <div className="flex pt-2">
              <GutterCell width={gutterW} />
              <span className="block min-w-0 pl-3 pr-8 text-xs text-content-disabled font-sans">{truncatedLabel}</span>
            </div>
          )}
          {/* 底部留白行 */}
          <div className="flex h-3" aria-hidden="true">
            <GutterCell width={gutterW} />
          </div>
        </div>
      </div>
      {showFade && <RightFadeOverlay right={hasVScrollbar ? 8 : 0} />}
    </div>
  );
}

// ---- diff 视图（局部 hunk 结构：只显示增减 + 少量上下文） ----

/** diff 单行：删除行取旧文件行号 oldNo，新增/上下文行取新文件行号 newNo */
interface DiffLine {
  oldNo: number | null;
  newNo: number;
  type: 'ctx' | 'add' | 'del';
  text: string;
}

/** diff hunk：头标注新旧文件起点行号，块内为内容行 */
interface DiffHunk {
  oldStart: number;
  newStart: number;
  lines: DiffLine[];
}

/**
 * 解析 unified diff（后端输出少量上下文的局部 hunk）。
 * 按 @@ 块头切分为 hunk，块内行号从块头起点各自计数：
 * 上下文/新增推进新行号，删除推进旧行号——删除行与新增行各自对应正确的行号。
 */
function parseUnifiedDiff(diff: string): DiffHunk[] {
  const hunks: DiffHunk[] = [];
  let oldNo = 0;
  let newNo = 0;
  let cur: DiffHunk | null = null;
  for (const raw of diff.split('\n')) {
    if (raw.startsWith('@@')) {
      const m = raw.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (m) {
        oldNo = parseInt(m[1]!, 10);
        newNo = parseInt(m[2]!, 10);
      }
      cur = { oldStart: oldNo, newStart: newNo, lines: [] };
      hunks.push(cur);
      continue;
    }
    if (
      raw.startsWith('diff --git') || raw.startsWith('index ') || raw.startsWith('--- ') ||
      raw.startsWith('+++ ') || raw.startsWith('new file') || raw.startsWith('deleted file') ||
      raw.startsWith('Binary files') || raw.startsWith('old mode') || raw.startsWith('new mode') ||
      raw.startsWith('\\')
    ) {
      continue;
    }
    if (!cur) continue; // 文件头之后的空行/结构行，未进入 hunk 时忽略
    const ch = raw.charAt(0);
    if (ch === '+') {
      cur.lines.push({ oldNo: null, newNo: newNo++, type: 'add', text: raw.slice(1) });
    } else if (ch === '-') {
      cur.lines.push({ oldNo: oldNo++, newNo, type: 'del', text: raw.slice(1) });
    } else {
      // 上下文行（前导空格；空串视为空上下文行）
      cur.lines.push({ oldNo: oldNo++, newNo: newNo++, type: 'ctx', text: ch === ' ' ? raw.slice(1) : raw });
    }
  }
  return hunks;
}

/**
 * diff 视图：以"变更分组"呈现局部增减。
 * 每个 hunk 以细边框矩形分组，组间留出间距，多处改动各自独立、易于区分。
 * 组内删除行显示旧文件行号、新增/上下文行显示新文件行号，行首 +/- 与
 * 底色区分增删。
 */
/** diff 行类型 → 渲染样式。
 *  分割线用色阶区分：行号槽底色加深一档（18% 且混入不透明卡片底色），
 *  内容区 14% 透明底——两档色差自然勾出行号槽右缘，无需边框线。
 *  行号槽为 sticky 悬浮层，底色必须不透明（与 --bg-card 混合而非
 *  transparent），否则横向滚动时内容会从行号格下穿透。 */
function diffLineStyles(type: DiffLine['type']): {
  rowStyle?: React.CSSProperties;
  gutterStyle?: React.CSSProperties;
  gutterTextCls: string;
  textCls: string;
} {
  if (type === 'add') {
    return {
      gutterStyle: {
        backgroundColor: 'color-mix(in srgb, var(--success) 38%, var(--bg-card))',
        boxShadow: 'inset 3px 0 0 var(--success)',
        color: 'var(--success)',
      },
      gutterTextCls: '',
      rowStyle: { backgroundColor: 'color-mix(in srgb, var(--success) 14%, transparent)' },
      textCls: 'text-diff-add',
    };
  }
  if (type === 'del') {
    return {
      gutterStyle: {
        backgroundColor: 'color-mix(in srgb, var(--error) 38%, var(--bg-card))',
        boxShadow: 'inset 3px 0 0 var(--error)',
        color: 'var(--error)',
      },
      gutterTextCls: '',
      rowStyle: { backgroundColor: 'color-mix(in srgb, var(--error) 14%, transparent)' },
      textCls: 'text-diff-del',
    };
  }
  return {
    // diff 上下文行：中性色阶，不透明防滚动穿透
    gutterStyle: { backgroundColor: GUTTER_BG },
    gutterTextCls: 'text-content-disabled',
    textCls: 'text-content-primary',
  };
}

export function DiffView({ content, emptyHint, truncated, truncatedLabel, wrap = false, autoFollow = false, showFade = true, autoHeight = false }: {
  content: string;
  emptyHint: string;
  truncated: boolean;
  truncatedLabel: string;
  /** 自动换行（工具结果卡使用；文件预览保持不换行） */
  wrap?: boolean;
  /** 流式内容追加时，用户位于底部附近则自动跟随 */
  autoFollow?: boolean;
  /** 显示右侧横向溢出渐隐（工具卡关闭以获得贴边滚动条） */
  showFade?: boolean;
  /** 高度随内容自适应（工具卡）；文件预览保持填满容器 */
  autoHeight?: boolean;
}) {
  const hunks = useMemo(() => parseUnifiedDiff(content), [content]);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const hasVScrollbar = useHasVScrollbar(scrollerRef);
  useEffect(() => {
    const el = scrollerRef.current;
    if (!el || !autoFollow) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight >= 80) return;
    // 每帧最多触底一次，避免逐 token 滚动造成抖动
    requestAnimationFrame(() => {
      const target = scrollerRef.current;
      if (target && target.scrollHeight - target.scrollTop - target.clientHeight < 80) {
        target.scrollTop = target.scrollHeight;
      }
    });
  }, [content, autoFollow]);
  // 行号格宽度按 hunk 内最大行号位数自适应（新旧行号取大），全 diff 统一
  const maxLineNo = hunks.reduce((m, h) => Math.max(
    m, ...h.lines.map((r) => Math.max(r.oldNo ?? 0, r.newNo)),
  ), 0);
  const gutterW = gutterWidth(maxLineNo);
  if (hunks.length === 0) {
    return <div className={`${autoHeight ? "py-6" : "h-full"} flex items-center justify-center text-sm text-content-secondary`}>{emptyHint}</div>;
  }
  return (
    <div className={autoHeight ? "relative" : "relative h-full"}>
      <div
        ref={scrollerRef}
        className={`${autoHeight ? "max-h-72" : "h-full"} preview-scroll overflow-auto`}
        style={{ scrollbarGutter: 'stable' }}
      >
        {/* 逐行 row 结构（每行横跨全部内容宽度并自带底色，行号格为行内
            sticky 单元）：底色长度天然等于最宽行，全局一致不长短不齐 */}
        <div className={`${wrap ? 'w-full' : 'w-max'} min-w-full min-h-full font-mono text-[13px] leading-[1.7]`}>
          {hunks.map((h, hi) => (
            <div key={hi} className={`border-y border-r border-border-light ${hi > 0 ? 'mt-3' : ''}`}>
              {h.lines.map((r, i) => {
                const s = diffLineStyles(r.type);
                return (
                  <div key={i} className={`flex w-full ${wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre'} ${s.textCls}`} style={s.rowStyle}>
                    {/* 行号格：宽度按最大行号位数自适应且全 diff 统一（位数增长不突变）；
                        sticky 固定在行内；底色比内容区深一档形成分割线；
                        唯一的增减指示位（状态条 + 行号着色） */}
                    <span
                      aria-hidden="true"
                      className={`sticky left-0 z-10 shrink-0 select-none text-right tabular-nums pr-3 ${s.gutterTextCls}`}
                      style={{ ...s.gutterStyle, width: gutterW }}
                    >
                      {r.type === 'del' ? r.oldNo : r.newNo}
                    </span>
                    {/* 内容格：flex-1 撑满行宽，底色由 row 统一提供；不渲染 +/- 协议符号 */}
                    <span className="block flex-1 pl-3 pr-8">{r.text || ' '}</span>
                  </div>
                );
              })}
            </div>
          ))}
          {truncated && (
            <div className="text-xs text-content-disabled mt-2 font-sans pl-3">{truncatedLabel}</div>
          )}
        </div>
      </div>
      {showFade && <RightFadeOverlay right={hasVScrollbar ? 8 : 0} />}
    </div>
  );
}

/** 元信息行：仅展示本地化的读取错误（大小/行数等元信息按需求不再展示） */
export function PreviewMetaLine({ lang, payload }: {
  lang: UiLanguage;
  payload: FileContentPayload;
}) {
  if (payload.error) return <div className="text-xs text-danger mt-0.5 truncate">{locPreviewError(lang, payload.error)}</div>;
  return null;
}

/** 复制全文按钮（内容为空/出错时隐藏） */
export function CopyButton({ lang, payload }: { lang: UiLanguage; payload: FileContentPayload }) {
  const [copied, setCopied] = useState(false);
  const content = payload.content ?? '';

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1500);
    return () => clearTimeout(timer);
  }, [copied]);

  if (payload.error || !content) return null;

  const handleCopy = () => {
    navigator.clipboard.writeText(content).then(() => setCopied(true)).catch(() => undefined);
  };

  return (
    <button
      onClick={handleCopy}
      title={copied ? t(lang, 'copied') : t(lang, 'copy')}
      className="px-2 py-1 text-[11px] font-semibold text-content-secondary glass-option-hover hover:text-content-primary rounded-md transition-colors cursor-pointer shrink-0"
    >
      {copied ? t(lang, 'copied') : t(lang, 'copy')}
    </button>
  );
}

/** 纯文本转义（高亮失败时的兜底渲染） */
function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}
