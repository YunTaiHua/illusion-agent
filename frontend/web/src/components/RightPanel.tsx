/**
 * @fileoverview 右侧面板组件
 *
 * Web 前端的右侧面板组件，显示（所有区块常驻，空资源显示占位）：
 * - 待办事项列表
 * - 智能体与任务（复用 /agent 双数据源，随会话切换）
 * - 文件目录树（懒加载）
 * - Git 文件变更
 * - 技能列表
 * - MCP 服务器列表
 * - 插件列表
 * - 规则列表
 * - 顶部主题切换与折叠窄条上的待办/后台运行预览
 *
 * @module RightPanel
 */

import { useEffect, useId, useRef, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import AutoScrollText from './AutoScrollText';
import TodoPanel, { TodoList } from './TodoPanel';
import FileTreeSection from './FileTreeSection';
import GitSection from './GitSection';
import SessionFilesSection from './SessionFilesSection';
import BrowserSection from './BrowserSection';
import ThemeButton from './ThemeButton';
import ToggleSwitch from './ToggleSwitch';
import {
  AgentTypeIcon, ChevronRightIcon, CpuIcon, MaximizeIcon, McpIcon, PanelRightIcon,
  PluginsIcon, RefreshIcon, RulesIcon, SparkleIcon, SpinnerIcon, StopIcon, TerminalIcon, TodoIcon,
} from './icons';
import type {
  AgentTaskItem,
  BrowserState,
  FileTreeNode,
  GitStatusSnapshot,
  McpServerSnapshot,
  PluginSnapshot,
  RuleSnapshot,
  SessionFileItem,
  SkillSnapshot,
  TodoItemSnapshot,
} from '../types/protocol';

/** 区块栏与后台运行浮层共用当前会话的任务快照和操作 */
interface AgentTaskProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 智能体与后台任务列表（随会话） */
  agentTasks: AgentTaskItem[];
  /** 拉取智能体与任务 */
  onRequestAgentTasks: () => void;
  /** 查看执行过程、任务输出或历史摘要 */
  onViewAgentTask: (task: AgentTaskItem) => void;
  /** 终止单个后台任务 */
  onStopAgentTask: (id: string) => void;
  /** 正在终止的任务 ID 集合（终止按钮禁用态） */
  stoppingTaskIds?: readonly string[];
}

/**
 * RightPanel 组件属性接口
 */
interface RightPanelProps extends AgentTaskProps {
  /** 折叠区块栏回调 */
  onToggle: () => void;
  /** 待办事项列表 */
  todoItems: TodoItemSnapshot[];
  /** 文件树缓存（目录相对路径 → 子条目，'' 为根） */
  fileTree: Record<string, FileTreeNode[]>;
  /** 文件树正在加载的目录路径列表 */
  fileTreeLoadingPaths: string[];
  /** Git 状态快照（null = 未拉取） */
  gitStatus: GitStatusSnapshot | null;
  /** Git 状态加载中 */
  gitLoading: boolean;
  /** 会话内修改文件列表（随会话隔离） */
  sessionFiles: SessionFileItem[];
  /** 会话文件拉取中 */
  sessionFilesLoading: boolean;
  /** 拉取会话内修改文件 */
  onRequestSessionFiles: () => void;
  /** 打开会话内修改文件预览 */
  onOpenSessionFile: (path: string) => void;
  /** 拉取文件树单层条目 */
  onRequestFileTree: (path: string, force?: boolean) => void;
  /** 拉取 Git 状态 */
  onRequestGitStatus: () => void;
  /** 打开文件内容预览（文件树点击） */
  onOpenFile: (path: string) => void;
  /** 打开文件 diff 预览（Git 变更点击） */
  onOpenFileDiff: (path: string) => void;
  /** 在预览列打开资源定义文件（技能 SKILL.md / 插件清单 / 规则 md / MCP 配置） */
  onOpenResourceFile: (path: string) => void;
  /** 技能列表 */
  skills: SkillSnapshot[];
  /** 插件列表 */
  plugins: PluginSnapshot[];
  /** 规则列表 */
  rules: RuleSnapshot[];
  /** MCP 服务器列表 */
  mcpServers: McpServerSnapshot[];
  /** 面板宽度（可选，默认 260） */
  width?: number;
  /** 展开时刷新资源回调（区块展开或面板展开时触发） */
  onRefreshResources?: () => void;
  /** === 内置浏览器（启动器区块；本体在预览卡片的浏览器 Tab 中）=== */
  /** 浏览器状态（browser_state） */
  browserState?: BrowserState | null;
  /** agent 操作中呼吸指示 */
  browserOpActive?: boolean;
  /** 在预览卡片中打开浏览器（未运行则启动） */
  onOpenBrowserPreview?: (tabId?: string) => void;
  /** 关闭浏览器（WS 请求发送器） */
  onCloseBrowser?: () => void;
  /** 提交网址：新开 tab 直达（浏览器未运行则自动启动） */
  onOpenAndNavigate?: (url: string) => void;
  /** 插件启用/禁用开关回调 */
  onPluginToggle?: (plugin: PluginSnapshot, enabled: boolean) => void;
}

