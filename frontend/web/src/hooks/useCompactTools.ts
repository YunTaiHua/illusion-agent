/**
 * @fileoverview 输入框工具行窄态上下文
 *
 * PromptInput 用 ResizeObserver 测量工具行可用宽度，空间不足时通过该
 * context 通知底部工具行（Toolbar）切换为合并形态：目录 / Mode /
 * Model / Effort 收进单个按钮的下拉面板。
 *
 * @module useCompactTools
 */

import { createContext, useContext } from "react";

/** 工具行是否处于窄态（默认 false：宽屏保持各控件独立） */
export const CompactToolsContext = createContext(false);

/**
 * 读取工具行窄态标志
 *
 * @returns 是否处于窄态（需要合并控件）
 */
export function useCompactTools(): boolean {
  return useContext(CompactToolsContext);
}
