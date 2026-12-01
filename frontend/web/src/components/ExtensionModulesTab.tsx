/**
 * @fileoverview 设置表单 - 扩展模块标签页（插件/技能/命令/子智能体/规则/钩子/服务）
 *
 * 一个顶层 Tab 承载全部扩展模块：顶部子标签栏（均分整行）切换模块，各模块
 * 展示当前工作区视角下的资源全量清单（含禁用项）：
 * - 徽标区分来源：内置（bundled/内置代理）/ 用户级 / 项目级 / 插件；底色统一
 *   var(--badge-bg-subtle)（与右栏徽标一致）；项目级分组标题展示所属工作区
 *   完整目录（资源快照绑定的 cwd）
 * - 内置子智能体与内置技能为核心功能，不提供启停开关（始终可用）
 * - 启停存储由后端按来源路由（项目级写 .illusion/permissions.json 的
 *   denied_*，其余写 settings.json 的 disabled_*），前端只透传 scope
 * - 数据来自 web_resources 推送（随会话工作区目录联动），刷新按钮重拉；
 *   子智能体子标签复用 AgentsTab（创建按钮置于列表底部，编辑/模型切换内嵌）
 *
 * @module ExtensionModulesTab
 */

import { useEffect, useState, type ReactNode } from 'react';
import { t, type UiLanguage } from '../i18n';
import ToggleSwitch from './ToggleSwitch';
import { labelClass } from './settingsUi';
import { AgentsTab, type AgentsSessionApi } from './AgentsTab';
import type {
  AgentEntry,
  AgentModelOption,
  HookEntry,
  McpServerSnapshot,
  PluginSnapshot,
  RuleSnapshot,
  SkillSnapshot,
  WebWorkspaceItem,
} from '../types/protocol';

/** 子标签类型（plugins/skills/commands/rules/hooks/mcp 为资源清单，agents 为子智能体管理） */
export type ModuleTabKind = 'plugins' | 'skills' | 'commands' | 'agents' | 'rules' | 'hooks' | 'mcp';

/** web_module_toggle 的 module 取值（plugins 走既有 web_plugin_toggle） */
export type ModuleToggleKind = 'skill' | 'command' | 'rule' | 'hook' | 'mcp' | 'agent';

/** 子标签定义（label 复用各模块标题 i18n key；agents 置于命令之后、规则之前） */
const MODULE_SUBTABS: { kind: ModuleTabKind; labelKey: string }[] = [
  { kind: 'plugins', labelKey: 'setupFormPluginsTitle' },
  { kind: 'skills', labelKey: 'setupFormSkillsTitle' },
  { kind: 'commands', labelKey: 'setupFormCommandsTitle' },
  { kind: 'agents', labelKey: 'setupFormAgentsTitle' },
  { kind: 'rules', labelKey: 'setupFormRulesTitle' },
  { kind: 'hooks', labelKey: 'setupFormHooksTitle' },
  { kind: 'mcp', labelKey: 'setupFormMcpTitle' },
];

interface ExtensionModulesTabProps {
  /** 当前 UI 语言 */
  lang: UiLanguage;
  /** 子智能体管理会话能力聚合（agents 子标签的 AgentsTab 数据源） */
  agentsApi: AgentsSessionApi;
  /** 可选模型列表（AgentsTab 模型切换下拉） */
  agentModels: AgentModelOption[];
  /** 工作区列表（AgentsTab 项目级分组与创建向导） */
  workspaces: WebWorkspaceItem[];
  /** 当前会话所在工作区（创建向导默认目标目录） */
  defaultWorkspace?: string;
  /** 插件快照（web_resources.plugins） */
  plugins: PluginSnapshot[];
  /** 技能与命令快照（web_resources.skills，kind 区分技能与斜杠命令） */
  skills: SkillSnapshot[];
  /** 项目规则快照（web_resources.rules） */
  rules: RuleSnapshot[];
  /** MCP 服务器快照（web_resources.mcp_servers，含 scope/enabled） */
  mcpServers: McpServerSnapshot[];
  /** 钩子声明清单（web_resources.hooks） */
  hookEntries: HookEntry[];
  /** 资源快照所属工作区目录（项目级分组标题展示完整路径） */
  workspacePath?: string | null;
  /** 资源列表是否已绑定工作区目录（false 时展示引导提示而非各模块空态） */
  hasWorkspace: boolean;
  /** 启停开关回调（module=plugin 时走 web_plugin_toggle，其余走 web_module_toggle） */
  onToggle: (module: ModuleToggleKind | 'plugin', name: string, enabled: boolean, scope?: string) => void;
}

/**
 * 来源 → 徽标定义（dot 为可选色点：项目级绿 / 插件橙，用小色点而非彩色
 * 文字避免与徽标底色冲突；内置/用户级沿用原有文字色）
 */