/**
 * 右侧面板组件
 *
 * Web 前端的右侧面板组件。
 *
 * @param props - 组件属性
 * @returns 返回右侧面板的 JSX 元素
 */
export default function RightPanel({
  lang, onToggle, todoItems,
  agentTasks, onRequestAgentTasks, onViewAgentTask, onStopAgentTask, stoppingTaskIds,
  fileTree, fileTreeLoadingPaths, gitStatus, gitLoading,
  sessionFiles, sessionFilesLoading, onRequestSessionFiles, onOpenSessionFile,
  onRequestFileTree, onRequestGitStatus, onOpenFile, onOpenFileDiff,
  skills, plugins, rules, mcpServers, width = 260, onRefreshResources, onOpenResourceFile,
  browserState, browserOpActive, onOpenBrowserPreview, onCloseBrowser,
  onOpenAndNavigate, onPluginToggle,
}: RightPanelProps) {
  // 两个区块的运行指示互不影响：子智能体只看 agent
  const tasksRunning = agentTasks.some((task) => task.type === 'agent' && task.can_stop === true);

  return (
    <aside className="panel-card panel-card-right-stack flex flex-col h-full shrink-0 select-none" style={{ width: `${width}px` }}>
      {/* 标题居中，左侧主题切换、右侧收起按钮对称占据两侧网格 */}
      <div className="grid grid-cols-[1fr_auto_1fr] items-center px-5 pt-4 pb-3 shrink-0">
        <div className="justify-self-start">
          <ThemeButton lang={lang} />
        </div>
        <span className="col-start-2 font-body font-bold text-content-primary text-sm tracking-wider">{t(lang, 'management_title')}</span>
        <button onClick={onToggle} title={t(lang, 'collapse_panel')} aria-label={t(lang, 'collapse_panel')}
          className="col-start-3 justify-self-end w-8 h-8 shrink-0 flex items-center justify-center rounded-lg text-content-secondary hover:bg-surface-hover hover:text-primary focus-visible:ring-2 focus-visible:ring-primary transition-colors cursor-pointer">
          <PanelRightIcon className="w-4 h-4" />
        </button>
      </div>

      {/* 待办与资源区块共享滚动区 */}
      <div className="flex-1 min-h-0 overflow-y-auto scrollbar-hidden">
      <div className="px-4 py-3">
        <TodoPanel items={todoItems} lang={lang} />
      </div>
      {/* 内置浏览器启动器（点击在预览卡片中打开；本体为预览卡片浏览器 Tab） */}
      <BrowserSection
        lang={lang}
        browserState={browserState ?? null}
        browserOpActive={browserOpActive ?? false}
        onOpenPreview={(tabId) => onOpenBrowserPreview?.(tabId)}
        onCloseBrowser={() => onCloseBrowser?.()}
        onOpenAndNavigate={(url) => onOpenAndNavigate?.(url)}
      />

      {/* 子智能体（前后台 agent）：运行中即可查看过程，终止按钮独立 */}
      <CollapsibleSection
        title={t(lang, 'subagents_title')}
        count={agentTasks.filter((task) => task.type === 'agent').length}
        defaultCollapsed={true}
        running={tasksRunning}
        onExpand={onRequestAgentTasks}
        onRefresh={onRequestAgentTasks}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <CpuIcon className="w-3.5 h-3.5" />
        }
      >
        {agentTasks.filter((task) => task.type === 'agent').length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_agent_tasks')}</div>
        ) : (
          agentTasks.filter((task) => task.type === 'agent').map((task) => (
            <AgentTaskRow key={`agent-${task.id}`} lang={lang} task={task} onView={onViewAgentTask}
              onStop={onStopAgentTask} stopping={stoppingTaskIds?.includes(task.id)} />
          ))
        )}
      </CollapsibleSection>

      {/* 后台任务（真实后台 shell）：运行中同样可查看实时输出，终止按钮独立 */}
      <CollapsibleSection
        title={t(lang, 'background_tasks')}
        count={agentTasks.filter((task) => task.type !== 'agent').length}
        defaultCollapsed={true}
        running={agentTasks.some((task) => task.type !== 'agent' && task.can_stop === true)}
        onExpand={onRequestAgentTasks}
        onRefresh={onRequestAgentTasks}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <TerminalIcon className="w-3.5 h-3.5" />
        }
      >
        {agentTasks.filter((task) => task.type !== 'agent').length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_background_tasks')}</div>
        ) : (
          agentTasks.filter((task) => task.type !== 'agent').map((task) => (
            <AgentTaskRow key={`task-${task.id}`} lang={lang} task={task} onView={onViewAgentTask}
              onStop={onStopAgentTask} stopping={stoppingTaskIds?.includes(task.id)} />
          ))
        )}
      </CollapsibleSection>

      {/* Files（工作区文件目录树，懒加载） */}
      <FileTreeSection
        lang={lang}
        fileTree={fileTree}
        loadingPaths={fileTreeLoadingPaths}
        onRequestDir={onRequestFileTree}
        onOpenFile={onOpenFile}
        topBorder={false}
      />

      {/* Git（分支 + 变更文件；非 Git 仓库自动隐藏） */}
      <GitSection
        lang={lang}
        status={gitStatus}
        loading={gitLoading}
        onRefresh={onRequestGitStatus}
        onOpenDiff={onOpenFileDiff}
        topBorder={false}
      />

      {/* 会话文件（本会话内变更工具修改的文件；独立于 Git 与工作区边界，可直接预览） */}
      <SessionFilesSection
        lang={lang}
        files={sessionFiles}
        loading={sessionFilesLoading}
        onRefresh={onRequestSessionFiles}
        onOpenFile={onOpenSessionFile}
        topBorder={false}
      />

      {/* 技能（插件斜杠命令单独分区，不混入技能计数） */}
      <CollapsibleSection
        title={t(lang, 'skills_title')}
        count={skills.filter((s) => s.kind !== 'command').length}
        defaultCollapsed={true}
        onExpand={onRefreshResources}
        onRefresh={onRefreshResources}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <SparkleIcon className="w-3.5 h-3.5" />
        }
      >
        {skills.filter((s) => s.kind !== 'command').length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_skills')}</div>
        ) : skills.filter((s) => s.kind !== 'command').map((s) => (
          <ItemRow
            key={s.name} lang={lang} name={s.name} description={s.description}
            tag={s.source === 'project' ? 'P' : undefined}
            disabled={s.enabled === false}
            path={s.path ?? undefined}
            onOpenFile={onOpenResourceFile}
          />
        ))}
      </CollapsibleSection>

      {/* MCP 服务器 */}
      <CollapsibleSection
        title={t(lang, 'mcp_title')}
        count={mcpServers.length}
        onExpand={onRefreshResources}
        onRefresh={onRefreshResources}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <McpIcon className="w-3.5 h-3.5" />
        }
      >
        {mcpServers.length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_mcp')}</div>
        ) : mcpServers.map((s) => (
          <ItemRow
            key={s.name} lang={lang} name={s.name} description={s.state}
            tag={s.tool_count != null ? `${s.tool_count}t` : undefined}
            disabled={s.enabled === false}
            path={s.path ?? undefined}
            onOpenFile={onOpenResourceFile}
          />
        ))}
      </CollapsibleSection>

      {/* 插件 */}
      <CollapsibleSection
        title={t(lang, 'plugins_title')}
        count={plugins.length}
        onExpand={onRefreshResources}
        onRefresh={onRefreshResources}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <PluginsIcon className="w-3.5 h-3.5" />
        }
      >
        {plugins.length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_plugins')}</div>
        ) : plugins.map((p) => (
          <PluginRow key={p.name} plugin={p} lang={lang} onToggle={onPluginToggle} onOpenFile={onOpenResourceFile} />
        ))}
      </CollapsibleSection>

      {/* 规则 */}
      <CollapsibleSection
        title={t(lang, 'rules_title')}
        count={rules.length}
        onExpand={onRefreshResources}
        onRefresh={onRefreshResources}
        refreshLabel={t(lang, 'refresh')}
        topBorder={false}
        icon={
          <RulesIcon className="w-3.5 h-3.5" />
        }
      >
        {rules.length === 0 ? (
          <div className="px-2 py-1 text-xs text-content-disabled">{t(lang, 'no_rules')}</div>
        ) : rules.map((r) => (
          <ItemRow
            key={`${r.source}-${r.name}`} lang={lang} name={r.name} description=""
            tag={r.source === 'project' ? 'P' : undefined}
            disabled={r.enabled === false}
            path={r.path ?? undefined}
            onOpenFile={onOpenResourceFile}
          />
        ))}
      </CollapsibleSection>
      </div>
    </aside>
  );
}

