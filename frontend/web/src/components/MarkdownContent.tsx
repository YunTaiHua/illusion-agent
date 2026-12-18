/**
 * @fileoverview 共享 Markdown 渲染层
 *
 * 聊天正文、思考过程和文件预览共用同一套插件链与安全策略。媒体资源通过
 * 上下文中的 resolveMedia 解析（相对文档目录或工作区），外链图片/视频
 * 直接渲染，本地资源经已认证 WebSocket 读取后以 data URL 呈现。
 *
 * @module MarkdownContent
 */

import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize, { defaultSchema, type Options as SanitizeOptions } from 'rehype-sanitize';
import type { Plugin, PluggableList } from 'unified';
import 'highlight.js/styles/github.css';
import { t, type UiLanguage } from '../i18n';
import { openImagePreview } from '../utils/imagePreview';
import {
  MARKDOWN_FILE_HREF_PREFIX, classifyMarkdownHref, decodeMarkdownFileHref,
  encodeMarkdownFileHref, resolveMarkdownFileHref,
} from '../utils/markdownLinks';

/** HTML 消毒 schema：过滤脚本/事件属性，允许高亮类名与内联图片协议 */
export const sanitizeSchema: SanitizeOptions = {
  ...defaultSchema,
  tagNames: [...(defaultSchema.tagNames ?? []), 'video', 'audio', 'source'],
  attributes: {
    ...defaultSchema.attributes,
    '*': [...(defaultSchema.attributes?.['*'] ?? []), 'className'],
    video: ['src', 'controls', 'poster', 'preload', 'width', 'height', 'loop', 'muted', 'playsInline'],
    audio: ['src', 'controls', 'preload', 'loop'],
    source: ['src', 'type'],
  },
  protocols: {
    ...defaultSchema.protocols,
    href: [...(defaultSchema.protocols?.href ?? []), 'illusion-file'],
    src: [...(defaultSchema.protocols?.src ?? []), 'data'],
  },
};

/**
 * 本地文件链接改写插件（必须位于 rehypeRaw 之后、消毒之前）
 *
 * 把本地文件链接改写成内部 `illusion-file:` 协议，避免 Windows 盘符
 * （`C:/...`）与 `file://` 地址被消毒协议的 href 白名单剥离；渲染层
 * 再解码并按文档目录解析为预览列可打开的路径。
 */
const rehypeFileLinks: Plugin = () => (tree) => {
  const visit = (node: unknown): void => {
    if (!node || typeof node !== 'object') return;
    const element = node as {
      tagName?: unknown;
      properties?: Record<string, unknown>;
      children?: unknown[];
    };
    if (element.tagName === 'a' && element.properties && typeof element.properties.href === 'string') {
      const { href } = element.properties;
      if (classifyMarkdownHref(href) === 'file') {
        element.properties.href = encodeMarkdownFileHref(href);
      }
    }
    element.children?.forEach(visit);
  };
  visit(tree);
};

/** 共用的 rehype 插件链：代码高亮 → 原始 HTML → 文件链接改写 → 消毒 */
export const rehypePlugins: PluggableList = [
  rehypeHighlight,
  rehypeRaw,
  rehypeFileLinks,
  [rehypeSanitize, sanitizeSchema],
];

/** 本地媒体解析结果 */
export interface ResolvedMedia {
  mime: string;
  data: string;
}

/** 媒体解析器：path 为 Markdown 中的原始地址，docDir 为文档所在目录 */
export type MediaResolver = (path: string, docDir?: string) => Promise<ResolvedMedia | null>;

export const MediaResolveContext = createContext<MediaResolver | null>(null);

/** Markdown 链接动作（由宿主注入；缺省时外部链接退回浏览器新标签行为） */
export interface MarkdownLinkActions {
  /** 在预览列（右栏）打开本地文件；path 已按当前文档目录解析 */
  openFile: (path: string) => void;
  /** 在内置浏览器中打开外部网址 */
  openExternal: (url: string) => void;
}

