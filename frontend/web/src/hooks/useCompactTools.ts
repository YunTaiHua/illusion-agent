/**
 * @fileoverview 输入框工具行窄态上下文
 *
 * PromptInput 用 ResizeObserver 测量工具行可用宽度，空间不足时通过该
 * context 通知底部工具行（Toolbar）切换为紧凑形态：目录 / Mode /
 * Model / Effort 由文字胶囊收成四个等宽的线性图标按钮。
 *
 * @module useCompactTools
 */

import { createContext, useContext } from "react";

/** 工具行是否处于窄态（默认 false：宽屏保持文字胶囊） */
export const CompactToolsContext = createContext(false);

/**
 * 读取工具行窄态标志
 *
 * @returns 是否处于窄态（控件改用线性图标）
 */
export function useCompactTools(): boolean {
  return useContext(CompactToolsContext);
}