// ---- 可折叠区域 ----

/**
 * 可折叠区块组件（右栏各列表区块共用）
 *
 * 头部：图标/指示器 + 标题 + 右侧计数徽标槽位。
 * 悬浮头部时：图标淡出为展开箭头指示器，右侧计数徽标淡出并原位替换为刷新按钮。
 */
export function CollapsibleSection({
  title, count, icon, children, defaultCollapsed = true, onExpand, onRefresh, refreshLabel, topBorder = true,
  running = false,
}: {
  title: string;
  count: number;
  /** 有运行中任务：父区块头部显示流动边框 */
  running?: boolean;
  /** 分组类型图标（16px，hover 时与 chevron 交叉淡入淡出） */
  icon?: React.ReactNode;
  children: React.ReactNode;
  defaultCollapsed?: boolean;
  /** 折叠→展开时触发（用于刷新数据） */
  onExpand?: () => void;
  /** 提供即渲染刷新按钮（悬浮头部浮现，点击不触发折叠） */
  onRefresh?: () => void;
  /** 刷新按钮的悬浮提示文案（调用方传入本地化文本） */
  refreshLabel?: string;
  /** 是否显示区块顶部分隔线（默认显示；右栏各区块间隐藏，仅首个/末个边界保留） */
  topBorder?: boolean;
}) {
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  const sectionRef = useRef<HTMLDivElement>(null);

  const handleToggle = () => {
    const willExpand = collapsed;
    setCollapsed(!collapsed);
    if (willExpand && onExpand) onExpand();
  };

  return (
    <div ref={sectionRef} className={topBorder ? 'border-t border-border-light' : undefined}>
      {/* 整个头部行（含右侧计数槽位）均可点击折叠/展开——悬浮高亮区=点击热区，
          避免悬浮区域远大于可点文字造成误导；键盘 Enter/Space 同样触发。
          高亮左右内收 12px（mx-3），与子行（-mx-2）的间隙一致；
          px-2 保持标题/徽标与原位置对齐 */}
      <div
        role="button"
        tabIndex={0}
        onClick={handleToggle}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); handleToggle(); } }}
        className={`group/head relative z-10 mx-3 px-2 py-2 flex items-center gap-2 glass-option-hover transition-colors rounded-lg cursor-pointer select-none ${running ? 'task-section-running' : ''}`}
      >
        <div className="flex-1 min-w-0 flex items-center gap-2 py-0.5">
          {/* 16px 图标槽位：常显类型图标；hover 时图标淡出、三角指示器淡入 */}
          <span className="relative w-4 h-4 shrink-0 flex items-center justify-center">
            {icon && (
              <span className="absolute inset-0 flex items-center justify-center text-content-secondary transition-opacity duration-100 group-hover/head:opacity-0">
                {icon}
              </span>
            )}
            <ChevronRightIcon
              className={`absolute inset-0 m-auto w-3 h-3 text-content-secondary opacity-0 group-hover/head:opacity-100 transition-[opacity,transform] duration-100 group-hover/head:duration-150 ${collapsed ? '' : 'rotate-90'}`}
            />
          </span>
          <span className="text-xs font-semibold text-content-primary tracking-wide">{title}</span>
        </div>
        {/* 右侧槽位：默认显示计数徽标；悬浮头部时计数淡出、刷新按钮淡入（同槽交叉替换，不位移） */}
        <span className="relative min-w-6 h-6 shrink-0 flex items-center justify-center">
          {onRefresh ? (
            <>
              <span className="absolute inset-0 flex items-center justify-center transition-opacity duration-100 group-hover/head:opacity-0">
                <span className="text-[10px] text-content-secondary bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full tabular-nums">{count}</span>
              </span>
              <button
                onClick={(e) => { e.stopPropagation(); onRefresh(); }}
                title={refreshLabel}
                aria-label={refreshLabel}
                className="absolute inset-0 flex items-center justify-center w-6 h-6 rounded-md text-content-secondary opacity-0 group-hover/head:opacity-100 focus-visible:opacity-100 transition-[opacity,colors] duration-100 group-hover/head:duration-150 hover:text-content-primary hover:bg-[var(--glass-option-active-bg)] cursor-pointer"
              >
                <RefreshIcon className="w-3 h-3" />
              </button>
            </>
          ) : (
            <span className="text-[10px] text-content-secondary bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full tabular-nums">{count}</span>
          )}
        </span>
      </div>
      {/* 展开/折叠微动画（简洁 fade：纯透明度 150ms）。首行视觉顶隙保持 2px（pt-3 -mt-2.5
          相互抵消），但滚动容器上边缘随之抬升 10px，为行悬浮阴影的上半部分（上探 10px）
          留出完整渲染空间——否则阴影会被容器上边缘裁掉，视觉上像被父区块截断。
          头部 relative z-10 保证长列表滚动时行从头部下方穿过、且头部悬浮阴影盖住内容区 */}
      {!collapsed && (
        <div className="animate-fade">
          <div className="px-5 pt-3 pb-2.5 -mt-2.5 flex flex-col gap-0.5 max-h-[50vh] overflow-y-auto scrollbar-hidden">
            {children}
          </div>
        </div>
      )}
    </div>
  );
}

