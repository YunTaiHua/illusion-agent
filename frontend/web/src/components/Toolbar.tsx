/**
 * @fileoverview 工具栏组件
 *
 * Web 前端的工具栏组件，提供：
 * - 权限模式切换（默认/计划/自动）
 * - 模型选择
 * - 思考强度选择
 *
 * 该组件与输入框合并为同一张卡片，作为 PromptInput 的底部工具行注入内容，
 * 仅渲染下拉（不持有卡片表面、不包含发送按钮）。
 *
 * 窄态（PromptInput 测量到工具行空间不足，经 CompactToolsContext 通知）：
 * 目录 / Mode / Model / Effort 合并进单个按钮，点开后在浮层里原样呈现
 * 这几个控件——每个控件保持各自原有的下拉行为，仅收起外层浮层。
 *
 * @module Toolbar
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import { useCompactTools } from '../hooks/useCompactTools';
import WorkspacePicker, { type WorkspacePickerData } from './WorkspacePicker';
import { ChevronDownIcon, GearIcon } from './icons';

/**
 * 选项类型
 */
type Option = { value: string; label: string; active?: boolean };

/**
 * Toolbar 组件属性接口
 */
interface ToolbarProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 后端状态 */
  status: Record<string, unknown>;
  /** 模型选项列表（由后端 web_models 推送） */
  modelOptions: Option[];
  /** 统一设置变更回调（A 通道：web_set_setting） */
  onSetSetting: (key: string, value: string | number | boolean) => void;
  /** 请求模型列表回调（首次空时拉取兜底） */
  onRequestModels: () => void;
  /** 模型是否正在切换中（用于显示加载动画） */
  modelSwitching?: boolean;
  /** 当前展开的唯一下拉标识（mode/model/effort），null 表示全部收起；与 PromptInput 的 plus/ws 互斥 */
  activeMenu: string | null;
  /** 下拉展开/收起回调（打开时传 key，收起时传 null），用于跨组件互斥收起 */
  onMenuOpen: (key: string | null) => void;
  /** 目录选择数据（欢迎态显示：宽屏为独立按钮，窄态并入合并浮层） */
  workspace?: WorkspacePickerData;
  /** 是否显示目录入口（欢迎界面且尚未选定工作区时由上层传 true） */
  showWorkspace?: boolean;
}

/**
 * 后端推送的 permission_mode 为人类可读标签，映射回枚举值用于选中匹配
 */
const MODE_LABEL_TO_VALUE: Record<string, string> = {
  'Default': 'default',
  'Plan Mode': 'plan',
  'Auto': 'full_auto',
  'YOLO': 'yolo',
};

/** 权限模式枚举值集合 */
const MODE_ENUM_VALUES = ['default', 'plan', 'full_auto', 'yolo'];

/**
 * 下拉选择组件
 *
 * 通用的下拉选择器组件，选中项在右侧显示对钩。
 * open / onOpenChange 为受控状态：由父组件统一管理，保证多个下拉互斥展开。
 *
 * @param props - 组件属性
 * @param props.value - 当前显示值
 * @param props.matchValue - 用于选中匹配的值（可选，缺省回退到 value）
 * @param props.placeholder - 占位符文本
 * @param props.options - 选项列表
 * @param props.onChange - 变更回调
 * @param props.onOpen - 展开回调（可选）
 * @param props.open - 是否展开（受控）
 * @param props.onOpenChange - 展开状态变更回调
 */