function scopeBadge(source: string): { key: string; className: string; dot: string } {
  if (source === 'bundled' || source === 'builtin') {
    return { key: 'modulesScopeBuiltin', className: 'text-content-secondary', dot: '' };
  }
  if (source === 'project') {
    return { key: 'modulesScopeProject', className: 'text-content-secondary', dot: 'bg-success' };
  }
  if (source === 'plugin') {
    return { key: 'modulesScopePlugin', className: 'text-content-secondary', dot: 'bg-warning' };
  }
  return { key: 'modulesScopeUser', className: 'text-content-secondary', dot: 'bg-primary' };
}

/** 分组标题顺序：内置 → 用户级 → 项目级 → 插件（与徽标语义一致） */
const GROUP_ORDER = ['builtin', 'user', 'project', 'plugin'] as const;

/** 按来源分组并保持组内原序（source 归一化：bundled → builtin） */
function groupByScope<T extends { source?: string; scope?: string }>(
  items: T[],
  pick: (item: T) => string,
): { group: string; items: T[] }[] {
  const buckets = new Map<string, T[]>();
  for (const item of items) {
    const raw = pick(item) || 'user';
    const group = raw === 'bundled' ? 'builtin' : raw;
    const list = buckets.get(group) ?? [];
    list.push(item);
    buckets.set(group, list);
  }
  return GROUP_ORDER
    .filter((group) => buckets.has(group))
    .map((group) => ({ group, items: buckets.get(group)! }));
}

/** 分组标题 i18n key */
function groupTitleKey(group: string): string {
  if (group === 'builtin') return 'modulesScopeBuiltin';
  if (group === 'project') return 'modulesScopeProject';
  if (group === 'plugin') return 'modulesScopePlugin';
  return 'modulesScopeUser';
}

/**
 * 单条资源行：名称 + 来源徽标 + 描述 + 启停开关
 *
 * 开关为乐观交互：点击即回调并短暂禁用防连点，真实状态由后端
 * 重新推送的 web_resources 快照回填；内置资源（hideToggle）不提供开关。
 */
function ModuleRow({
  lang, name, description, source, enabled, onToggle,
  toggleTitle, toggleDisabled, hideToggle, meta,
}: {
  lang: UiLanguage;
  name: string;
  description?: string;
  source: string;
  enabled: boolean;
  onToggle: (enabled: boolean) => void;
  /** 开关悬浮提示（如内联禁用/随插件启停说明） */
  toggleTitle?: string;
  /** 开关是否禁用（内联禁用钩子等） */
  toggleDisabled?: boolean;
  /** 不渲染开关（内置技能等核心资源，始终可用） */
  hideToggle?: boolean;
  /** 徽标右侧附加元信息（MCP 类型/传输、钩子匹配器等，等宽小字） */
  meta?: string;
}) {
  /** 乐观值：点击立即翻转，后端快照回推后以服务端状态为准 */
  const [optimistic, setOptimistic] = useState<boolean | null>(null);
  /** 防连点（短暂，不阻塞视觉反馈） */
  const [pending, setPending] = useState(false);
  // 仅当服务端值确认了乐观目标时才清除乐观值。若收到与目标不同的值
  // （写入完成前采集的过期快照、其它客户端的并发改动），保持乐观显示，
  // 避免"关→回弹开→再关"的闪烁；真正的失败由 10s 兜底回落
  useEffect(() => {
    setOptimistic((cur) => (cur !== null && enabled === cur ? null : cur));
  }, [enabled]);
  const badge = scopeBadge(source);
  const handleToggle = (value: boolean) => {
    if (toggleDisabled) return;
    setOptimistic(value);
    setPending(true);
    onToggle(value);
    setTimeout(() => setPending(false), 300);
    // 兜底：推送丢失时才回落到服务端值。超时不能太短——模块启停要等
    // 写盘 + 钩子/提示词刷新完成后才推快照，2s 内到达不了会让开关
    // 先回落成旧值、再被新快照改回来（视觉上"关→开→关"重复动画）
    window.setTimeout(() => setOptimistic((cur) => (cur === value ? null : cur)), 10000);
  };
  return (
    <div
      className="px-3 py-2.5 rounded-lg border border-border-light bg-surface-card-alt/60 hover:bg-surface-hover/50 transition-colors"
      title={description || undefined}
    >
      {/* 无描述行（规则等）垂直居中；有描述行开关与首行对齐 */}
      <div className={`flex justify-between gap-3 ${description ? 'items-start' : 'items-center'}`}>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-sm font-medium text-content-primary truncate">{name}</span>
            <span
              className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0 bg-surface-hover border border-[var(--badge-border)] ${badge.className}`}
            >
              {badge.dot && <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${badge.dot}`} />}
              {t(lang, badge.key)}
            </span>
            {meta && (
              <span className="text-[11px] font-mono text-content-disabled truncate">{meta}</span>
            )}
          </div>
          {description && (
            <div className="text-xs text-content-secondary mt-0.5 line-clamp-2">{description}</div>
          )}
        </div>
        {!hideToggle && (
          <div className={`shrink-0 ${description ? 'pt-0.5' : ''}`}>
            <ToggleSwitch
              checked={optimistic ?? enabled}
              onChange={handleToggle}
              disabled={pending || toggleDisabled}
              title={toggleTitle}
            />
          </div>
        )}
      </div>
    </div>
  );
}