// ---- 单行项目 ----

/**
 * 单行项目（技能 / MCP / 规则区块共用）
 *
 * 点击行在预览列打开该资源的定义文件（技能 SKILL.md、MCP 配置文件、
 * 规则 md）；无路径数据时保持不可交互。描述不再内联展开——改由悬浮
 * 提示展示（描述与文件路径分行），点击行为统一为"打开文件"。
 *
 * @param props - 组件属性
 * @returns 返回单行项目的 JSX 元素
 */
function ItemRow({ lang, name, description, tag, disabled, path, onOpenFile }: {
  lang: UiLanguage; name: string; description: string; tag?: string;
  disabled?: boolean; path?: string; onOpenFile?: (path: string) => void;
}) {
  const clickable = !!path && !!onOpenFile;
  // 悬浮提示：描述（若有）+ 定义文件路径（若有）分行展示，长描述不丢失
  const title = [description?.trim(), path].filter(Boolean).join('\n') || name;

  const handleClick = () => {
    if (path && onOpenFile) onOpenFile(path);
  };

  return (
    <button
      onClick={handleClick}
      /* 行高亮左右内收 12px（-mx-2 而非 -mx-5 全出血）：滚动容器会在内容盒
         边界裁剪溢出，全出血行的悬浮底色左右两端被切平；文字缩进不变 */
      className={`as-host w-[calc(100%_+_1rem)] flex items-center gap-2 -mx-2 pl-4 pr-2 py-1 rounded-lg text-xs transition-colors ${clickable ? 'glass-option-hover cursor-pointer' : 'cursor-default'}`}
      title={title}
    >
      <AutoScrollText trigger="parent" className={`font-medium flex-1 min-w-0 text-left ${disabled ? 'text-content-disabled' : 'text-content-primary'}`}>
        {name}
      </AutoScrollText>
      {disabled && (
        <span className="text-[10px] text-content-secondary bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full font-medium shrink-0">{t(lang, 'off_label')}</span>
      )}
      {tag && (
        <span className="text-[10px] text-primary/80 bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full font-medium shrink-0">{tag}</span>
      )}
    </button>
  );
}