function Dropdown({ value, matchValue, placeholder, options, onChange, onOpen, loading, title, open, onOpenChange, displayMaxWidth, labelOverride, menuPlacement, buttonClassName }: {
  value: string; matchValue?: string; placeholder?: string; options: Option[];
  onChange: (v: string) => void; onOpen?: () => void; loading?: boolean; title?: string;
  open: boolean; onOpenChange: (open: boolean) => void;
  /** 触发按钮显示文本的最大宽度（超出省略号截断）；不传则不限制（短固定文案不需要截断） */
  displayMaxWidth?: string;
  /** 触发器显示文本覆盖：窄态合并浮层内显示功能名（mode/model/effort）而非当前值 */
  labelOverride?: string;
  /** 面板展开方向：'panel-right' 时贴在浮层右侧、与浮层底部对齐（相对浮层定位） */
  menuPlacement?: 'panel-right';
  /** 触发器附加类：窄态下固定宽度、文本居中 */
  buttonClassName?: string;
}) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const displayValue = labelOverride ?? (value || placeholder || '-');
  const match = matchValue !== undefined ? matchValue : value;
  // 选中项：优先后端标记的 active，否则按匹配值比对（大小写不敏感）
  const isActive = (opt: Option) =>
    opt.active === true || String(opt.value).toLowerCase() === String(match).toLowerCase();

  // 点击弹层外部时收起（用 document mousedown 而非全屏遮罩层，避免拦截其他触发器按钮的点击；
  // 保证"点击另一按钮→另一按钮展开、当前收起"一次点击即可完成）
  useEffect(() => {
    if (!open) return;
    const handler = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        onOpenChange(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open, onOpenChange]);

  return (
    <div ref={wrapRef} className={`select-none min-w-0 ${menuPlacement ? '' : 'relative'}`} onBlur={(e) => { if (!e.relatedTarget || !e.currentTarget.contains(e.relatedTarget as Node)) { onOpenChange(false); } }}>
      <button title={labelOverride ?? displayValue} onClick={() => { if (!open && onOpen) onOpen(); onOpenChange(!open); }}
        className={`pill-badge flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-full cursor-pointer transition-colors min-w-0 ${open ? 'text-primary' : 'text-content-secondary hover:text-content-primary'} ${buttonClassName ?? ''}`}
        style={{ borderColor: 'var(--border-medium)' }}>
        {loading ? (
          <svg className="animate-spin w-3.5 h-3.5 text-primary flex-shrink-0" viewBox="0 0 24 24" fill="none">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
          </svg>
        ) : (
          <span className={`truncate ${!value && !labelOverride ? 'text-content-disabled' : ''}`}
            style={displayMaxWidth ? { maxWidth: displayMaxWidth } : undefined}>
            {displayValue}
          </span>
        )}
      </button>
      {open && (
        <div
          className={`absolute bg-surface-card-alt border border-border-medium rounded-2xl z-20 p-1 max-h-[40vh] overflow-y-auto dropdown-scroll dropdown-panel ${menuPlacement === 'panel-right' ? 'left-full ml-2 bottom-0 w-[180px]' : 'left-0 bottom-full mb-1 min-w-[160px] max-w-[320px]'}`}
        >
          {title && <div className="px-3 py-1.5 text-[10px] text-content-disabled font-semibold uppercase tracking-widest border-b border-border-light mb-1 text-center">{title}</div>}
          {options.map((opt) => {
            const active = isActive(opt);
            return (
              <button key={opt.value} onClick={() => { onChange(opt.value); onOpenChange(false); }}
                title={opt.label}
                className={`w-full flex items-center justify-between gap-2 px-3 py-2 border border-transparent hover:border-border-light text-sm glass-option-hover transition-colors cursor-pointer animate-fade ${active ? 'text-primary font-medium' : 'text-content-secondary'}`}>
                {/* min-w-0 + flex-1：长模型名在面板宽度内截断，不撑宽面板；悬浮 title 显示完整名称 */}
                <span className="truncate min-w-0 flex-1 text-left">{opt.label}</span>
                {active && (
                  <svg className="w-4 h-4 text-primary shrink-0" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M3.5 8.5l3 3 6-7" />
                  </svg>
                )}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default function Toolbar({ lang, status, modelOptions, onSetSetting, onRequestModels, modelSwitching, activeMenu, onMenuOpen, workspace, showWorkspace }: ToolbarProps) {
  const compact = useCompactTools();
  /** 窄态合并浮层展开状态：独立于 activeMenu（内部各控件仍按 activeMenu 互斥） */
  const [toolsOpen, setToolsOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  // 与 + 号快捷指令菜单互斥：快捷菜单打开时收起合并浮层
  useEffect(() => {
    if (activeMenu === 'plus') setToolsOpen(false);
  }, [activeMenu]);

  // 回到宽态时收起合并浮层，避免窄→宽→窄切换后浮层残留
  useEffect(() => {
    if (!compact) setToolsOpen(false);
  }, [compact]);

  // 点击合并浮层外部时收起（浮层内各控件的点击不触发）
  useEffect(() => {
    if (!toolsOpen) return;
    const handler = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setToolsOpen(false);
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [toolsOpen]);

  // 权限模式选项为前端静态常量（固定枚举，无需从后端拉取）
  const modeOptions = useMemo(() => [
    { value: 'default', label: t(lang, 'mode_default') },
    { value: 'plan', label: t(lang, 'mode_plan') },
    { value: 'full_auto', label: t(lang, 'mode_auto') },
    { value: 'yolo', label: t(lang, 'mode_yolo') },
  ], [lang]);

  // 推理强度选项为前端静态常量（固定枚举 low/medium/high/xhigh/max）
  const effortOpts = useMemo(() => [
    { value: 'low', label: t(lang, 'effort_low') },
    { value: 'medium', label: t(lang, 'effort_medium') },
    { value: 'high', label: t(lang, 'effort_high') },
    { value: 'xhigh', label: t(lang, 'effort_xhigh') },
    { value: 'max', label: t(lang, 'effort_max') },
  ], [lang]);

  // 当前值从 status 读取（后端 state_snapshot / web_setting_changed 维护的最新值）
  const currentMode = String(status?.permission_mode ?? 'Default');
  const currentEffort = String(status?.effort ?? '');
  const currentModel = String(status?.model ?? '');
  // permission_mode 为标签（如 "Auto"），映射回枚举值以匹配下拉选中
  const currentModeRaw = String(status?.permission_mode ?? 'default');
  const currentModeEnum = MODE_LABEL_TO_VALUE[currentModeRaw]
    ?? (MODE_ENUM_VALUES.includes(currentModeRaw.toLowerCase()) ? currentModeRaw.toLowerCase() : currentModeRaw);
  // model 显示名：优先从 modelOptions 的 active 选项取 label，回退到 status.model
  const currentModelLabel = modelOptions.find((o) => o.active)?.label || currentModel;
  // effort 显示名：仅首字母大写原始值（不使用 i18n，i18n 仅用于下拉选项）
  const currentEffortLabel = currentEffort
    ? currentEffort.charAt(0).toUpperCase() + currentEffort.slice(1)
    : '';
  // 模型选项来自后端 web_models 推送，空时仅显示当前值
  const modelOpts = modelOptions.length > 0 ? modelOptions : [{ value: currentModel, label: currentModel, active: true }];

  // 窄态下各控件统一显示功能名、纵向等宽排列；下拉面板贴在合并浮层右侧，
  // 且统一与浮层底部对齐（相对浮层定位，见 Dropdown 的 menuPlacement）
  const compactButtonCls = compact ? 'w-full justify-center !text-[13px]' : undefined;
  const compactMenuPlacement: 'panel-right' | undefined = compact ? 'panel-right' : undefined;

  // 目录入口（欢迎态）：宽态独立显示，窄态并入合并浮层
  const workspacePicker = showWorkspace && workspace ? (
    <WorkspacePicker
      lang={lang}
      data={workspace}
      open={activeMenu === 'ws'}
      onOpenChange={(o) => onMenuOpen(o ? 'ws' : null)}
      labelOverride={compact ? t(lang, 'tools_directory') : undefined}
      menuPlacement={compactMenuPlacement}
      buttonClassName={compactButtonCls}
    />
  ) : null;

  const modeDropdown = (
    <Dropdown value={currentMode} matchValue={currentModeEnum} title="Mode" options={modeOptions} onChange={(v) => onSetSetting('permission_mode', v)} open={activeMenu === 'mode'} onOpenChange={(o) => onMenuOpen(o ? 'mode' : null)} labelOverride={compact ? t(lang, 'tools_mode') : undefined} menuPlacement={compactMenuPlacement} buttonClassName={compactButtonCls} />
  );
  const modelDropdown = (
    <Dropdown value={currentModelLabel} matchValue={currentModel} title="Model" placeholder="Model" options={modelOpts} onChange={(v) => onSetSetting('model', v)} onOpen={onRequestModels} loading={modelSwitching} open={activeMenu === 'model'} onOpenChange={(o) => onMenuOpen(o ? 'model' : null)} displayMaxWidth={compact ? undefined : '200px'} labelOverride={compact ? t(lang, 'tools_model') : undefined} menuPlacement={compactMenuPlacement} buttonClassName={compactButtonCls} />
  );
  const effortDropdown = (
    <Dropdown value={currentEffortLabel} matchValue={currentEffort} title="Effort" placeholder={t(lang, 'effort_default')} options={effortOpts} onChange={(v) => onSetSetting('effort', v)} open={activeMenu === 'effort'} onOpenChange={(o) => onMenuOpen(o ? 'effort' : null)} labelOverride={compact ? t(lang, 'tools_effort') : undefined} menuPlacement={compactMenuPlacement} buttonClassName={compactButtonCls} />
  );

  // 窄态：目录 / Mode / Model / Effort 合并为单个按钮；点开后的浮层里
  // 原样呈现这几个控件——点击时各自弹出原有下拉，仅外层浮层保持展开
  if (compact) {
    return (
      <div ref={wrapRef} className="relative min-w-0">
        <button
          onClick={() => { setToolsOpen((v) => !v); onMenuOpen(null); }}
          title={[currentMode, currentModelLabel, currentEffortLabel].filter(Boolean).join(' · ')}
          aria-label={[currentMode, currentModelLabel, currentEffortLabel].filter(Boolean).join(' · ')}
          aria-expanded={toolsOpen}
          className={`pill-badge flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-full cursor-pointer transition-colors min-w-0 ${toolsOpen ? 'text-primary' : 'text-content-secondary hover:text-content-primary'}`}
          style={{ borderColor: 'var(--border-medium)' }}
        >
          <GearIcon className="w-3.5 h-3.5 shrink-0" />
          <span className="truncate max-w-[140px]">{currentModelLabel || currentMode}</span>
          <ChevronDownIcon className={`w-3 h-3 shrink-0 transition-transform ${toolsOpen ? 'rotate-180' : ''}`} />
        </button>
        {toolsOpen && (
          <div className="absolute bottom-full left-0 mb-1 bg-surface-card-alt border border-border-medium rounded-2xl z-20 p-1.5 flex flex-col gap-1.5 w-[140px]">
            {workspacePicker}
            {modeDropdown}
            {modelDropdown}
            {effortDropdown}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex items-center gap-2 min-w-0 select-none">
      {workspacePicker}
      {modeDropdown}
      {modelDropdown}
      {effortDropdown}
    </div>
  );
}