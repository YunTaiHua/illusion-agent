/**
 * @fileoverview 工作区目录选择器
 *
 * 从 PromptInput 抽离的目录选择控件：
 * - `WorkspacePicker`：胶囊触发器 + 下拉面板（宽屏工具行直接使用）
 * - `WorkspaceMenuContent`：仅面板内容，供 Toolbar 窄态合并面板复用
 *
 * 选择目录即在目标目录新建会话（选目录即新建），面板内另提供添加目录
 * 与打开目录空间管理页的入口。样式与 Toolbar 下拉（Mode/Model/Effort）
 * 保持一致：面板标题英文 uppercase、选项行 `glass-option-hover`。
 *
 * @module WorkspacePicker
 */

import { useEffect, useRef, useState } from "react";
import { t, type UiLanguage } from "../i18n";
import type { WebWorkspaceItem } from "../types/protocol";
import { CheckIcon, FolderClosedIcon, GearIcon, PlusIcon } from "./icons";

/**
 * 目录选择数据（宽屏触发器与窄态合并面板共用）
 */
export interface WorkspacePickerData {
  /** 是否已连接（未连接禁用触发器） */
  connected: boolean;
  /** 当前活跃会话所属工作区目录（null 表示未知） */
  activeCwd?: string | null;
  /** 注册的工作区列表 */
  workspaces?: WebWorkspaceItem[];
  /** 选择目录：立即在该目录新建会话并切换 */
  onPick?: (cwd: string) => void;
  /** 添加目录（面板内联输入） */
  onAdd?: (path: string) => void;
  /** 打开设置弹窗的目录空间管理页 */
  onManage?: () => void;
}

/**
 * 目录面板内容
 *
 * 不含外层定位与尺寸（由调用方决定作为独立弹层还是合并面板的
 * 第一个分组），包含目录列表、内联添加目录与管理入口。
 *
 * @param props - 组件属性
 * @returns 返回目录面板内容的 JSX 元素
 */
export function WorkspaceMenuContent({
  lang, activeCwd, workspaces, onPick, onAdd, onManage, onRequestClose,
}: {
  lang: UiLanguage;
  activeCwd?: string | null;
  workspaces?: WebWorkspaceItem[];
  onPick?: (cwd: string) => void;
  onAdd?: (path: string) => void;
  onManage?: () => void;
  /** 选中目录 / 打开管理页后关闭外层菜单 */
  onRequestClose?: () => void;
}) {
  // 内联添加目录的输入态（面板关闭后随组件卸载重置）
  const [addMode, setAddMode] = useState(false);
  const [addValue, setAddValue] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);

  const submitAdd = () => {
    const path = addValue.trim();
    if (!path) return;
    onAdd?.(path);
    setAddValue("");
    setAddMode(false);
  };

  return (
    <>
      {/* 标题与 ToolBar 下拉一致：英文、10px、uppercase、居中，无截断 */}
      <div className="px-3 py-1.5 text-[10px] text-content-disabled font-semibold uppercase tracking-widest text-center border-b border-border-light mb-1">
        New session in
      </div>
      {(workspaces ?? []).map((ws) => {
        const isActive = ws.path === activeCwd;
        return (
          <button
            key={ws.path}
            onClick={() => {
              onRequestClose?.();
              onPick?.(ws.path);
            }}
            title={ws.path}
            className={`w-full flex items-center gap-2 px-3 py-2 border border-transparent hover:border-border-light text-sm transition-colors cursor-pointer animate-fade ${
              isActive
                ? "text-primary font-medium glass-option-hover"
                : "text-content-secondary glass-option-hover"
            } ${!ws.available ? "opacity-50" : ""}`}
          >
            <FolderClosedIcon className="w-3.5 h-3.5 shrink-0" />
            <span className="truncate flex-1 text-left">{ws.name}</span>
            {ws.is_default && (
              <span className="text-[10px] text-content-disabled shrink-0">
                {t(lang, "workspace_default_badge")}
              </span>
            )}
            {isActive && <CheckIcon className="w-4 h-4 shrink-0" />}
          </button>
        );
      })}
      {addMode ? (
        <div className="px-2.5 py-2">
          <div className="flex items-center gap-1.5">
            <input
              ref={inputRef}
              type="text"
              value={addValue}
              onChange={(e) => setAddValue(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  submitAdd();
                } else if (e.key === "Escape") {
                  setAddMode(false);
                  setAddValue("");
                }
              }}
              autoFocus
              placeholder={t(lang, "workspace_add_placeholder")}
              className="flex-1 min-w-0 bg-transparent text-sm text-content-primary placeholder-content-disabled outline-none border border-border-light rounded-md px-2 py-1.5 focus:border-primary/40"
            />
            <button
              onClick={submitAdd}
              disabled={!addValue.trim()}
              className="shrink-0 px-2.5 py-1.5 text-xs font-medium text-white bg-primary hover:bg-primary-hover rounded-md transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {t(lang, "workspace_add_confirm")}
            </button>
          </div>
        </div>
      ) : (
        <button
          onClick={() => {
            setAddMode(true);
            requestAnimationFrame(() => inputRef.current?.focus());
          }}
          className="w-full flex items-center gap-2 px-3 py-2 border border-transparent hover:border-border-light text-sm text-content-secondary glass-option-hover transition-colors cursor-pointer"
        >
          <PlusIcon className="w-3.5 h-3.5 shrink-0" />
          <span>{t(lang, "workspace_add")}</span>
        </button>
      )}
      {onManage && (
        <button
          onClick={() => {
            onRequestClose?.();
            onManage();
          }}
          className="w-full flex items-center gap-2 px-3 py-2 border border-transparent hover:border-border-light text-sm text-content-secondary glass-option-hover transition-colors cursor-pointer"
        >
          <GearIcon className="w-3.5 h-3.5 shrink-0" />
          <span>{t(lang, "workspace_manage")}</span>
        </button>
      )}
    </>
  );
}