/** 空态行 */
function EmptyHint({ text }: { text: string }) {
  return <div className="text-xs text-content-disabled py-6 text-center">{text}</div>;
}

/** 分组区块（组标题 + 行列表；与 AgentsTab 分组视觉一致；项目级组标题附完整工作区目录） */
function ScopeGroup({ lang, titleKey, workspace, children }: {
  lang: UiLanguage;
  titleKey: string;
  /** 项目级分组所属工作区完整目录（其余分组为空） */
  workspace?: string;
  children: ReactNode;
}) {
  return (
    <div>
      <div className={`${labelClass} ${workspace ? 'flex items-center gap-1.5 min-w-0' : ''}`}>
        <span className="shrink-0">{t(lang, titleKey)}</span>
        {workspace && (
          <span className="font-mono text-content-disabled truncate min-w-0" title={workspace}>
            {workspace}
          </span>
        )}
      </div>
      <div className="space-y-1.5">{children}</div>
    </div>
  );
}

/**
 * 设置表单 - 模块管理标签页组件
 *
 * 顶部子标签栏切换七大模块；资源清单按来源分组展示并附启停开关
 * （内置技能/内置子智能体无开关），子智能体子标签内嵌 AgentsTab。
 */
export function ExtensionModulesTab({
  lang, agentsApi, agentModels, workspaces, defaultWorkspace,
  plugins, skills, rules, mcpServers, hookEntries, workspacePath, hasWorkspace, onToggle,
}: ExtensionModulesTabProps) {
  /** 当前子标签（默认插件——它是其余资源的打包来源） */
  const [subTab, setSubTab] = useState<ModuleTabKind>('plugins');
  /** 子智能体内嵌向导模式（null 关闭 / 'create' 创建 / AgentEntry 编辑；受控传给 AgentsTab） */
  const [agentWizardMode, setAgentWizardMode] = useState<'create' | AgentEntry | null>(null);

  const renderGroups = <T extends { source?: string; scope?: string }>(
    items: T[],
    pick: (item: T) => string,
    renderRow: (item: T) => ReactNode,
    emptyKey: string,
  ) => {
    if (!hasWorkspace) return <EmptyHint text={t(lang, 'modulesNoWorkspace')} />;
    if (items.length === 0) return <EmptyHint text={t(lang, emptyKey)} />;
    return groupByScope(items, pick).map(({ group, items: groupItems }) => (
      <ScopeGroup
        key={group}
        lang={lang}
        titleKey={groupTitleKey(group)}
        workspace={group === 'project' ? (workspacePath ?? undefined) : undefined}
      >
        {groupItems.map(renderRow)}
      </ScopeGroup>
    ));
  };

  const renderBody = (): ReactNode => {
    if (subTab === 'plugins') {
      return (
        <div className="space-y-4">
          {renderGroups(
            plugins,
            (plugin) => plugin.scope ?? 'user',
            (plugin) => (
              <ModuleRow
                key={plugin.name}
                lang={lang}
                name={plugin.name}
                description={plugin.description}
                source={plugin.scope ?? 'user'}
                enabled={plugin.enabled}
                meta={plugin.is_builtin_browser ? 'browser' : undefined}
                onToggle={(enabled) => onToggle('plugin', plugin.name, enabled, plugin.scope)}
              />
            ),
            'modulesNoPlugins',
          )}
        </div>
      );
    }

    if (subTab === 'skills') {
      const skillItems = skills.filter((s) => s.kind !== 'command');
      return (
        <div className="space-y-4">
          {renderGroups(
            skillItems,
            (skill) => skill.source,
            (skill) => (
              <ModuleRow
                key={`${skill.source}-${skill.name}`}
                lang={lang}
                name={skill.name}
                description={skill.description}
                source={skill.source}
                enabled={skill.enabled ?? true}
                hideToggle={skill.source === 'bundled'}
                onToggle={(enabled) => onToggle('skill', skill.name, enabled, skill.scope ?? skill.source)}
              />
            ),
            'modulesNoSkills',
          )}
        </div>
      );
    }

    if (subTab === 'commands') {
      const commandItems = skills.filter((s) => s.kind === 'command');
      return (
        <div className="space-y-4">
          {renderGroups(
            commandItems,
            (command) => command.source,
            (command) => (
              <ModuleRow
                key={`${command.source}-${command.name}`}
                lang={lang}
                name={command.name}
                description={command.description}
                source={command.source}
                enabled={command.enabled ?? true}
                onToggle={(enabled) => onToggle('command', command.name, enabled, command.scope ?? command.source)}
              />
            ),
            'modulesNoCommands',
          )}
        </div>
      );
    }

    if (subTab === 'rules') {
      return (
        <div className="space-y-4">
          {renderGroups(
            rules,
            () => 'project',
            (rule) => (
              <ModuleRow
                key={rule.name}
                lang={lang}
                name={rule.name}
                source={rule.source || 'project'}
                enabled={rule.enabled ?? true}
                onToggle={(enabled) => onToggle('rule', rule.name, enabled, rule.source || 'project')}
              />
            ),
            'modulesNoRules',
          )}
        </div>
      );
    }

    if (subTab === 'hooks') {
      return (
        <div className="space-y-4">
          {renderGroups(
            hookEntries,
            (hook) => hook.source,
            (hook) => {
              const inlineDisabled = hook.inline_disabled === true;
              const toggleTitle = inlineDisabled ? t(lang, 'modulesHookInlineDisabledTip') : undefined;
              const meta = [hook.matcher ? `matcher=${hook.matcher}` : '', hook.type]
                .filter(Boolean).join(' · ');
              return (
                <ModuleRow
                  key={`${hook.source}-${hook.event}-${hook.matcher}-${hook.detail}`}
                  lang={lang}
                  name={hook.event}
                  description={hook.detail}
                  source={hook.source}
                  enabled={hook.enabled}
                  meta={meta || undefined}
                  toggleDisabled={inlineDisabled}
                  toggleTitle={toggleTitle}
                  onToggle={(enabled) => onToggle('hook', hook.event, enabled, hook.scope ?? hook.source)}
                />
              );
            },
            'modulesNoHooks',
          )}
        </div>
      );
    }

    // mcp
    return (
      <div className="space-y-4">
        {renderGroups(
          mcpServers,
          (server) => server.scope ?? 'user',
          (server) => {
            const isPluginScope = (server.scope ?? 'user') === 'plugin';
            return (
              <ModuleRow
                key={server.name}
                lang={lang}
                name={server.name}
                description={server.detail}
                source={server.scope ?? 'user'}
                enabled={server.enabled ?? true}
                meta={[server.type, server.state !== 'disabled' ? server.state : '']
                  .filter(Boolean).join(' · ') || undefined}
                toggleTitle={isPluginScope
                  ? t(lang, 'modulesMcpPluginScopeTip').replace(
                      '{plugin}', server.name.split(':', 1)[0] ?? server.name)
                  : undefined}
                onToggle={(enabled) => onToggle('mcp', server.name, enabled, server.scope ?? 'user')}
              />
            );
          },
          'modulesNoMcp',
        )}
      </div>
    );
  };

  return (
    <div className="space-y-3">
      {/* 子标签栏（模块内二级切换；均分整行宽度，不留右侧空白） */}
      <div className="flex w-full gap-1 rounded-lg bg-surface-card-alt border border-border-light p-1">
        {MODULE_SUBTABS.map(({ kind, labelKey }) => (
          <button
            key={kind}
            onClick={() => setSubTab(kind)}
            className={`flex-1 px-2 py-1.5 rounded-md text-xs font-medium transition-all cursor-pointer text-center whitespace-nowrap ${
              subTab === kind
                ? 'bg-primary text-white'
                : 'text-content-secondary hover:bg-surface-hover'
            }`}
          >
            {t(lang, labelKey)}
          </button>
        ))}
      </div>
      {subTab === 'agents' ? (
        <div className="space-y-3">
          <AgentsTab
            lang={lang}
            workspaces={workspaces}
            defaultWorkspace={defaultWorkspace}
            api={agentsApi}
            models={agentModels}
            wizardMode={agentWizardMode}
            onWizardModeChange={setAgentWizardMode}
          />
          {/* 创建入口置于列表底部（向导打开时隐藏，由 AgentsTab 内嵌表单接管；
              打开前清除上次向导残留态，工具/模型列表由表单挂载时的 onInit 拉取） */}
          {!agentWizardMode && (
            <div className="flex justify-end">
              <button
                onClick={() => {
                  agentsApi.clearWizardState();
                  setAgentWizardMode('create');
                }}
                className="px-4 py-2 text-sm text-white bg-primary hover:bg-primary-hover rounded-lg transition-colors cursor-pointer"
              >
                {t(lang, 'agentsTabCreate')}
              </button>
            </div>
          )}
        </div>
      ) : (
        renderBody()
      )}
    </div>
  );
}