export const MarkdownLinkContext = createContext<MarkdownLinkActions | null>(null);

/** 图片被 Markdown 链接包裹时为 true：点击应跟随链接，不再打开图片灯箱 */
const LinkedImageContext = createContext(false);

const URL_PATTERN = /^https?:\/\/[^\s<>()`"']+$/;
const IMAGE_URL_RE = /\.(png|jpe?g|gif|webp|bmp|svg|avif|ico)(\?.*)?(#.*)?$/i;
const REMOTE_URL_RE = /^(https?:|data:)/i;

/** 解码 Markdown 中的本地路径；畸形百分号转义按原串处理，不让异常冒泡。 */
function decodeLocalPath(src: string): string {
  try {
    return decodeURIComponent(src.split(/[?#]/)[0]!);
  } catch {
    return src;
  }
}
const VIDEO_URL_RE = /\.(mp4|webm|mov|m4v|mkv|ogv)(\?.*)?(#.*)?$/i;
const AUDIO_URL_RE = /\.(mp3|wav|m4a|ogg|opus|flac|aac|weba)(\?.*)?(#.*)?$/i;

function codeUrl(text: string): string | undefined {
  const href = text.trim().replace(/[),.;!?]+$/, '');
  if (!URL_PATTERN.test(href)) return undefined;
  try {
    return new URL(href).toString();
  } catch {
    return undefined;
  }
}

function extractLanguage(props: Record<string, unknown>): string | undefined {
  const className = (props.className as string) || '';
  const match = className.match(/language-(\w+)/);
  return match?.[1];
}

function extractText(children: React.ReactNode): string {
  return React.Children.toArray(children)
    .map((child) => {
      if (typeof child === 'string') return child;
      if (typeof child === 'number') return String(child);
      if (React.isValidElement(child) && (child.props as { children?: React.ReactNode }).children) {
        return extractText((child.props as { children: React.ReactNode }).children);
      }
      return '';
    })
    .join('');
}

function trimCodeTrailingLines(children: React.ReactNode): React.ReactNode {
  return React.Children.map(children, (child) => {
    if (!React.isValidElement(child)) return child;
    const el = child as React.ReactElement<{ children?: React.ReactNode }>;
    if (typeof el.type === 'string' && el.type === 'code') {
      const arr = React.Children.toArray(el.props.children);
      while (arr.length && typeof arr[arr.length - 1] === 'string' && String(arr[arr.length - 1]).trim() === '') arr.pop();
      const last = arr[arr.length - 1];
      if (typeof last === 'string' && /\n+$/.test(last)) arr[arr.length - 1] = last.replace(/\n+$/, '');
      return React.cloneElement(el, undefined, ...arr);
    }
    return el;
  });
}

const urlTransform = (url: string, key: string): string => {
  if (key === 'src' && url.startsWith('data:')) return url;
  // 本地文件链接已由 rehypeFileLinks 改写为内部协议，须原样保留
  if (url.startsWith(MARKDOWN_FILE_HREF_PREFIX)) return url;
  return defaultUrlTransform(url);
};

function CodeCopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      className={`code-copy-btn${copied ? ' copied' : ''}`}
      onClick={() => {
        navigator.clipboard.writeText(text).then(() => {
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        });
      }}
      title="复制"
    >
      <span className="copy-icon">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeLinecap="round">
          <path d="M6.2513 6.24935V2.91602H17.0846V13.7493H13.7513M13.7513 6.24935V17.0827H2.91797V6.24935H13.7513Z" />
        </svg>
      </span>
      <span className="copy-check">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeLinecap="square">
          <path d="M5 11.9657L8.37838 14.7529L15 5.83398" />
        </svg>
      </span>
    </button>
  );
}

/** 代码块换行切换按钮。 */
function CodeWrapButton({ wrap, onToggle, lang }: { wrap: boolean; onToggle: () => void; lang: UiLanguage }) {
  return (
    <button
      className="code-copy-btn"
      onClick={onToggle}
      title={wrap ? t(lang, 'disable_wrap') : t(lang, 'enable_wrap')}
      aria-label={wrap ? t(lang, 'disable_wrap') : t(lang, 'enable_wrap')}
    >
      <span className="copy-icon">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round">
          <path d="M3 5h14M3 9h10a3 3 0 0 1 0 6h-3m2-2-2 2 2 2M3 13h2" />
        </svg>
      </span>
    </button>
  );
}

/**
 * Markdown 代码块：语言标签、换行切换与复制按钮。
 *
 * 默认不换行并保留横向滚动；打开换行后按容器宽度折行。
 */
function CodeBlock({ lang, language, rawText, preProps, children }: {
  lang: UiLanguage;
  language: string;
  rawText: string;
  preProps: React.ComponentPropsWithoutRef<'pre'>;
  children: React.ReactNode;
}) {
  const [wrap, setWrap] = useState(false);
  return (
    <div className="code-block-wrap">
      <div className="code-block-header">
        <span className="code-lang-label">{language}</span>
        <div className="flex items-center gap-2">
          <CodeCopyButton text={rawText} />
          <CodeWrapButton wrap={wrap} onToggle={() => setWrap(!wrap)} lang={lang} />
        </div>
      </div>
      <pre {...preProps} className={`${preProps.className ?? ''} ${wrap ? 'code-wrap' : ''}`}>
        {trimCodeTrailingLines(children)}
      </pre>
    </div>
  );
}

/** 媒体卡：本地/外链图片统一展示，点击在应用内放大 */
function MediaImage({ src, alt, docDir, lang }: {
  src?: string; alt?: string; docDir?: string; lang: UiLanguage;
}) {
  const resolver = useContext(MediaResolveContext);
  const linked = useContext(LinkedImageContext);
  const [resolved, setResolved] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const remote = !!src && REMOTE_URL_RE.test(src);
  // 非远程地址（相对路径、Windows/Unix 绝对路径）一律交给后端做包含性校验
  const local = !!src && !remote;
  // 远程图片加载失败同样降级为文本占位（与本地不可读一致）
  useEffect(() => {
    setFailed(false);
  }, [src]);

  useEffect(() => {
    if (!local || !resolver || !src) return;
    let cancelled = false;
    setResolved(null);
    setFailed(false);
    resolver(decodeLocalPath(src), docDir)
      .then((media) => {
        if (cancelled) return;
        if (media) setResolved(`data:${media.mime};base64,${media.data}`);
        else setFailed(true);
      })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [docDir, local, resolver, src]);

  const display = remote ? src : resolved;
  if (!display && !failed) {
    return <span className="my-1 inline-block h-24 w-40 animate-pulse rounded-lg bg-[var(--badge-bg-subtle)]" aria-label={alt} />;
  }
  if (failed || !display) {
    // 不可显示的媒体不再画破图/描边卡片，退化为一行弱化文本
    const name = alt || src?.split('/').pop() || '';
    return (
      <span className="text-content-disabled" title={src}>
        {t(lang, 'image_blocked').replace('{name}', name)}
      </span>
    );
  }
  if (linked) {
    // 链接内的图片（如 shields.io 徽章）：点击交给外层链接，不弹图片预览
    return (
      <img
        src={display}
        alt={alt ?? ''}
        loading="lazy"
        onError={() => setFailed(true)}
        title={alt || src}
        className="my-1 inline-block h-auto max-w-full align-middle rounded"
      />
    );
  }
  return (
    <button
      type="button"
      onClick={() => openImagePreview(display)}
      className="my-1 inline-block max-w-full align-middle cursor-zoom-in"
      title={alt || src}
    >
      <img src={display} alt={alt ?? ''} loading="lazy" onError={() => setFailed(true)}
        className="h-auto max-w-full rounded" />
    </button>
  );
}

/** 视频/音频链接渲染为可播放卡片（仅限明确的媒体文件地址） */
function MediaLinkCard({ href, label, docDir, lang }: {
  href: string; label: string; docDir?: string; lang: UiLanguage;
}) {
  const resolver = useContext(MediaResolveContext);
  const remote = /^https?:/i.test(href);
  const [src, setSrc] = useState<string | null>(remote ? href : null);
  const [failed, setFailed] = useState(false);
  const video = VIDEO_URL_RE.test(href);

  useEffect(() => {
    setFailed(false);
    setSrc(remote ? href : null);
  }, [href, remote]);

  useEffect(() => {
    if (remote || !resolver) return;
    let cancelled = false;
    resolver(decodeLocalPath(href), docDir)
      .then((media) => {
        if (cancelled) return;
        if (media) setSrc(`data:${media.mime};base64,${media.data}`);
        else setFailed(true);
      })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [docDir, href, remote, resolver]);

  if (failed) {
    return (
      <span className="text-content-disabled" title={href}>
        {t(lang, 'media_blocked').replace('{name}', label || href)}
      </span>
    );
  }
  return (
    <div className="my-2 w-full max-w-md overflow-hidden rounded-xl border border-border-light bg-surface-card-alt">
      {src ? (
        video ? (
          <video src={src} controls preload="metadata" onError={() => setFailed(true)} className="w-full bg-black/85" />
        ) : (
          <audio src={src} controls preload="metadata" onError={() => setFailed(true)} className="w-full px-2 py-3" />
        )
      ) : (
        <div className="h-24 w-full animate-pulse bg-[var(--badge-bg-subtle)]" />
      )}
      <div className="flex items-center gap-2 border-t border-border-light px-2.5 py-1.5 text-[11px] text-content-secondary">
        <span className="truncate">{label || href}</span>
        <span className="ml-auto shrink-0 rounded-full bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 text-[10px]">{video ? 'VIDEO' : 'AUDIO'}</span>
      </div>
    </div>
  );
}

function buildComponents(lang: UiLanguage, docDir: string | undefined, actions: MarkdownLinkActions | null) {
  // 宿主未注入动作（如独立渲染）时，外部链接维持新标签页打开；rel 始终保留
  const externalLinkFallback = actions
    ? { rel: 'noopener noreferrer' }
    : { target: '_blank', rel: 'noopener noreferrer' };
  return {
    p: ({ children, ...rest }: React.ComponentPropsWithoutRef<'p'>) => <p {...rest}>{children}</p>,
    table: ({ children, ...rest }: React.ComponentPropsWithoutRef<'table'>) => (
      <div className="overflow-x-auto"><table {...rest}>{children}</table></div>
    ),
    pre: ({ children, ...rest }: React.ComponentPropsWithoutRef<'pre'>) => {
      const codeChild = children as React.ReactElement<{ className?: string; children?: React.ReactNode }> | undefined;
      const language = extractLanguage((codeChild?.props as Record<string, unknown>) || {}) || 'text';
      const rawText = extractText(codeChild?.props?.children ?? children);
      return (
        <CodeBlock lang={lang} language={language} rawText={rawText} preProps={rest}>
          {children}
        </CodeBlock>
      );
    },
    img: ({ src, alt }: React.ComponentPropsWithoutRef<'img'>) => (
      <MediaImage src={src} alt={alt} docDir={docDir} lang={lang} />
    ),
    a: ({ href, children, ...rest }: React.ComponentPropsWithoutRef<'a'>) => {
      // 本地文件链接已被改写为内部协议：先还原原始地址，媒体链接仍走内联渲染
      const decodedFileHref = href ? decodeMarkdownFileHref(href) : null;
      const mediaHref = decodedFileHref ?? href;
      if (mediaHref && (VIDEO_URL_RE.test(mediaHref) || AUDIO_URL_RE.test(mediaHref))) {
        return <MediaLinkCard href={mediaHref} label={extractText(children)} docDir={docDir} lang={lang} />;
      }
      if (mediaHref && IMAGE_URL_RE.test(mediaHref)) {
        return <MediaImage src={mediaHref} alt={extractText(children)} docDir={docDir} lang={lang} />;
      }
      // 链接内嵌图片（如 [![badge](img)](url)）：点击只跟随链接，不弹图片预览
      const linkedChildren = (
        <LinkedImageContext.Provider value={true}>{children}</LinkedImageContext.Provider>
      );
      // 本地文件链接：按文档目录解析后在预览列打开
      if (decodedFileHref !== null) {
        const filePath = resolveMarkdownFileHref(decodedFileHref, docDir);
        if (filePath) {
          return (
            <a
              {...rest}
              href={decodedFileHref}
              onClick={(event) => {
                event.preventDefault();
                actions?.openFile(filePath);
              }}
            >
              {linkedChildren}
            </a>
          );
        }
      }
      // 外部链接：在内置浏览器打开
      if (href && classifyMarkdownHref(href) === 'external') {
        const url = href.startsWith('//') ? `https:${href}` : href;
        return (
          <a
            {...rest}
            href={url}
            {...externalLinkFallback}
            onClick={(event) => {
              if (!actions) return;
              event.preventDefault();
              actions.openExternal(url);
            }}
          >
            {linkedChildren}
          </a>
        );
      }
      return (
        <a {...rest} href={href} onClick={(event) => event.preventDefault()}>
          {linkedChildren}
        </a>
      );
    },
    code: ({ children, className, ...rest }: React.ComponentPropsWithoutRef<'code'>) => {
      if (!className?.includes('language-')) {
        const url = codeUrl(extractText(children));
        if (url) {
          return (
            <a
              href={url}
              {...externalLinkFallback}
              onClick={(event) => {
                if (!actions) return;
                event.preventDefault();
                actions.openExternal(url);
              }}
              className="break-all"
            >
              {children}
            </a>
          );
        }
      }
      return <code className={className} {...rest}>{children}</code>;
    },
    video: ({ src, children, ...rest }: React.ComponentPropsWithoutRef<'video'>) => (
      <video {...rest} src={src} controls preload="metadata" className="my-2 w-full max-w-md rounded-xl border border-border-light bg-black/85">
        {children}
      </video>
    ),
    audio: ({ src, children, ...rest }: React.ComponentPropsWithoutRef<'audio'>) => (
      <audio {...rest} src={src} controls preload="metadata" className="my-2 w-full max-w-md rounded-xl border border-border-light bg-surface-card-alt px-2 py-2">
        {children}
      </audio>
    ),
  };
}

/** 共享 Markdown 渲染（聊天正文、思考过程与文件预览） */
export default function MarkdownContent({
  text, lang, docDir, className = 'prose max-w-full', remarkPlugins,
}: {
  text: string;
  lang: UiLanguage;
  /** 文档所在目录（文件预览的本地媒体解析基准） */
  docDir?: string;
  className?: string;
  remarkPlugins?: PluggableList;
}) {
  const linkActions = useContext(MarkdownLinkContext);
  const components = useMemo(
    () => buildComponents(lang, docDir, linkActions),
    [docDir, lang, linkActions],
  );
  const plugins = useMemo<PluggableList>(
    () => (remarkPlugins?.includes(remarkGfm) ? remarkPlugins : [remarkGfm, ...(remarkPlugins ?? [])]),
    [remarkPlugins],
  );
  return (
    <div className={className}>
      <ReactMarkdown
        remarkPlugins={plugins}
        rehypePlugins={rehypePlugins}
        urlTransform={urlTransform}
        components={components}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