/**
 * 目录选择器（触发器 + 弹层）
 *
 * 宽屏工具行使用；展开状态由父组件统一管理（与 + 号、Toolbar 下拉互斥）。
 *
 * @param props - 组件属性
 * @returns 返回目录选择器的 JSX 元素
 */
export default function WorkspacePicker({ lang, data, open, onOpenChange, labelOverride, menuPlacement, buttonClassName }: {
  lang: UiLanguage;
  data: WorkspacePickerData;
  /** 是否展开（受控） */
  open: boolean;
  /** 展开状态变更回调 */
  onOpenChange: (open: boolean) => void;
  /** 触发器显示文本覆盖：窄态合并浮层内显示功能名（directory）而非当前目录名 */
  labelOverride?: string;
  /** 面板展开方向：'panel-right' 时贴在浮层右侧、与浮层底部对齐（相对浮层定位） */
  menuPlacement?: 'panel-right';
  /** 触发器附加类：窄态下固定宽度、文本居中 */
  buttonClassName?: string;
}) {
  const { connected, activeCwd, workspaces, onPick, onAdd, onManage } = data;
  const wrapRef = useRef<HTMLDivElement>(null);

  // 点击外部关闭（与 Toolbar 下拉一致；点击输入框同样视为外部）
  useEffect(() => {
    if (!open) return;
    const handler = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) onOpenChange(false);
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [open, onOpenChange]);

  // 触发器显示名：工作区登记名 → 路径末段 → 目录未知提示
  const label = activeCwd
    ? workspaces?.find((w) => w.path === activeCwd)?.name
      || activeCwd.split(/[\\/]/).filter(Boolean).pop()
      || activeCwd
    : t(lang, "workspace_label");

  return (
    <div ref={wrapRef} className={`shrink-0 ${menuPlacement ? '' : 'relative'}`}>
      <button
        onClick={() => onOpenChange(!open)}
        disabled={!connected || !onPick}
        title={
          labelOverride
            ?? (activeCwd
              ? `${t(lang, "workspace_new_in")}\n${activeCwd}`
              : t(lang, "workspace_select"))
        }
        className={`pill-badge flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-full transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed select-none ${
          open ? "text-primary" : "text-content-secondary hover:text-content-primary"
        } ${buttonClassName ?? ""}`}
        style={{ borderColor: "var(--border-medium)" }}
      >
        {/* 窄态（功能名）下隐藏图标，保证四个控件纯文字居中且宽度一致 */}
        {!labelOverride && <FolderClosedIcon className="w-3.5 h-3.5 shrink-0" />}
        <span className={`truncate ${labelOverride ? "text-center" : `max-w-[110px] ${activeCwd ? "" : "text-content-disabled"}`}`}>
          {labelOverride ?? label}
        </span>
      </button>
      {open && (
        <div
          className={`absolute bg-surface-card-alt border border-border-medium rounded-2xl z-20 p-1 max-h-[40vh] overflow-y-auto dropdown-scroll dropdown-panel ${menuPlacement === 'panel-right' ? 'left-full ml-2 bottom-0 w-[180px]' : 'left-0 bottom-full mb-1 min-w-[260px] max-w-[320px]'}`}
        >
          <WorkspaceMenuContent
            lang={lang}
            activeCwd={activeCwd}
            workspaces={workspaces}
            onPick={onPick}
            onAdd={onAdd}
            onManage={onManage}
            onRequestClose={() => onOpenChange(false)}
          />
        </div>
      )}
    </div>
  );
}
