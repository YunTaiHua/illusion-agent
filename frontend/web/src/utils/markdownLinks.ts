/**
 * @fileoverview Markdown 链接分类与本地路径解析
 *
 * 共享 Markdown 渲染层需要把链接分为三类：外部网址（在内置浏览器打开）、
 * 本地文件（在预览列打开）与其他协议/文档内锚点。本地文件链接在 rehype
 * 消毒前会被改写为内部协议，避免 Windows 盘符（`C:/...`）与 `file://`
 * 被协议白名单剥离；渲染层再解码并按文档目录解析相对路径。
 *
 * @module markdownLinks
 */

/** 本地文件链接在 rehype 消毒前的内部协议前缀 */
export const MARKDOWN_FILE_HREF_PREFIX = 'illusion-file:';

/** Markdown 链接分类 */
export type MarkdownHrefKind = 'external' | 'file' | 'anchor' | 'other';

const EXTERNAL_HTTP_RE = /^https?:\/\//i;
const FILE_URL_RE = /^file:\/\//i;
const WINDOWS_ABS_RE = /^[a-zA-Z]:[\\/]/;
const UNC_RE = /^\\\\/;
const SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;
const LINE_SUFFIX_RE = /:\d+(?::\d+)?$/;

/**
 * 对 Markdown 中的 href 分类。
 *
 * - external：http(s) 与协议相对地址（`//host/...`）
 * - file：本地绝对/相对路径与 `file://` 地址
 * - anchor：文档内锚点（`#...`）
 * - other：mailto、javascript 等其余协议
 *
 * @param href - Markdown 原始链接地址
 * @returns 链接分类
 */
export function classifyMarkdownHref(href: string): MarkdownHrefKind {
  const raw = href.trim();
  if (!raw) return 'other';
  if (raw.startsWith('#')) return 'anchor';
  // 仅查询串（?x=y）不是本地文件路径，保持原样交由默认链接处理
  if (raw.startsWith('?')) return 'other';
  if (EXTERNAL_HTTP_RE.test(raw)) return 'external';
  // 协议相对地址（//example.com/path）按外部链接处理，渲染时补 https:
  if (raw.startsWith('//') && !UNC_RE.test(raw)) return 'external';
  if (FILE_URL_RE.test(raw)) return 'file';
  // Windows 绝对路径（盘符 / UNC）必须在通用协议判断之前识别；
  // 同时兼容 Markdown 解析器把反斜杠百分号编码的形态（C:%5C...）
  const decoded = safeDecodePath(raw);
  if (WINDOWS_ABS_RE.test(raw) || UNC_RE.test(raw)) return 'file';
  if (WINDOWS_ABS_RE.test(decoded) || UNC_RE.test(decoded)) return 'file';
  if (raw.startsWith('/')) return 'file';
  if (SCHEME_RE.test(raw)) return 'other';
  return 'file';
}

/** 把原始 href 编码为内部文件协议（可安全通过 rehype-sanitize 协议白名单） */
export function encodeMarkdownFileHref(href: string): string {
  return `${MARKDOWN_FILE_HREF_PREFIX}${encodeURIComponent(href)}`;
}

/** 解码内部文件协议；非内部协议返回 null */
export function decodeMarkdownFileHref(href: string): string | null {
  if (!href.startsWith(MARKDOWN_FILE_HREF_PREFIX)) return null;
  try {
    return decodeURIComponent(href.slice(MARKDOWN_FILE_HREF_PREFIX.length));
  } catch {
    return null;
  }
}

/** 解码 Markdown 路径中的百分号转义；畸形转义按原串处理 */
function safeDecodePath(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

/**
 * 归一化本地路径：统一 `/` 分隔并折叠 `.` / `..`，保留 Windows 盘符与 UNC 前缀。
 *
 * @param input - 原始本地路径
 * @returns 归一化后的路径（`/` 分隔）
 */
export function normalizeMarkdownFilePath(input: string): string {
  const raw = input.replace(/\\/g, '/');
  const unc = raw.startsWith('//');
  const driveMatch = /^([a-zA-Z]:)(?:\/|$)/.exec(raw);
  const drive = driveMatch?.[1] ?? '';
  const rest = drive ? raw.slice(drive.length) : raw;
  const absolute = unc || rest.startsWith('/');
  const segments: string[] = [];
  for (const segment of rest.split('/')) {
    if (!segment || segment === '.') continue;
    if (segment === '..') {
      if (segments.length > 0 && segments[segments.length - 1] !== '..') segments.pop();
      else if (!absolute) segments.push('..');
      continue;
    }
    segments.push(segment);
  }
  if (drive) return `${drive}/${segments.join('/')}`;
  if (unc) return `//${segments.join('/')}`;
  return `${absolute ? '/' : ''}${segments.join('/')}`;
}

/** 去掉链接末尾的行号/列号后缀（`foo.py:12`、`foo.py:12:3`） */
function stripLineSuffix(path: string): string {
  return path.replace(LINE_SUFFIX_RE, '');
}

/**
 * 解析本地文件链接为可交给预览列打开的路径。
 *
 * 相对路径按 `docDir`（当前 Markdown 文档所在目录）解析；文档目录本身可
 * 为工作区相对路径或绝对路径。`file://` 与 Windows 绝对路径统一转为 `/`
 * 分隔；链接末尾的 `#锚点` / `?查询` 以及 `:行号` 后缀会被剥离。
 *
 * @param href - Markdown 中的原始（或解码后的）链接地址
 * @param docDir - 文档所在目录（聊天正文缺省为工作区根）
 * @returns 解析后的路径；不可作为本地文件链接时返回 null
 */
export function resolveMarkdownFileHref(href: string, docDir?: string): string | null {
  const trimmed = href.trim();
  if (!trimmed || classifyMarkdownHref(trimmed) !== 'file') return null;
  // 先按 URL 语义剥离 fragment / query，再做百分号解码（%23 属于文件名）
  const suffixIndex = trimmed.search(/[?#]/);
  let path = suffixIndex >= 0 ? trimmed.slice(0, suffixIndex) : trimmed;
  if (!path) return null;
  if (FILE_URL_RE.test(path)) {
    let rest = path.replace(/^file:\/\//i, '');
    // 本地主机（file://localhost/...）去掉主机段；其余主机映射为 UNC（//host/...）
    if (!rest.startsWith('/')) {
      const slash = rest.indexOf('/');
      const host = slash >= 0 ? rest.slice(0, slash) : rest;
      const tail = slash >= 0 ? rest.slice(slash) : '';
      rest = host.toLowerCase() === 'localhost' ? (tail || '/') : `//${host}${tail}`;
    }
    path = safeDecodePath(rest);
    // file:///C:/... → C:/...（Windows 盘符前多出的根斜杠）
    if (/^\/[a-zA-Z]:[\\/]/.test(path)) path = path.slice(1);
    return normalizeMarkdownFilePath(stripLineSuffix(path));
  }
  path = stripLineSuffix(safeDecodePath(path));
  if (!path) return null;
  if (WINDOWS_ABS_RE.test(path) || UNC_RE.test(path) || path.startsWith('/')) {
    return normalizeMarkdownFilePath(path);
  }
  if (!docDir) return normalizeMarkdownFilePath(path);
  const base = docDir.replace(/\\/g, '/').replace(/\/+$/, '');
  return normalizeMarkdownFilePath(base ? `${base}/${path}` : path);
}
