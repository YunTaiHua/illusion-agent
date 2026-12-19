/**
 * @fileoverview 乐观开关状态 Hook
 *
 * 用于「点击即翻转、后端快照回推确认」的启停开关（模块/插件/内置浏览器）：
 * - 点击立即翻转显示值（乐观值），并短暂禁用防连点；
 * - 仅当服务端快照确认了乐观目标时才清除乐观值，过期快照不会把开关弹回；
 * - 推送丢失时超时回落到服务端值。
 *
 * 兜底回落时长 2s：常规写盘 + 资源快照回推通常很快到达，失败时也能
 * 及时纠正乐观显示，避免长时间停留在与服务端不一致的状态。
 *
 * @module useOptimisticToggle
 */

import { useCallback, useEffect, useRef, useState } from 'react';

/** 防连点禁用时长 */
const PENDING_MS = 300;
/** 推送丢失时的兜底回落时长 */
const FALLBACK_MS = 2000;

/**
 * 乐观开关
 *
 * @param serverValue - 服务端当前状态（快照回推后更新）
 * @param onToggle - 提交切换意图的回调
 * @param fallbackMs - 兜底回落时长（默认 2s）
 * @returns checked：当前显示值（乐观值优先）；pending：防连点禁用中；handleToggle：切换回调
 */
export function useOptimisticToggle(
  serverValue: boolean,
  onToggle: (enabled: boolean) => void,
  fallbackMs = FALLBACK_MS,
) {
  /** 乐观值：点击立即翻转，服务端快照确认后清除 */
  const [optimistic, setOptimistic] = useState<boolean | null>(null);
  /** 防连点（短暂，不阻塞视觉反馈） */
  const [pending, setPending] = useState(false);
  /** 回调引用：避免父级每次渲染传入新函数导致 handleToggle 重建 */
  const onToggleRef = useRef(onToggle);
  useEffect(() => { onToggleRef.current = onToggle; }, [onToggle]);
  const fallbackTimerRef = useRef<number | null>(null);
  const pendingTimerRef = useRef<number | null>(null);

  // 仅当服务端值确认了乐观目标时才清除乐观值；过期快照（写入完成前
  // 采集/其它客户端并发改动）不回弹，真正的失败由超时兜底回落
  useEffect(() => {
    setOptimistic((cur) => (cur !== null && serverValue === cur ? null : cur));
  }, [serverValue]);

  // 卸载时清理在途计时器
  useEffect(() => () => {
    if (fallbackTimerRef.current !== null) window.clearTimeout(fallbackTimerRef.current);
    if (pendingTimerRef.current !== null) window.clearTimeout(pendingTimerRef.current);
  }, []);

  const handleToggle = useCallback((value: boolean) => {
    setOptimistic(value);
    setPending(true);
    onToggleRef.current(value);
    if (pendingTimerRef.current !== null) window.clearTimeout(pendingTimerRef.current);
    pendingTimerRef.current = window.setTimeout(() => {
      setPending(false);
      pendingTimerRef.current = null;
    }, PENDING_MS);
    if (fallbackTimerRef.current !== null) window.clearTimeout(fallbackTimerRef.current);
    fallbackTimerRef.current = window.setTimeout(() => {
      setOptimistic((cur) => (cur === value ? null : cur));
      fallbackTimerRef.current = null;
    }, fallbackMs);
  }, [fallbackMs]);

  return { checked: optimistic ?? serverValue, pending, handleToggle };
}