/**
 * 插件行（带启用/禁用 Switch）：
 * 名称 + 状态徽标 + ToggleSwitch；点击名称在预览列打开插件清单文件
 */
function PluginRow({ plugin, lang, onToggle, onOpenFile }: {
  plugin: PluginSnapshot;
  lang: UiLanguage;
  onToggle?: (plugin: PluginSnapshot, enabled: boolean) => void;
  onOpenFile?: (path: string) => void;
}) {
  const [pending, setPending] = useState(false);
  /** 乐观值：点击立即翻转，资源快照回推后以服务端状态为准 */
  const [optimistic, setOptimistic] = useState<boolean | null>(null);
  // 仅当服务端值确认了乐观目标时才清除（过期快照不回弹），失败由 10s 兜底
  useEffect(() => {
    setOptimistic((cur) => (cur !== null && plugin.enabled === cur ? null : cur));
  }, [plugin.enabled]);
  const path = plugin.path ?? undefined;
  const clickable = !!path && !!onOpenFile;
  // 悬浮提示：描述 + 插件清单路径分行展示，长描述不丢失
  const title = [plugin.description?.trim(), path].filter(Boolean).join('\n') || plugin.name;

  const handleToggle = (v: boolean) => {
    if (!onToggle) return;
    setOptimistic(v);
    setPending(true);
    onToggle(plugin, v);
    setTimeout(() => setPending(false), 300);
    // 兜底：推送丢失时才回落到服务端值。插件启停同样要等写盘与资源
    // 刷新完成后才推快照，超时过短会让开关先回弹旧值再被新快照改回
    window.setTimeout(() => setOptimistic((cur) => (cur === v ? null : cur)), 10000);
  };

  return (
    <div
      className={`as-host w-[calc(100%_+_1rem)] flex items-center gap-2 -mx-2 pl-4 pr-2 py-1 rounded-lg text-xs transition-colors glass-option-hover`}
      title={title}
    >
      <button
        onClick={() => { if (path && onOpenFile) onOpenFile(path); }}
        className={`flex-1 min-w-0 text-left ${clickable ? 'cursor-pointer' : 'cursor-default'}`}
      >
        <AutoScrollText trigger="parent" className="text-content-primary font-medium">
          {plugin.name}
        </AutoScrollText>
      </button>
      {!plugin.enabled && (
        <span className="text-[10px] text-content-secondary bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full font-medium shrink-0">{t(lang, 'off_label')}</span>
      )}
      <ToggleSwitch
        checked={optimistic ?? plugin.enabled}
        onChange={handleToggle}
        disabled={!onToggle || pending}
        label={plugin.name}
        title={[
          plugin.enabled ? t(lang, 'plugin_disable_hint') : t(lang, 'plugin_enable_hint'),
          plugin.scope && (plugin.scope === 'project' ? '.illusion/permissions.json' : 'settings.json'),
        ].filter(Boolean).join(' · ')}
      />
    </div>
  );
}

