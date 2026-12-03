/**
 * @fileoverview 预览内容加载指示与渲染状态协议
 *
 * 文件预览的等待链路有三段：读取载荷、等待渲染器代码块、渲染文档/准备媒体。
 * 三段共用一个加载节点，由预览父层（FilePreviewBody）持有，子视图只通过
 * PreviewRenderReporter 上报状态，不再各自绘制加载动画，避免出现“先静态
 * 文字、再换一种动画”的割裂与节点反复重建。
 *
 * @module PreviewLoading
 */

import { t, type UiLanguage } from '../i18n';

/** 渲染状态：进行中 / 已就绪 / 失败。 */
export type PreviewRenderState = 'loading' | 'ready' | 'error';

/** 子视图向父层上报渲染状态的回调。 */
export type PreviewRenderReporter = (state: PreviewRenderState) => void;

/**
 * 统一的预览加载指示
 *
 * @param lang - 当前 UI 语言（加载文案本地化）
 * @returns 居中的旋转指示与加载文案
 */
export default function PreviewLoading({ lang }: { lang: UiLanguage }) {
  return (
    <div className="h-full flex flex-col items-center justify-center gap-2 select-none" role="status" aria-live="polite">
      <span className="w-5 h-5 rounded-full border-2 border-border-medium border-t-primary animate-spin" aria-hidden="true" />
      <span className="text-xs text-content-secondary">{t(lang, 'loading')}</span>
    </div>
  );
}
