/**
 * @fileoverview Office 预览公共工具
 *
 * 提供文档预览共用的四类能力：
 * - 文档内链接的协议白名单与点击接管（只放行 http/https 与文内锚点）
 * - base64 解码（大文件下避免逐字符回调开销）
 * - 帧级让出主线程（不按毫秒等待，仅保证加载态先绘制）
 * - 等待图片与字体实际落定（判断“真正就绪”的依据）
 *
 * 这些函数同时服务 DOCX、PPTX 与音视频/PDF 预览，保持行为一致。
 *
 * @module officePreview
 */

/**
 * 过滤文档内的链接目标。
 *
 * 文档来自不受信任的 OOXML，链接可能带控制字符或危险协议；这里只允许
 * 文内锚点和普通网页链接，其余一律视为不可点击。
 *
 * @param value - 文档中声明的链接目标
 * @returns 可安全使用的链接；不允许时返回 null
 */
export function safeOfficeHref(value: string): string | null {
  const href = value.trim();
  if (!href || /[\u0000-\u0020\u007f-\u009f]/u.test(href)) return null;
  if (href.startsWith('#')) return href.length > 1 ? href : null;
  try {
    const url = new URL(href);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
  } catch {
    return null;
  }
}

/**
 * base64 → 字节数组
 *
 * 大文件（几十 MB）下逐字符回调的 Uint8Array.from 开销明显高于显式循环，
 * 这里手动写入以缩短解码占用的主线程时间。
 *
 * @param data - base64 文本
 * @returns 解码后的字节数组
 */
export function officeBytes(data: string): Uint8Array<ArrayBuffer> {
  const binary = atob(data);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

/**
 * 等待浏览器完成一轮绘制
 *
 * 解析/渲染是主线程同步重活；若在同一次任务里直接开始，加载指示永远
 * 来不及上屏。双 rAF 保证加载态先画出来，再把控制权交回重活；不设置
 * 固定等待时长，卸载时可通过 signal 取消。
 *
 * @param signal - 可选的取消信号，abort 后立即 resolve 且不再等待
 * @returns 绘制帧到达后兑现的 Promise
 */
export function nextPaint(signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    let frame = 0;
    const finish = () => {
      cancelAnimationFrame(frame);
      signal?.removeEventListener('abort', finish);
      resolve();
    };
    if (signal?.aborted) { finish(); return; }
    signal?.addEventListener('abort', finish, { once: true });
    frame = requestAnimationFrame(() => { frame = requestAnimationFrame(finish); });
  });
}

/**
 * 等待文档内的图片与字体落定
 *
 * 图片和字体加载完成前，纸张高度与文字排版都不准确，提前判定就绪会让
 * 缩放位置跳动。损坏图片由渲染器保留其降级内容，这里只等待 settled，
 * 不把图片加载失败当作文档失败。
 *
 * @param root - 已渲染的文档根节点
 * @param signal - 取消信号，abort 后立即结束等待
 * @returns 图片与字体全部落定后兑现的 Promise
 */
export function waitForPreviewResources(root: HTMLElement, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const cleanups: (() => void)[] = [];
    const finish = () => {
      cleanups.forEach((cleanup) => cleanup());
      signal.removeEventListener('abort', finish);
      resolve();
    };
    if (signal.aborted) { finish(); return; }
    signal.addEventListener('abort', finish, { once: true });
    const images = Array.from(root.querySelectorAll('img')).map((image) => new Promise<void>((settled) => {
      if (image.complete) { settled(); return; }
      const done = () => {
        image.removeEventListener('load', done);
        image.removeEventListener('error', done);
        settled();
      };
      cleanups.push(done);
      image.addEventListener('load', done, { once: true });
      image.addEventListener('error', done, { once: true });
    }));
    void Promise.all([document.fonts.ready, ...images]).then(finish, finish);
  });
}

/**
 * 为文档预览安装链接净化与点击接管
 *
 * 渲染器会把 OOXML 外链直接写成 `<a href>`；这里统一净化既有节点并监听
 * 后续追加的节点，同时阻止主应用被导航：文内锚点滚动到目标位置，站外
 * 链接改用新窗口打开。
 *
 * @param root - 文档渲染根节点
 * @returns 卸载监听与观察器的清理函数
 */
export function installOfficeLinks(root: HTMLElement): () => void {
  const sanitize = (node: ParentNode) => {
    const links = Array.from(node.querySelectorAll('a[href], a[xlink\\:href]'));
    if (node instanceof Element && node.matches('a[href], a[xlink\\:href]')) links.push(node);
    for (const link of links) {
      for (const name of ['href', 'xlink:href']) {
        const href = link.getAttribute(name);
        if (href && !safeOfficeHref(href)) link.removeAttribute(name);
      }
      link.setAttribute('target', '_blank');
      link.setAttribute('rel', 'noopener noreferrer');
    }
  };
  sanitize(root);
  const observer = new MutationObserver((records) => {
    for (const record of records) {
      if (record.type === 'attributes' && record.target instanceof Element) sanitize(record.target);
      for (const node of record.addedNodes) if (node instanceof Element) sanitize(node);
    }
  });
  observer.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ['href', 'xlink:href'] });
  const click = (event: MouseEvent) => {
    const link = event.target instanceof Element ? event.target.closest('a') : null;
    if (!link) return;
    const href = safeOfficeHref(link.getAttribute('href') ?? link.getAttribute('xlink:href') ?? '');
    event.preventDefault();
    if (href?.startsWith('#')) {
      root.querySelector(`[id="${CSS.escape(href.slice(1))}"], [name="${CSS.escape(href.slice(1))}"]`)?.scrollIntoView({ block: 'nearest' });
    } else if (href) {
      window.open(href, '_blank', 'noopener,noreferrer');
    }
  };
  root.addEventListener('click', click, true);
  return () => { observer.disconnect(); root.removeEventListener('click', click, true); };
}