// ---- 智能体与任务行 ----

/** 终态徽标保持中性底色，完成与失败用文字颜色区分；文案随 UI 语言本地化。 */
function taskStatusInfo(lang: UiLanguage, status: string): { label: string; cls: string } {
  if (status === 'completed') return { label: t(lang, 'task_status_completed'), cls: 'text-primary/80' };
  if (status === 'failed') return { label: t(lang, 'task_status_failed'), cls: 'text-danger' };
  if (status === 'interrupted' || status === 'killed' || status === 'cancelled') {
    return { label: t(lang, 'task_status_killed'), cls: 'text-content-secondary' };
  }
  if (status === 'running') return { label: t(lang, 'task_status_running'), cls: 'text-primary/80' };
  return { label: status, cls: 'text-content-secondary' };
}

/**
 * 区块栏与后台运行浮层共用的任务行
 *
 * 运行中的任务同样可点击：命令打开实时输出卡片（边跑边可看），子智能体打开
 * 执行详情，没有过程记录的条目回退到摘要。终止按钮独立成键并阻断冒泡，
 * 不会把点击标题区的查看意图变成终止。
 *
 * @param props.lang - 当前 UI 语言
 * @param props.task - 当前会话的任务条目
 * @param props.onView - 查看执行过程或任务输出
 * @param props.onStop - 仅终止该任务，不触发查看操作
 * @param props.stopping - 正在等待终止回执
 * @param props.preview - 浮层内的紧凑布局（区块栏沿用列表缩进风格）
 * @returns 任务标题以及独立的终止按钮或终态徽标
 */
function AgentTaskRow({ lang, task, onView, onStop, stopping, preview = false }: {
  lang: UiLanguage; task: AgentTaskItem; onView: (task: AgentTaskItem) => void;
  onStop: (id: string) => void; stopping?: boolean; preview?: boolean;
}) {
  const status = taskStatusInfo(lang, task.status);
  const viewHint = task.type === 'agent' && task.tool_use_id ? t(lang, 'view_process')
    : task.type === 'agent' && !task.can_stop ? t(lang, 'agent_summary') : t(lang, 'view_task_output');
  const stopHint = t(lang, stopping ? 'task_stopping' : 'stop_background_task');
  const title = [
    task.id,
    task.execution ? t(lang, `task_execution_${task.execution}`) : '',
    task.title !== task.id ? task.title : '',
    `/${task.type}`,
    viewHint,
  ].filter(Boolean).join(' · ');

  return (
    <div className={`as-host flex items-center gap-1.5 rounded-lg text-xs transition-colors glass-option-hover ${
      preview ? 'px-2 py-1.5' : 'w-[calc(100%_+_1rem)] -mx-2 pl-4 pr-2 py-1'
    }`} title={`${title}${task.summary ? `\n${task.summary}` : ''}`}>
      <button
        type="button"
        onClick={() => onView(task)}
        className="flex flex-1 min-w-0 items-center gap-1.5 py-0.5 text-left rounded-md focus-visible:ring-2 focus-visible:ring-primary cursor-pointer"
      >
        <AgentTypeIcon type={task.type} className="w-3.5 h-3.5 shrink-0 text-primary" />
        <span className="flex-1 min-w-0">
          <AutoScrollText trigger="parent" className="text-content-primary font-medium">{task.title}</AutoScrollText>
          {preview && (
            <span className="mt-0.5 block truncate text-[11px] text-content-secondary">
              {task.id} · {viewHint}
            </span>
          )}
        </span>
      </button>
      {!task.can_stop && (
        <span className={`shrink-0 min-w-[48px] text-center text-[10px] bg-[var(--badge-bg-subtle)] px-1.5 py-0.5 rounded-full font-medium ${status.cls}`}>
          {status.label}
        </span>
      )}
      {task.can_stop && (
        <button
          type="button"
          onClick={(e) => { e.stopPropagation(); onStop(task.id); }}
          disabled={stopping}
          title={stopHint}
          aria-label={`${stopHint} · ${task.title}`}
          className={`shrink-0 rounded-md text-danger transition-colors hover:bg-danger/10 focus-visible:ring-2 focus-visible:ring-danger disabled:opacity-50 disabled:cursor-wait cursor-pointer ${preview ? 'p-2' : 'p-1'}`}
        >
          {stopping ? <SpinnerIcon className="w-2.5 h-2.5 animate-spin" /> : <StopIcon className="w-2.5 h-2.5" />}
        </button>
      )}
    </div>
  );
}

/**
 * 右栏折叠窄条里的线性图标按钮
 *
 * 无背景、无边框，悬停时浮现浅色底。圆角 12px 与窄条 16px 外角同心
 * （16 = 12 + 4px 内边距），按钮间距同为首尾一致的 4px。
 */
const DOCK_BUTTON = 'relative w-8 h-8 shrink-0 flex items-center justify-center rounded-lg text-content-secondary hover:bg-surface-hover hover:text-primary focus-visible:ring-2 focus-visible:ring-primary transition-colors cursor-pointer';

/** 折叠窄条浮层（待办 / 后台运行共用）：对齐窄条上沿，不占布局宽度 */
const DOCK_POPOVER = 'absolute right-full top-0 mr-2 w-[260px] max-w-[calc(100vw-72px)] rounded-2xl border border-border-medium bg-surface-card-alt shadow-card animate-fade';
const DOCK_POPOVER_HEADING = 'flex items-center gap-2 px-4 py-3 text-[13px] font-semibold text-content-primary border-b border-border-light';
/** 浮层列表区：高度上限不超过半屏且封顶 420px；统一箭头滚动条并预留滚动条槽防抖动 */
const DOCK_POPOVER_BODY = 'max-h-[min(50vh,420px)] overflow-y-auto overscroll-contain p-1.5 scrollbar-arrows [scrollbar-gutter:stable]';

/**
 * 折叠窄条浮层的点击外部 / Esc 关闭
 *
 * 按钮与浮层同属 wrapRef 容器，点击浮层内条目不会触发外部关闭。
 *
 * @param open - 浮层是否展开
 * @param setOpen - 关闭浮层回调
 * @returns wrapRef（容器）与 triggerRef（触发按钮，Esc 后恢复焦点）
 */
function useDockPopover(open: boolean, setOpen: (value: boolean) => void) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const onOutside = (event: Event) => {
      if (!wrapRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing) return;
      if (wrapRef.current?.contains(document.activeElement)) triggerRef.current?.focus();
      setOpen(false);
    };
    document.addEventListener('pointerdown', onOutside, true);
    document.addEventListener('focusin', onOutside);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onOutside, true);
      document.removeEventListener('focusin', onOutside);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open, setOpen]);
  return { wrapRef, triggerRef };
}

/**
 * 后台运行入口与任务预览
 *
 * 打开时刷新当前会话快照，后续沿用会话的任务推送与轮询。查看过程时关闭浮层，
 * 终止任务则保留浮层，等待回执更新列表，最后一项结束后显示空态。
 *
 * @param props - 当前会话的任务快照、终止状态与操作回调
 * @returns 常驻按钮和锚定在折叠窄条旁的任务列表
 */
function BackgroundTaskPreview({
  lang, agentTasks, onRequestAgentTasks, onViewAgentTask, onStopAgentTask, stoppingTaskIds,
}: AgentTaskProps) {
  const [open, setOpen] = useState(false);
  // 打开后等待本会话的新快照：切换会话时缓存为空，不能把「尚未返回」当成「没有任务」
  const [refreshing, setRefreshing] = useState(false);
  const panelId = useId();
  const { wrapRef, triggerRef } = useDockPopover(open, setOpen);
  const snapshotRef = useRef(agentTasks);
  const refreshTimerRef = useRef(0);
  // can_stop 也包含等待中的任务；徽标和列表仅统计已开始执行的后台任务。
  const running = agentTasks.filter((task) =>
    task.execution === 'background' && task.status === 'running' && task.can_stop === true,
  );
  const label = t(lang, 'background_running');
  const title = running.length ? `${label} (${running.length})` : label;

  // 新快照到达（引用变化）或超时兜底后结束加载态，避免断连时一直转圈
  useEffect(() => {
    if (agentTasks === snapshotRef.current) return;
    snapshotRef.current = agentTasks;
    setRefreshing(false);
    window.clearTimeout(refreshTimerRef.current);
  }, [agentTasks]);
  useEffect(() => () => window.clearTimeout(refreshTimerRef.current), []);

  return (
    <div ref={wrapRef}>
      <button ref={triggerRef} type="button" title={title} aria-label={title}
        aria-expanded={open} aria-controls={open ? panelId : undefined}
        onClick={() => {
          if (open) {
            setOpen(false);
            return;
          }
          // 每次展开都刷新一次，并进入加载态直到快照返回
          setRefreshing(true);
          onRequestAgentTasks();
          window.clearTimeout(refreshTimerRef.current);
          refreshTimerRef.current = window.setTimeout(() => setRefreshing(false), 4000);
          setOpen(true);
        }}
        className={`${DOCK_BUTTON} ${running.length ? 'task-section-running' : ''} ${open ? 'bg-surface-hover text-primary' : ''}`}>
        <TerminalIcon className="w-[15px] h-[15px]" />
        {running.length > 0 && (
          <span className="absolute right-0 top-0 z-10 min-w-[14px] h-[14px] px-0.5 rounded-full bg-surface-card-alt border border-border-medium text-content-primary text-[9px] font-bold flex items-center justify-center tabular-nums">
            {running.length}
          </span>
        )}
      </button>
      {/* 窄条位于聊天滚动区外，浮层对齐窄条上沿，不占布局宽度 */}
      {open && (
        <section id={panelId} aria-label={label} className={DOCK_POPOVER}>
          <h3 className={DOCK_POPOVER_HEADING}>
            {label}
            {running.length > 0 && <span className="text-xs text-primary tabular-nums">{running.length}</span>}
          </h3>
          {/* 有缓存数据时直接展示，只有「无数据」才区分加载中与确认空态 */}
          {running.length === 0 ? (
            <p role="status" className="px-4 py-4 text-xs text-content-secondary">
              {refreshing ? t(lang, 'loading') : t(lang, 'no_running_background_tasks')}
            </p>
          ) : (
            <div className={DOCK_POPOVER_BODY}>
              {running.map((task) => (
                <AgentTaskRow key={task.id} lang={lang} task={task} preview
                  onView={(item) => { setOpen(false); onViewAgentTask(item); }}
                  onStop={onStopAgentTask} stopping={stoppingTaskIds?.includes(task.id)} />
              ))}
            </div>
          )}
        </section>
      )}
    </div>
  );
}

/**
 * 待办事项入口与预览浮窗（折叠窄条）
 *
 * 点击打开浮窗查看当前会话待办（排序与右栏 TodoPanel 一致），风格与
 * 后台运行预览一致；未完成条数作为按钮徽标，浮窗标题显示完成进度。
 *
 * @param props - 当前会话待办列表与 UI 语言
 * @returns 常驻按钮和锚定在折叠窄条旁的待办列表浮窗
 */
function TodoDockPreview({ lang, todoItems }: { lang: UiLanguage; todoItems: TodoItemSnapshot[] }) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const { wrapRef, triggerRef } = useDockPopover(open, setOpen);
  const total = todoItems.length;
  const done = todoItems.filter((item) => item.status === 'completed').length;
  const active = total - done;
  const label = t(lang, 'todo_title');

  return (
    <div ref={wrapRef}>
      <button ref={triggerRef} type="button" title={label} aria-label={label}
        aria-expanded={open} aria-controls={open ? panelId : undefined}
        onClick={() => setOpen((v) => !v)}
        className={`${DOCK_BUTTON} ${open ? 'bg-surface-hover text-primary' : ''}`}>
        <TodoIcon className="w-[15px] h-[15px]" />
        {active > 0 && (
          <span className="absolute right-0 top-0 z-10 min-w-[14px] h-[14px] px-0.5 rounded-full bg-surface-card-alt border border-border-medium text-content-primary text-[9px] font-bold flex items-center justify-center tabular-nums">
            {active}
          </span>
        )}
      </button>
      {open && (
        <section id={panelId} aria-label={label} className={DOCK_POPOVER}>
          <h3 className={DOCK_POPOVER_HEADING}>
            {label}
            {total > 0 && <span className="text-xs text-primary tabular-nums">{done}/{total}</span>}
          </h3>
          {total === 0 ? (
            <p role="status" className="px-4 py-4 text-xs text-content-secondary">{t(lang, 'no_todos')}</p>
          ) : (
            <div className={DOCK_POPOVER_BODY}>
              <TodoList items={todoItems} lang={lang} preview />
            </div>
          )}
        </section>
      )}
    </div>
  );
}

/**
 * 右栏折叠窄条按钮组
 *
 * @param props - 区块栏展开、待办、后台任务与可选的预览恢复操作
 * @param props.sessionId - 会话切换时仅重置任务浮层
 * @returns 竖排的图标按钮组
 */
export function RightPanelControls({
  sessionId, todoItems, onExpand, showPreviewRestore, onRestorePreview, ...taskProps
}: AgentTaskProps & {
  sessionId: string | null;
  /** 当前会话待办事项（待办浮窗数据） */
  todoItems: TodoItemSnapshot[];
  onExpand: () => void;
  showPreviewRestore?: boolean;
  onRestorePreview?: () => void;
}) {
  const { lang } = taskProps;

  return (
    <>
      {showPreviewRestore && onRestorePreview && (
        <button onClick={onRestorePreview} title={t(lang, 'preview_restore')} aria-label={t(lang, 'preview_restore')}
          className={DOCK_BUTTON}>
          <MaximizeIcon className="w-[15px] h-[15px]" />
        </button>
      )}
      <button onClick={onExpand} title={t(lang, 'expand_panel')} aria-label={t(lang, 'expand_panel')}
        className={DOCK_BUTTON}>
        <PanelRightIcon className="w-[15px] h-[15px]" />
      </button>
      <TodoDockPreview lang={lang} todoItems={todoItems} />
      <BackgroundTaskPreview key={sessionId} {...taskProps} />
    </>
  );
}
