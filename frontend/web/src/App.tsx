/**
 * @fileoverview Web 前端应用主组件
 *
 * 本模块是 IllusionAgent Web 前端的核心入口，负责：
 * 1. 整体应用布局与组件组合
 * 2. WebSocket 会话管理
 * 3. 处理用户提交的命令
 * 4. 管理侧边栏和右侧面板的折叠/展开状态
 * 5. Toast 通知显示
 * 6. 删除会话弹窗
 * 7. 权限和问答模态框响应
 *
 * @module App
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { normalizeLanguage, t, type UiLanguage } from './i18n';
import { settingsApi } from './api';
import { useWebSocketSession } from './hooks/useWebSocketSession';
import { useTheme } from './hooks/useTheme';
import Sidebar from './components/Sidebar';
import ChatArea from './components/ChatArea';
import PromptInput, { type PromptInputHandle } from './components/PromptInput';
import { buildSlashCatalog, builtinForLine } from './utils/slashTokens';
import { SlashCatalogContext } from './utils/mention';
import Toolbar from './components/Toolbar';
import type { WorkspacePickerData } from './components/WorkspacePicker';
import RightPanel, { RightPanelControls } from './components/RightPanel';
import TitleBar from './components/TitleBar';
import ConnectingOverlay, { type IconPhase } from './components/ConnectingOverlay';
import ImagePreview from './components/ImagePreview';
import FileViewerModal from './components/FileViewerModal';
import FilePreviewPanel from './components/FilePreviewPanel';
import { CustomInputModal } from './components/CustomInputModal';
import { SetupForm, prefetchSetupFormCache } from './components/SetupForm';
import type { SetupTabKey } from './components/SetupForm';
import type { ModuleToggleKind } from './components/ExtensionModulesTab';
import { GoalBar } from './components/GoalBar';
import { QueuePanel } from './components/QueuePanel';
import { ToastMarkdown } from './components/ToastMarkdown';
import type { AgentTaskItem, GoalStatus, PluginSnapshot, UserSubmission } from './types/protocol';
import { useImageAttachments } from './hooks/useImageAttachments';
import { MarkdownLinkContext, MediaResolveContext } from './components/MarkdownContent';
import { PICK_ELEMENT_SCRIPT } from './lib/webElementPickerScript';
import {
  buildPromptWithWebElementContexts,
  dispatchWebElementContextAddToChat,
  isWebElementContextPayload,
  parsePromptWebElementContexts,
  type WebElementContextComposerAttachment,
  type WebElementContextPayload,
} from './lib/webElementContext';
import { useWebElementContexts } from './hooks/useWebElementContexts';
import { isAppSupervised, notificationNeedsPriming, notifyDesktop, playToastSound, primeNotificationPermission, type NotifyLevel } from './utils/notify';
import { authQueryString } from './utils/launchToken';
import { FolderClosedIcon, FolderOpenIcon, MaximizeIcon } from './components/icons';

/** WebSocket 连接地址（附带 launch token：启动时 URL 携带，后续靠
 *  sessionStorage 恢复 / 后端签名 cookie 兜底） */
const WS_URL = (() => {
  const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
  const base = `${scheme}://${window.location.host}/ws`;
  const tokenQuery = authQueryString();
  return tokenQuery ? `${base}${tokenQuery}` : base;
})();

/** Toast 通知显示时长（毫秒） */
const TOAST_DURATION = 5000;

/** 遮罩图标就绪鼓点（swell）时长：与 tailwind.config.js 的 icon-swell 定义
 *  保持一致，arming 兜底定时器以此为基准（见遮罩退场 effect） */
const ICON_SWELL_ANIMATION_MS = 1100;

/**
 * 去掉命令反馈中的 Usage 用法提示段
 *
 * Usage 是斜杠命令的终端语法教学（后端 registry 统一追加，或处理器自带），
 * 对 terminal 有意义；Web/Desktop 的 toast 只关心执行结果本身。命中
 * 「行首 Usage:/用法:」即整段截断——若全文就是用法提示则返回空串，
 * 由调用方直接吞掉这次 toast。
 */
function stripUsageHint(text: string): string {
  const idx = text.search(/(?:^|\n)\s*(?:Usage|用法|使用方法)\s*[:：]/i);
  if (idx === -1) return text;
  return text.slice(0, idx).trim();
}

/** B 通道允许的指令集合（前端识别并走 web_query） */
const B_COMMANDS = ['compact', 'export', 'init', 'rename'];
// 阻塞会话的指令（busy 中不可用，通过 toast 提示）；余下 B 类指令为非阻塞，不改变 busy 状态
const BLOCKING_COMMANDS = new Set(['compact']);
/** /goal 的瞬时子命令：不驱动轮次，不进入 busy（resume 除外——它 rearm 并立即续跑） */
const GOAL_INSTANT_SUBCOMMANDS = new Set(['clear', 'pause', 'edit']);

/** 右栏显隐状态（折叠后由聊天列右上角的窄条按钮组承载） */
type RightPanelState = 'collapsed' | 'expanded';

/** 右栏（区块栏）最小宽度 */
const MIN_RIGHT_PANEL = 260;
/** 文件预览列最小宽度 */
const MIN_PREVIEW_PANEL = 280;
/** 右栏整体（区块栏 + 预览列）宽度上限占屏宽比例（50%） */
const MAX_RIGHT_STACK_RATIO = 0.5;
/** 右栏 ↔ 折叠窄条放大/缩小过渡时长（与 index.css 的 zoom-out 动画一致） */
const RIGHT_PANEL_TRANSITION_MS = 160;

/** 右栏过渡延迟：减弱动效偏好下立即切换，避免面板空白滞留 */
function rightPanelTransitionDelay(): number {
  if (typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    return 0;
  }
  return RIGHT_PANEL_TRANSITION_MS;
}

/**
 * 应用主组件
 *
 * Web 前端的根组件，负责组合所有子组件并管理全局状态。
 *
 * @returns 返回应用的 JSX 元素
 */
export default function App() {
  const session = useWebSocketSession(WS_URL);
  const slashCatalog = useMemo(() => buildSlashCatalog(session.builtinCommands, session.slashCommands),
    [session.builtinCommands, session.slashCommands]);

  const handlePluginToggle = useCallback((plugin: PluginSnapshot, enabled: boolean) => {
    // 绑定生成该插件行的资源快照，切换会话时也能校验操作的目标。
    if (!session.connected || !session.resourcesCwd) return;
    session.sendRequest({
      type: 'web_plugin_toggle',
      setting_key: plugin.name,
      setting_value: enabled,
      plugin_scope: plugin.scope,
      cwd: session.resourcesCwd,
    });
  }, [session.connected, session.resourcesCwd, session.sendRequest]);

  /** 七大扩展模块启停（设置页模块 Tab）：资源来源 scope 由后端路由存储 */
  const handleModuleToggle = useCallback((module: ModuleToggleKind, name: string, enabled: boolean, scope?: string) => {
    // 绑定生成资源行的快照目录，切换会话/目录时由后端校验目标有效性。
    if (!session.connected || !session.resourcesCwd) return;
    session.sendRequest({
      type: 'web_module_toggle',
      module,
      setting_key: name,
      setting_value: enabled,
      scope,
      cwd: session.resourcesCwd,
    });
  }, [session.connected, session.resourcesCwd, session.sendRequest]);

  // 在 App 顶层应用主题（dark class 写到 <html>）。
  // 主界面在遮罩褪去前不渲染，若只靠子组件的 useTheme 挂载来应用主题，
  // 深色模式会在遮罩褪去前从未生效，导致主界面以浅色呈现。
  useTheme();

  // 全局禁止鼠标点击按钮时的默认聚焦（capture 阶段）。
  // 浏览器原生行为：鼠标点击过的 <button> 会保留 DOM 焦点，此后按 Enter
  // 会经原生 click 再次触发该按钮——表现为"变更卡片点开后按 Enter 反而
  // 折叠""弹窗按钮被回车误触"等一系列回车误绑定。preventDefault 后鼠标
  // 点击不再转移焦点，Enter 始终作用于真实焦点处（如输入框）；键盘 Tab
  // 导航聚焦不受影响，click 事件照常派发。
  // 组件内已有的局部 onMouseDown preventDefault（MessageActions /
  // ModalCard / GlassDropdown）与本规则重复，保留作纵深防御。
  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      const target = e.target instanceof Element ? e.target : null;
      if (target?.closest('button')) e.preventDefault();
    };
    document.addEventListener('mousedown', onMouseDown, true);
    return () => document.removeEventListener('mousedown', onMouseDown, true);
  }, []);

  // 遮罩褪去时机：首个会话内容（web_restore_completed）呈现完成即褪去。
  // 桌面端窗口启动即最大化（见 desktop createWindow maximized:true），
  // 无需在此触发 maximize 或等待全屏时机。
  const [revealReady, setRevealReady] = useState(false);
  useEffect(() => {
    if (session.connected && !session.bootstrapping) {
      setRevealReady(true);
    }
  }, [session.connected, session.bootstrapping]);

  // 遮罩退场：三段式递进——arming（就绪瞬间在持续旋转之上叠发一次就绪
  // 鼓点 scale 1→1.06→1，onAnimationEnd 门控播完才继续，期间遮罩保持
  // 不透明）→ 双 rAF + 90ms 空闲拍等主界面挂载长尾冲刷 → 700ms ease-out
  // 揭幕过渡；过渡自然结束经 onFaded 回调在此卸载，另有兜底定时器防
  // transitionEnd 丢失（后台节流 / reduced-motion）。淡出期间放行下层
  // 交互，结束后再卸载。
  const overlayVisible = !session.connected || session.bootstrapping || !revealReady;
  const [overlayMounted, setOverlayMounted] = useState(overlayVisible);
  const [overlayFading, setOverlayFading] = useState(false);
  // 收束动画完成标记：arming → fading 的闸门（false 期间淡出链不启动，
  // 收束动画"完整播完不被打断"由此保证）
  const [ascendDone, setAscendDone] = useState(false);
  const handleOverlayFaded = useCallback(() => setOverlayMounted(false), []);
  const handleAscendComplete = useCallback(() => setAscendDone(true), []);
  // 遮罩错误「重新连接」：整页重载（WebSocket 会话重建；token 来自
  // sessionStorage / URL，cookie 由后端自动携带）
  const handleOverlayRetry = useCallback(() => window.location.reload(), []);

  // 首帧静态遮罩（index.html #boot-splash）退场：本遮罩挂载即完全不透明、
  // 与静态层像素级同画面（同 /icon.png、同 clamp 尺寸、同 drop-shadow），
  // 此刻移除无感。挂载即移除而非等揭幕，避免错误态遮罩常显时残留僵尸
  // 节点；静态层已把 /icon.png 拉进内存缓存，overlay 图标解码零延迟。
  useEffect(() => {
    document.getElementById('boot-splash')?.remove();
  }, []);

  // 阶段一（arming）：就绪瞬间立即叠发就绪鼓点。兜底截止（deadline）应对
  // 后台节流下 animationend 延迟/丢失（对齐阶段二双 rAF 链的 deadline
  // 模式，setTimeout 后台仅节流到秒级、仍会触发）——兜底触发直接放行，
  // 仅牺牲后台场景（用户不可见）的动画完整性。overlayVisible 期间复位
  // 三态：错误/断连把遮罩拉回常显后，下一次就绪重新走完整递进。
  useEffect(() => {
    if (overlayVisible) {
      setOverlayMounted(true);
      setOverlayFading(false);
      setAscendDone(false);
      return;
    }
    if (!overlayMounted || ascendDone) return;
    const deadline = window.setTimeout(
      () => setAscendDone(true),
      ICON_SWELL_ANIMATION_MS + 500,
    );
    return () => clearTimeout(deadline);
  }, [overlayVisible, overlayMounted, ascendDone]);

  // 阶段二（fading）：就绪鼓点播完（ascendDone）后进入既有两段式淡出。
  useEffect(() => {
    if (overlayVisible || !overlayMounted || !ascendDone) return;
    // 两段式淡出：本 effect 触发时主界面正与遮罩在同一个 React commit 里
    // 完成首次大规模挂载（revealReady 门控翻转）——若同帧启动 opacity 过渡，
    // 过渡前几帧会被挂载长任务挤掉，表现为起步卡顿。故先保持遮罩完全不
    // 透明（重挂载被盖在背后，卡顿不可见），双 rAF 确认该帧绘制完成、主
    // 线程空闲后再启动过渡；此后 opacity 走合成器，稳定顺滑。收束动画的
    // ~1.1s 已顺带给挂载长尾充裕的冲刷时间，双 rAF + 空闲拍保留为帧对齐
    // 保险。
    //
    // 兜底截止（deadline）：桌面壳窗口被遮挡/最小化时 Chromium 会暂停后台
    // 页面的 requestAnimationFrame（background throttling），双 rAF 链可能
    // 永远不落地，白色遮罩将冻结在打开的设置表单上方——首次登录场景下表单
    // 藏于遮罩之后，应用表现为"始终卡在遮罩层"。deadline 用 setTimeout 推进
    // （后台仅是节流到秒级、仍会触发），保证遮罩必然进入淡出状态；rAF 链
    // 正常落地时先取消 deadline，保留原有的帧对齐收益。
    let raf1 = 0;
    let raf2 = 0;
    let beat = 0;
    const deadline = window.setTimeout(() => {
      // 后台节流下 rAF 链永不落地：取消链上还挂着的回调，避免恢复可见性后
      // 再执行一次重复的（幂等）fade 推进；随后直接置 fading 启动淡出
      cancelAnimationFrame(raf1);
      cancelAnimationFrame(raf2);
      clearTimeout(beat);
      setOverlayFading(true);
    }, 650);
    raf1 = requestAnimationFrame(() => {
      raf2 = requestAnimationFrame(() => {
        // 再让出一拍（~90ms）：挂载后紧跟的增量布局/字体/图片解码等
        // 长尾工作在遮罩仍不透明时冲刷完毕，过渡启动时主线程真正空闲
        clearTimeout(deadline);
        beat = window.setTimeout(() => setOverlayFading(true), 90);
      });
    });
    return () => {
      cancelAnimationFrame(raf1);
      cancelAnimationFrame(raf2);
      clearTimeout(deadline);
      clearTimeout(beat);
    };
  }, [overlayVisible, overlayMounted, ascendDone]);
  // 兜底卸载：正常由 onTransitionEnd 触发；900ms 覆盖 700ms 过渡 + 余量，
  // 防过渡事件丢失（后台节流 / reduced-motion 场景）
  useEffect(() => {
    if (!overlayFading) return;
    const timer = setTimeout(() => setOverlayMounted(false), 900);
    return () => clearTimeout(timer);
  }, [overlayFading]);
  // 图标运动阶段下发：匀速旋转 + 呼吸自挂载即持续（连接期 = 收束期，合并
  // 为一段环境运动）；就绪后叠发一次缩放鼓点（ascend），播完进 rest 待揭幕。
  // 幅度递进：环境呼吸 ±3.5% < 就绪鼓点 ±6% < 揭幕整层淡出
  const overlayIconPhase: IconPhase =
    overlayVisible || !overlayMounted ? 'breathe' : ascendDone ? 'rest' : 'ascend';
  const lang: UiLanguage = useMemo(
    () => normalizeLanguage(session.status?.ui_language),
    [session.status?.ui_language],
  );
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  // 输入框与工具栏的互斥浮层（plus/usage/ws/mode/model/effort），null 表示全部收起
  const [activeMenu, setActiveMenu] = useState<string | null>(null);
  // 区块栏与后台任务预览独立，查看运行列表不改变右栏布局
  const [rightPanelState, setRightPanelState] = useState<RightPanelState>('collapsed');
  const rightPanelCollapsed = rightPanelState === 'collapsed';
  // 右栏 ↔ 折叠窄条切换过渡：先播放缩小动画，动画结束后再切换状态
  const [rightPanelClosing, setRightPanelClosing] = useState(false);
  const [dockClosing, setDockClosing] = useState(false);
  const rightPanelClosingRef = useRef(false);
  const dockClosingRef = useRef(false);
  const panelCloseTimerRef = useRef<number | null>(null);
  const dockCloseTimerRef = useRef<number | null>(null);
  const isDesktopShell = typeof window !== 'undefined' && !!window.illusionDesktop;
  // 内置浏览器预览卡片只由显式用户动作打开（+ 面板/URL 栏/右栏浏览器区块），
  // 浏览器启动（agent 首次操作或新 tab）不自动弹出、不抢占前台。
  // 元素选择模式（预览卡片浏览器工具栏开关）+ 拾取结果 → 窗口事件 →
  // composer pill 附件（picker payload 经事件流入 composer，
  // 提交时序列化为 `# Web page elements:` 块）——两条拾取路径共用
  const [browserPickMode, setBrowserPickMode] = useState(false);
  const lastPickSeqRef = useRef(0);
  // 工作区归属键（与 useWebElementContexts 同一口径：空目录回落 'default'）
  const pickWorkspacePath = session.activeWorkspaceCwd || session.resourcesCwd || 'default';
  /** 拾取 payload 归一化：picker 脚本返回 {status, element}，取 element 并补齐归属 */
  const toElementPayload = useCallback((raw: Record<string, unknown>): WebElementContextPayload | null => {
    const inner = (raw.element && typeof raw.element === 'object' && !Array.isArray(raw.element))
      ? raw.element as Record<string, unknown>
      : raw;
    const payload = { ...inner, workspacePath: pickWorkspacePath } as WebElementContextPayload;
    return isWebElementContextPayload(payload) ? payload : null;
  }, [pickWorkspacePath]);
  /** 拾取结果 → 派发加入聊天事件（web/桌面两条路径统一入口）。
   *  必须引用稳定：桌面注入 effect 依赖该回调，引用抖动会导致
   *  「重注入 + 取消脚本」把进行中的选择态打断、结果被丢弃。 */
  const emitPickedElement = useCallback((raw: Record<string, unknown> | null | undefined) => {
    if (!raw) return;
    const payload = toElementPayload(raw);
    if (payload) dispatchWebElementContextAddToChat(payload);
  }, [toElementPayload]);
  // composer 拾取附件（pill）：悬停展开详情、可单条/整组移除；提交时序列化
  const imageAttachments = useImageAttachments(`${pickWorkspacePath}\0${session.activeSessionId ?? ''}`, lang);
  const webElementContexts = useWebElementContexts({
    workspacePath: pickWorkspacePath,
    scopeId: session.activeSessionId,
  });
  /** 桌面 webview 拾取回调（引用必须稳定：注入 effect 依赖它） */
  const handleBrowserPickResult = useCallback((info: Record<string, unknown> | null) => {
    setBrowserPickMode(false);
    emitPickedElement(info);
  }, [emitPickedElement]);
  useEffect(() => {
    const pick = session.browserPick;
    if (!pick || pick.seq === lastPickSeqRef.current) return;
    lastPickSeqRef.current = pick.seq;
    if (pick.pick) {
      emitPickedElement(pick.pick as unknown as Record<string, unknown>);
    } else if (pick.error) {
      showToast(pick.error, 'error');
    }
    setBrowserPickMode(false);
  }, [session.browserPick, lang]); // eslint-disable-line react-hooks/exhaustive-deps
  // 拾取模式切换：开启向页面注入选择器脚本，关闭取消。
  // 桌面模式由 BrowserHostLayer 直注入 webview（不经后端 pick 长任务），
  // 避免同一 webview 双重注入；web 模式走后端 pick_start 长等待，
  // 并顺带拉一帧截图让页面内的选择器 overlay 在流上可见。
  const prevPickModeRef = useRef(false);
  useEffect(() => {
    if (browserPickMode === prevPickModeRef.current) return;
    prevPickModeRef.current = browserPickMode;
    if (isDesktopShell) return;
    if (browserPickMode) {
      session.sendRequest({ type: 'web_browser_pick_start', value: PICK_ELEMENT_SCRIPT });
      session.sendRequest({ type: 'web_browser_capture' });
    } else {
      session.sendRequest({ type: 'web_browser_pick_cancel' });
    }
  }, [browserPickMode, session.sendRequest, isDesktopShell]);
  // 选择态 Esc 兜底退出（焦点在页面内由注入脚本处理，
  // 焦点在外层任何位置时此处兜底，保证选择态不因焦点位置卡住）
  useEffect(() => {
    if (!browserPickMode) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      setBrowserPickMode(false);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [browserPickMode]);
  // 浏览器面板锁存：open 一旦发生就保持挂载（forceMount 语义），关闭浏览器
  // 也不卸载 guest（下次 agent 导航零冷启动）
  const [browserPaneOpen, setBrowserPaneOpen] = useState(false);
  const prevActiveSessionRef = useRef<string | null>(null);

  /**
   * 预览卡片最大化：折叠区块栏 + 预览列占满右半屏
   *
   * 唯一实现，两个调用方——新标签页首次出现（自动）与用户显式打开浏览器
   * （区块行点击 / 地址栏回车）。两处若各写一份就会互相覆盖（先展开又折叠
   * 的抖动），也让宽度裁决分散成多份
   */
  const maximizePreview = useCallback(() => {
    setRightPanelState('collapsed');
    setPreviewPanelWidth(Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO));
  }, []);

  /**
   * 展开预览卡片（agent 自动路径）
   *
   * 只挂载面板并激活浏览器标签页，绝不重排用户布局：agent 每个浏览器工具的
   * 状态回推都会走到这里，任何宽度/折叠裁决都会让右栏反复展开折叠（闪烁根因）
   *
   * useCallback 稳定引用：本回调是浏览器自动展开 effect 的依赖，每次渲染
   * 重建会让 effect 在 App 任意渲染后都执行（含浏览器空闲期间的无关渲染），
   * 是 React #185（更新深度超限）的高风险链条
   */
  const openBrowserPaneLight = useCallback((opts?: { activateNewestBrowserTab?: boolean }): void => {
    setBrowserPaneOpen(true);
    session.openBrowserPreview(opts);
  }, [session.openBrowserPreview]);

  /**
   * 展开预览卡片（用户手动入口：区块行点击 / 地址栏回车）
   *
   * 揭开用户主动收起的那一层并最大化卡片——与文件预览的展开完全同路
   * （同一 maximizePreview），不在这里另写宽度裁决
   */
  const expandForBrowser = useCallback((opts?: { activateNewestBrowserTab?: boolean; tabId?: string }): void => {
    setBrowserPaneOpen(true);
    setPreviewHidden(false);
    // 弹窗放大态下停靠列不渲染，浏览器标签页会被弹窗吞掉 → 主动退出放大
    setPreviewPopOut(false);
    maximizePreview();
    session.openBrowserPreview(opts);
  }, [maximizePreview, session.openBrowserPreview]);
  // 自动展开预览卡片（仅桌面）：agent 工具建 tab 的 create 指令需要渲染层
  // guest 挂载点，否则 attach 超时、工具全瘫。web 端是截图流、没有 guest，
  // 浏览器状态只显示在右栏区块——自动展开反而会在进入会话时误触发
  // （后端先推 closed、随后真实 open 状态到达，被误读为"浏览器刚被打开"）。
  //
  // 触发面只有两个，都以"本页生命周期内的变化"为准：
  // 1. 浏览器 closed→open 跃迁（agent 首次启动浏览器）；
  // 2. 浏览器运行中出现新后端 tab（agent 建 tab 时卡片可能没开过——必须
  //    展开，否则渲染层 guest 无处挂载、工具全瘫）。
  // 首次收到 browser_state 时浏览器可能已经在运行（关窗即托盘、页面刷新）：
  // 在场 tab 一律记为"已知"，绝不替用户弹开卡片——用户明确要求关闭的
  // 状态必须保持关闭。
  const browserPhaseRef = useRef<{ open: boolean; ids: Set<string> } | null>(null);
  useEffect(() => {
    if (!isDesktopShell) return;
    const state = session.browserState;
    if (!state) return; // 首个 browser_state 尚未到达
    const prev = browserPhaseRef.current;
    const ids = state.open ? state.tabs.map((tb) => tb.id) : [];
    if (!prev) {
      browserPhaseRef.current = { open: state.open === true, ids: new Set(ids) };
      return;
    }
    const reopened = state.open === true && !prev.open;
    const newTab = ids.some((id) => !prev.ids.has(id));
    browserPhaseRef.current = { open: state.open === true, ids: new Set([...prev.ids, ...ids]) };
    const noBrowserTab = !session.previewTabs.some((tb) => tb.kind === 'browser');
    // 需至少已有 tab 才自动展开：用户点外链/输入网址会先推 open=true tabs=[]，
    // 此后的新 tab 状态会由 openBrowserPreview 正常接管；空 tabs 阶段误触发
    // 会补一个占位「浏览器」tab 并重发 web_browser_open（占位页闪没 + 干扰激活）
    if (state.open && !document.hidden && noBrowserTab && ids.length > 0 && (reopened || newTab)) {
      setBrowserPaneOpen(true);
      openBrowserPaneLight();
    }
  }, [isDesktopShell, session.browserState, openBrowserPaneLight, session.previewTabs]);
  // 左栏展开宽度固定，不允许拖动；折叠后的图标列宽度由 Sidebar 管理
  const sidebarWidth = 280;
  const [rightPanelWidth, setRightPanelWidth] = useState(260);
  // 正在终止的后台任务（回执前禁用按钮，避免重复点击）
  const [stoppingTaskIds, setStoppingTaskIds] = useState<string[]>([]);
  // 任务进入终态（can_stop=false）后立即解除终止按钮禁用，不依赖 10s 兜底
  useEffect(() => {
    const running = new Set(session.agentTasks.filter(task => task.can_stop).map(task => task.id));
    setStoppingTaskIds(ids => {
      const next = ids.filter(id => running.has(id));
      return next.length === ids.length ? ids : next;
    });
  }, [session.agentTasks]);
  // 收起预览列时保留标签页与浏览器，恢复入口跟随右上角按钮组
  const [previewHidden, setPreviewHidden] = useState(false);
  // 文件预览停靠列宽与弹窗形态：默认停靠右栏右侧，可"弹窗查看"放大。
  // 初始宽度受右栏整体 ≤ 1/2 屏上限约束（窄窗口下收敛，避免拖拽级联在
  // 触底边界处产生跳变）
  const [previewPanelWidth, setPreviewPanelWidth] = useState(() =>
    Math.max(280, Math.min(420, Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO) - 261)),
  );
  const [previewPopOut, setPreviewPopOut] = useState(false);
  const dragRef = useRef<{ side: 'right' | 'preview'; startX: number; startW: number } | null>(null);
  // 预览自动扩宽的防重入标记：记录已处理过的 tab 键（kind|path），
  // 打开新 tab（新键首次出现）时调整一次，载荷刷新（加载中→内容）不重复调整
  const autoWidenKeysRef = useRef<Set<string>>(new Set());
  // 用户是否已手动调整过右栏：点开/折叠区块栏、拖动各栏宽度时置位。
  // 置位后文件预览不再自动折叠区块栏或调整预览列宽度，尊重用户的自定义设置
  const userAdjustedPanelsRef = useRef(false);

  // 内联选项状态：由 hook 按会话维护（session.inlineOptions / session.setInlineOptions），
  // 切换会话时选项随会话隔离，互不串扰

  // 自定义文本输入模态框状态（现仅由 /rename 触发）
  const [customInputModal, setCustomInputModal] = useState<{
    prompt: string;
    command: 'rename';
    invalidMessage?: string;
    targetSessionId?: string;
  } | null>(null);

  // 回退确认弹窗状态
  const [rewindConfirm, setRewindConfirm] = useState<{ turns: number } | null>(null);
  // 重新生成：存储待重发的 user 消息文本，rewind 完成后自动重发
  const pendingRegenerateRef = useRef<UserSubmission | null>(null);
  const prevBusyRef = useRef(false);
  const promptInputRef = useRef<PromptInputHandle>(null);
  // rewind 回退到开头时欢迎界面重新挂载 PromptInput，用 state 持久化回退文本
  const [rewindDraft, setRewindDraft] = useState<string | null>(null);

  // Toast 状态（persistent：常驻 toast，无自动消失时限，仅手动关闭）
  const [toastMessage, setToastMessage] = useState<{ text: string; type: 'success' | 'error' | 'info' | 'warning'; persistent?: boolean } | null>(null);
  const [toastExiting, setToastExiting] = useState(false);
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const toastHoverRef = useRef(false);
  // 常驻标记镜像：悬浮离开事件据此决定是否恢复自动消失（常驻永不自动消失）
  const toastPersistentRef = useRef(false);
  const toastKeyRef = useRef(0);
  // 当前 toast 的来源类别（压缩类 toast 用原地更新，避免开始/结果连续闪两次）
  const toastKindRef = useRef<string | null>(null);

  const closeToast = useCallback(() => {
    setToastExiting(true);
    toastPersistentRef.current = false;
    setTimeout(() => {
      setToastMessage(null);
      setToastExiting(false);
      toastKindRef.current = null;
    }, 200);
  }, []);

  const showToast = useCallback((text: string, type: string, sound = false, persistent = false, kind?: string) => {
    if (sound) playToastSound(type as NotifyLevel);
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    toastKeyRef.current += 1;
    setToastExiting(false);
    toastKindRef.current = kind ?? null;
    setToastMessage({ text, type: type as 'success' | 'error' | 'info' | 'warning', persistent });
    toastHoverRef.current = false;
    toastPersistentRef.current = persistent;
    if (persistent) return;
    toastTimerRef.current = setTimeout(() => {
      if (!toastHoverRef.current) { closeToast(); }
      toastTimerRef.current = null;
    }, TOAST_DURATION);
  }, [closeToast]);

  /** 原地更新当前 toast：保留入场动画与卡片位置，只刷新文案与计时段 */
  const updateToast = useCallback((text: string, type: string, persistent = false) => {
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    setToastExiting(false);
    setToastMessage({ text, type: type as 'success' | 'error' | 'info' | 'warning', persistent });
    toastHoverRef.current = false;
    toastPersistentRef.current = persistent;
    if (persistent) return;
    toastTimerRef.current = setTimeout(() => {
      if (!toastHoverRef.current) { closeToast(); }
      toastTimerRef.current = null;
    }, TOAST_DURATION);
  }, [closeToast]);

  const handleToastMouseEnter = useCallback(() => {
    toastHoverRef.current = true;
    if (toastTimerRef.current) { clearTimeout(toastTimerRef.current); toastTimerRef.current = null; }
  }, []);

  const handleToastMouseLeave = useCallback(() => {
    toastHoverRef.current = false;
    // 常驻 toast 无消失时限：悬浮离开不调度自动关闭
    if (toastPersistentRef.current) return;
    toastTimerRef.current = setTimeout(() => { closeToast(); toastTimerRef.current = null; }, TOAST_DURATION);
  }, [closeToast]);

  /**
   * 注册回调函数
   *
   * 将内联选项请求和指令结果回调注册到会话中。
   */
  useEffect(() => {
    // 注：select_request 内联选项已由 hook 按会话路由（session.inlineOptions），
    // 无需在此注册 onSelectRequest 回调
    session.setOnRewindRestored((text, images) => {
      imageAttachments.replace(images);
      // 被回退的 user 消息可能带拾取块（`# Web page elements:`）：解析回
      // composer 附件（卡片形态），只把可见正文回填输入框，避免整块以
      // 纯文本形式落进输入框、重发时块内容重复拼接
      const parsed = parsePromptWebElementContexts(text, {
        workspacePath: pickWorkspacePath,
      });
      webElementContexts.addContexts(parsed.webElementContexts);
      // 持久化回退文本：回退到欢迎界面时输入框重挂载，靠 initialDraft 兜底回填；
      // 普通 rewind 时 ref 即时回填（两者不冲突）
      setRewindDraft(parsed.visibleContent);
      promptInputRef.current?.setDraft(parsed.visibleContent);
    });
    session.setOnCommandResult((text, type) => {
      // Usage 用法提示是终端专属信息，web/desktop 的 toast 不展示；
      // 历史来源可能带 "error:" 字面前缀，统一剥掉由红色样式表达错误语义
      const clean = stripUsageHint(text).replace(/^error:\s*/i, '');
      if (clean) showToast(clean, type);
    });
    // 版本更新提醒：连接建立后后端异步检查，有新版本时弹 toast
    session.setOnUpdateAvailable((version) => {
      showToast(t(lang, 'update_available').replace('{version}', version), 'info');
    });
    // toast 通知（任务完成/终止、询问、权限）：后端已按 settings.json 的
    // notifications 开关过滤并本地化文案，这里只做呈现决策——
    //   1. 用户正在监管界面（可见且聚焦）时静默丢弃：界面内的运行状态与
    //      待确认模态框用户直接可见；
    //   2. 其余状态一律只走系统级通知（桌面壳为 Electron 系统通知，浏览器
    //      为 Web Notification）+ 提示音，应用内不再有对应卡片——避免同
    //      一事件"系统横幅 + 应用内 toast"双重打扰。
    session.setOnToast((payload) => {
      // 压缩是过程提示：应用内 toast 展示，不写入转录，也不透传系统通知。
      if (payload.kind === 'compact') {
        const persistent = payload.persistent === true;
        // 同一压缩流程的开始/结果共用一张 toast：原地更新文案，避免连续闪烁
        if (toastKindRef.current === 'compact') {
          updateToast(payload.body, payload.level, persistent);
        } else {
          showToast(payload.body, payload.level, false, persistent, 'compact');
        }
        return;
      }
      if (isAppSupervised()) return;
      notifyDesktop(payload.title || 'IllusionAgent', payload.body);
      if (payload.play_sound) {
        playToastSound(payload.level === 'warning' ? 'info' : payload.level);
      }
    });
    // 模型请求重试耗尽：失败原因以常驻 toast 展示（无消失时限，手动关闭）
    session.setOnRetryFailed((message) => {
      showToast(message, 'error', false, true);
    });
    return () => {
      session.setOnSelectRequest(null);
      session.setOnRewindRestored(null);
      session.setOnCommandResult(null);
      session.setOnUpdateAvailable(null);
      session.setOnToast(null);
      session.setOnRetryFailed(null);
    };
  }, [session.setOnSelectRequest, session.setOnCommandResult, session.setOnUpdateAvailable, session.setOnToast, session.setOnRetryFailed, session.setOnRewindRestored, webElementContexts.addContexts, imageAttachments.replace, pickWorkspacePath, showToast, updateToast, lang]);

  // 浏览器模式下的通知权限预申请：Chromium 拦截后台/无手势的
  // requestPermission，若等页面隐藏后透传时才申请会被静默拒绝。
  // 借首次点击/按键手势申请一次；拿到结果（granted/denied）后自动摘除监听。
  useEffect(() => {
    if (!notificationNeedsPriming()) return;
    const maybePrime = () => {
      primeNotificationPermission();
      if (!notificationNeedsPriming()) {
        document.removeEventListener('pointerdown', maybePrime, true);
        document.removeEventListener('keydown', maybePrime, true);
      }
    };
    document.addEventListener('pointerdown', maybePrime, true);
    document.addEventListener('keydown', maybePrime, true);
    return () => {
      document.removeEventListener('pointerdown', maybePrime, true);
      document.removeEventListener('keydown', maybePrime, true);
    };
  }, []);

  /**
   * 处理面板大小调整开始
   *
   * 右栏两条分隔条共用"触底级联"语义（任一侧触达最小宽度后不再卡住，
   * 继续同向拖动 → 整个右栏整体联动缩放，聊天区同步让位/收窄）：
   * - right：聊天区|右栏（向右拖右栏区块变窄）；上限约束的是右栏整体
   *   （右栏 + 预览列）宽度 ≤ 1/2 屏；区块触底后继续右拖 → 预览列同步
   *   收缩、整个右栏缩小
   * - preview：右栏|预览列（等总量再分配——向右拖右栏变宽、预览列等量
   *   变窄）；预览列触底后继续右拖 → 整个右栏缩小（区块收缩、聊天区变宽）；
   *   区块触底后继续左拖 → 整个右栏增大（预览列继续变宽），镜像对称
   *
   * @param side - 要调整的面板（'right' 右栏 / 'preview' 预览列）
   * @param e - 鼠标事件
   */
  const handleResizeStart = useCallback((side: 'right' | 'preview', e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    // Pointer Capture：后续 pointermove/pointerup 全部定向到分隔条自身。
    // 若用 document 级 mouse 监听，指针进入文件预览的 PDF iframe / 浏览器
    // webview 后事件被内部文档吞掉——松手时父页面收不到 mouseup，拖拽
    // 状态卡死，表现为"松手后鼠标滑过仍持续拖动分栏"
    const el = e.currentTarget;
    el.setPointerCapture(e.pointerId);
    // 用户主动拖动分隔条调整各栏宽度：标记为已自定义，后续文件预览不再自动调整
    userAdjustedPanelsRef.current = true;
    const startW = side === 'right' ? rightPanelWidth : previewPanelWidth;
    // 拖拽起点快照（preview 再分配需要两侧初始值）
    const startRight = rightPanelWidth;
    const startPreview = previewPanelWidth;
    // 区块/预览列最小宽度保护
    const MIN_RIGHT = MIN_RIGHT_PANEL;
    const MIN_PREVIEW = MIN_PREVIEW_PANEL;
    // 右栏整体（右栏 + 可见预览列）宽度上限：1/2 屏
    const maxTotal = Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO);
    const previewVisibleWidth = session.previewTabs.length > 0 && !previewPopOut ? previewPanelWidth : 0;
    const maxRightPanel = Math.max(MIN_RIGHT, maxTotal - previewVisibleWidth);
    dragRef.current = { side, startX: e.clientX, startW };
    const onMove = (ev: PointerEvent) => {
      if (!dragRef.current) return;
      const dx = ev.clientX - dragRef.current.startX;
      if (dragRef.current.side === 'right') {
        const newRight = dragRef.current.startW - dx;
        if (newRight < MIN_RIGHT) {
          // 区块触底：继续右拖 → 预览列同步收缩、整个右栏缩小（聊天区变宽）
          setRightPanelWidth(MIN_RIGHT);
          setPreviewPanelWidth(Math.max(MIN_PREVIEW, previewPanelWidth - (MIN_RIGHT - newRight)));
        } else {
          setRightPanelWidth(Math.min(maxRightPanel, newRight));
        }
      } else {
        if (rightPanelCollapsed) {
          // 右栏折叠时预览列紧邻聊天区：拖动分隔条直接调整预览列宽（向右拖变窄）
          setPreviewPanelWidth(Math.min(maxTotal, Math.max(MIN_PREVIEW, dragRef.current.startW - dx)));
          return;
        }
        // 预览分隔条：右栏与预览列等量再分配（总量不变）；任一侧触底后
        // 继续同向拖动 → 整个右栏联动（预览触底=缩小、区块触底=增大）
        const total = startRight + startPreview;
        const raw = startRight + dx;         // 向右拖 → 区块变宽、预览变窄
        const maxRight = total - MIN_PREVIEW; // 预览列最小保护下的区块上限
        if (raw > maxRight) {
          // 预览列触底：超出部分转为整体右栏缩小（区块收缩、预览保持最小）
          setRightPanelWidth(Math.max(MIN_RIGHT, maxRight - (raw - maxRight)));
          setPreviewPanelWidth(MIN_PREVIEW);
        } else if (raw < MIN_RIGHT) {
          // 区块触底：整体右栏增大（区块保持最小、预览继续变宽；受 1/2 屏上限
          // 与预览列最小宽度双重约束，保证触底边界处宽度连续）
          setRightPanelWidth(MIN_RIGHT);
          setPreviewPanelWidth(Math.max(MIN_PREVIEW, Math.min(total - raw, maxTotal - MIN_RIGHT)));
        } else {
          setRightPanelWidth(raw);
          setPreviewPanelWidth(total - raw);
        }
      }
    };
    const onUp = () => {
      dragRef.current = null;
      el.removeEventListener('pointermove', onMove);
      el.removeEventListener('pointerup', onUp);
      el.removeEventListener('pointercancel', onUp);
    };
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
  }, [rightPanelWidth, previewPanelWidth, rightPanelCollapsed, session.previewTabs, previewPopOut]);

  /**
   * 处理用户提交的命令（三通道有序判定）
   *
   * 通道隔离原则：
   * - B 通道（web_query）：输入框识别的精细化指令（compact/export/init/rename），
   *   走 web_query 结构化处理。阻塞会话的指令（compact）在 busy 时 toast 提示
   *   不可用；非阻塞指令不改变 busy 状态。
   * - 文本通道（submit_line）：普通文本，或未被识别的斜杠指令（A 类如 /resume /model
   *   以及已删除指令），全部当普通文本发给 LLM。
   *
   * A 类指令（new/resume/delete/model/effort/permissions/plan）已完全交由 UI 控件承载，
   * 输入框不识别，落入文本通道。
   *
   * @param line - 用户输入的命令
   * @param options.immediate - 忙碌时中断当前任务并立即发送
   */
  const handleSubmit = (line: string, options?: { immediate?: boolean }) => {
    if (!session.connected || (!line.trim() && !imageAttachments.images.length && !webElementContexts.hasContexts)) return;
    const trimmed = line.trim();

    // 通道 1：B 类斜杠指令 → web_query（精细化处理，不经过命令注册表）
    const builtin = builtinForLine(line, slashCatalog);
    if (builtin) {
      const cmdName = builtin.slice(1);
      const args = trimmed.slice(1 + cmdName.length).trim();

      // /rename（无参数）→ 弹出会话选择器
      if (cmdName === 'rename' && !args) {
        session.setInlineOptions({
          command: 'rename_select',
          title: t(lang, 'rename_select_session'),
          options: session.sessions.map(s => ({
            value: s.value,
            label: s.label,
            active: s.active,
          })),
        });
        return;
      }
      // 注：/agent 斜杠指令已移除，agent 创建/管理/模型设置由设置表单的
      // "代理"标签页承担（AgentsTab）；agent 任务摘要仍在右栏查看。
      // /goal → 走命令注册表（A 通道，不带 treat_as_text）：后端执行 /goal 命令，
      // 命令结果以 toast 呈现（创建目标的长任务入口）。
      // busy 时不可用，通过 toast 提示
      if (cmdName === 'goal') {
        if (session.busy) { showToast(t(lang, 'cmd_unavailable_busy').replace('{cmd}', '/goal'), 'info'); return; }
        // busy 只随会启动自动续跑的 /goal 进入（与后端命令语义对齐）：
        //   创建（非空且首词非子命令）与 resume 会立即续跑自主轮次 → 占用会话；
        //   空（状态查询）/ clear / pause / edit 为瞬时注册表操作 → 不进 busy，
        //   避免"闪一下"。语义锚点：illusion/commands/goal.py::goal_handler。
        const goalArgs = trimmed.slice(cmdName.length + 1).trim();
        // 首词原样比较（不 lower）：后端 goal_handler 用精确小写匹配子命令，
        // 如 "Pause" 不匹配任何子命令 → 按创建处理驱动轮次；前端判定必须
        // 与该行为一致，否则两端 busy 判定漂移
        const goalHead = goalArgs.split(/\s+/)[0] || '';
        const drivesRounds = goalArgs !== '' && !GOAL_INSTANT_SUBCOMMANDS.has(goalHead);
        // Goal 功能关闭时前端直接拦截「驱动轮次」的 /goal：不进 busy，
        // toast 提示去设置开启（瞬时子命令放行——后端 goal_handler 对
        // 关闭态统一返回禁用提示，clear/pause 等本地操作无害）
        if (drivesRounds && goalEnabled === false) {
          showToast(t(lang, 'goal_disabled_hint'), 'info');
          return;
        }
        if (drivesRounds) {
          session.setBusyTrue();
          // 立即显示“正在开始目标...”，不等后端 goal_status 事件
          session.setGoalStarting(true);
        }
        session.sendRequest({ type: 'submit_line', line: trimmed });
        return;
      }
      if (B_COMMANDS.includes(cmdName)) {
        // busy 下：阻塞指令 toast 提醒不可用；非阻塞指令放行且不改变 busy
        if (session.busy && BLOCKING_COMMANDS.has(cmdName)) {
          showToast(t(lang, 'cmd_unavailable_busy').replace('{cmd}', `/${cmdName}`), 'info');
          return;
        }
        // 非阻塞指令不置 busy；阻塞指令（空闲时）置 busy 遮挡输入
        if (!session.busy && BLOCKING_COMMANDS.has(cmdName)) session.setBusyTrue();
        session.sendRequest({
          type: 'web_query',
          command: cmdName,
          args,
          request_id: `q-${Date.now()}`,
        });
        return;
      }
    }

    // 普通消息与动态资源共用文本通道。保留原文用于显示、恢复和重生成，
    // 后端只在模型提交边界展开匹配的工作区资源。
    // 拾取附件（pill）在此提交边界序列化为 `# Web page elements:` 尾块
    // （与composer 一致），发送后清空、不跨轮次残留；斜杠指令
    // （通道 1）不携带上下文
    const contexts: readonly WebElementContextComposerAttachment[] = webElementContexts.contexts;
    const composed = buildPromptWithWebElementContexts(trimmed, contexts);
    const images = [...imageAttachments.images];
    if (contexts.length > 0) webElementContexts.clearContexts();
    if (session.busy) {
      // 任务运行中提交：默认进入待发送队列；immediate 为真时中断当前回合立即发送
      session.sendRequest({
        type: 'submit_line',
        line: composed,
        images,
        treat_as_text: true,
        delivery: options?.immediate ? 'now' : 'queue',
      });
    } else {
      session.setBusyTrue();
      session.optimisticSubmit(composed, images);
      session.sendRequest({ type: 'submit_line', line: composed, images, treat_as_text: true });
    }
    imageAttachments.consume(images.map(image => image.id));
    // 用户发送消息时清空持久化回退草稿，避免非欢迎态 rewind 残留影响后续
    setRewindDraft(null);
  };

  /**
   * 处理内联选项选择
   *
   * 当用户从内联选项列表中选择一个选项时触发。
   *
   * @param command - 命令名称
   * @param value - 选中的值
   */
  const handleInlineSelect = useCallback((command: string, value: string) => {
    // /rename 会话选择器 → 弹出文本输入模态框
    if (command === 'rename_select') {
      session.setInlineOptions(null);
      setCustomInputModal({
        prompt: t(lang, 'rename_enter_name'),
        command: 'rename',
        targetSessionId: value,
      });
      return;
    }
    // agent_branch 选择器已随 /agent 斜杠指令移除（功能由设置表单 AgentsTab 承担）
    // 内联选项：其余指令直接 apply_select_command 提交
    session.setInlineOptions(null);
    session.sendRequest({ type: 'apply_select_command', command, value });
  }, [session.sendRequest, lang]);

  /**
   * 处理内联选项关闭
   *
   * 当用户关闭内联选项列表时触发。
   */
  const handleInlineClose = useCallback(() => session.setInlineOptions(null), []);

  /**
   * 处理自定义输入提交
   *
   * 由 CustomInputModal 触发（现仅由 /rename 触发）。
   *
   * @param value - 用户输入的内容
   */
  const handleCustomSubmit = useCallback((value: string) => {
    if (customInputModal && customInputModal.command === 'rename') {
      // rename 走 web_query 通道（携带目标 session_id，路由到目标会话所在工作区）
      // 重命名是轻量元数据操作，且目标会话可能是非活跃会话；此处不调用
      // setBusyTrue——该函数固定对活跃会话置 busy，会误把活跃会话钉在运行态，
      // 而后端 web_query_result 只重置目标会话 busy，导致活跃会话永久显示运行中。
      const sid = customInputModal.targetSessionId;
      session.sendRequest({
        type: 'web_query',
        command: 'rename',
        args: sid ? `${sid} ${value}` : value,
        session_id: sid ?? undefined,
        request_id: `q-${Date.now()}`,
      });
    }
    setCustomInputModal(null);
  }, [customInputModal, session.sendRequest]);

  /**
   * 处理自定义数字输入取消
   *
   * 关闭自定义输入模态框，不做任何提交。
   */
  const handleCustomCancel = useCallback(() => {
    setCustomInputModal(null);
  }, []);

  // 删除会话弹窗状态（本地控制，数据源来自 session.sessions 主列表）
  const [deleteSelected, setDeleteSelected] = useState<Set<string>>(new Set());
  const [deleteModalOpen, setDeleteModalOpen] = useState(false);
  // 删除弹窗退出动画阶段：关闭时先播放淡出，动画结束后再真正卸载
  const [deleteModalClosing, setDeleteModalClosing] = useState(false);
  // 单个会话删除确认（侧边栏会话项操作菜单触发）：存储待删除的会话 ID，
  // 用自定义 React 模态替代原生 window.confirm——原生 confirm 在 Electron
  // 桌面壳中会阻塞渲染进程并遗留焦点异常，导致后续输入框无法聚焦
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);

  // 设置配置表单显示状态（首次登录自动弹出，或点击左栏 settings 齿轮手动打开）
  const [showSetupForm, setShowSetupForm] = useState(false);
  // 设置表单初始页（目录按钮"管理目录…"直达目录空间页）
  const [setupInitialTab, setSetupInitialTab] = useState<SetupTabKey>('settings');
  // 欢迎界面可见（无任何会话内容且非忙碌）：输入框目录按钮常显，可直接选目录新建。
  // 忙碌（首条消息生成）时不算欢迎态，输入框回到底部，避免与"思考中"指示器并存
  const welcomeVisible = session.connected && !session.busy
    && !(session.staticItems.length > 0 || !!session.assistantBuffer || !!session.streamingReasoning
      || session.pendingToolCalls.length > 0 || !!session.modal);
  // 欢迎界面隐藏右栏入口：仅当欢迎态且尚未选定工作区目录时生效——右栏模块列表
  // 与项目空间绑定刷新，未选定目录前没有归属，显示入口会造成混乱；用户在目录
  // 选择框选定目录后（新会话已绑定工作区），即可显示并展开右栏
  const hideRightPanelForWelcome = welcomeVisible && !session.activeWorkspaceCwd;
  const showRightControls = rightPanelCollapsed && !hideRightPanelForWelcome;
  // 恢复预览独立于区块栏的展开状态；与区块栏同样受欢迎态门控——未选定工作区时
  // 没有可展示的预览归属，避免空白欢迎屏上浮出孤立入口
  const showPreviewRestore = previewHidden && session.previewTabs.length > 0 && !hideRightPanelForWelcome;

  // 输入框悬浮在聊天滚动区之上（滚动条区域覆盖输入区）：测量高度供 ChatArea
  // 生成底部留白并定位回到底部按钮
  const showComposerOverlay = !welcomeVisible || !!session.restoringSessionId;
  const composerOverlayRef = useRef<HTMLDivElement>(null);
  const [composerOverlayHeight, setComposerOverlayHeight] = useState(0);
  useLayoutEffect(() => {
    const el = composerOverlayRef.current;
    if (!el) {
      setComposerOverlayHeight(0);
      return undefined;
    }
    const measure = () => setComposerOverlayHeight(el.offsetHeight);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [showComposerOverlay, session.activeSessionId]);

  // 首次登录：后端 ready 且 first_login=true 时自动弹出配置表单（仅触发一次）
  const setupShownRef = useRef(false);
  useEffect(() => {
    if (session.ready && session.firstLogin && !setupShownRef.current) {
      setupShownRef.current = true;
      setShowSetupForm(true);
    }
  }, [session.ready, session.firstLogin]);

  // 设置表单打开时确保资源快照就绪：模块管理面板的项目级分组、启停开关
  // 与子智能体目录都依赖 web_resources 绑定的工作区目录，右栏未展开过时
  // resourcesCwd 为空。缺省请求回落到活跃会话所在工作区（无会话时为默认
  // 目录 bundle），保证项目级配置在设置面板中完整可见
  useEffect(() => {
    if (showSetupForm) session.requestResources();
  }, [showSetupForm, session.requestResources]);

  /**
   * 处理设置表单中界面语言变更
   *
   * 通过 WebSocket web_set_setting 即时同步到后端运行时，后端推送
   * web_setting_changed / state_snapshot 后前端 lang 自动更新。
   */
  const handleSetUiLanguage = useCallback((uiLang: 'zh-CN' | 'en-US') => {
    session.sendRequest({ type: 'web_set_setting', setting_key: 'ui_language', setting_value: uiLang });
  }, [session.sendRequest]);

  /** 处理关闭设置表单：清除 firstLogin 态（用户可自由关闭，不再强制完成配置）+ 回读 goal 开关兜底 */
  const handleCloseSetupForm = useCallback(() => {
    setShowSetupForm(false);
    session.clearFirstLogin();
    settingsApi.get().then((s) => setGoalEnabled(s.goal?.enabled ?? true)).catch(() => undefined);
  }, [session.clearFirstLogin]);

  /**
   * Goal 功能开关（供 /goal 命令前置判断）
   *
   * 挂载时读一次设置回显；Goal 卡片切换即时回调同步（onGoalToggle），
   * 表单关闭时再回读一次兜底（覆盖卡片保存失败等本地未同步场景）。
   * null = 尚未拉取，/goal 不做前端拦截（后端 goal_handler 兜底返回禁用提示）。
   */
  const [goalEnabled, setGoalEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    settingsApi.get().then((s) => setGoalEnabled(s.goal?.enabled ?? true)).catch(() => undefined);
    // 预热设置面板数据缓存：首次打开也直接呈现完整内容（无"加载中"闪现）
    void prefetchSetupFormCache();
  }, []);
  const handleGoalToggle = useCallback((enabled: boolean) => {
    setGoalEnabled(enabled);
  }, []);

  /** 处理停止当前任务（stopping 状态由 hook 管理：line_complete 清除 + 超时兜底） */
  const handleStop = useCallback(() => {
    session.sendStop();
  }, [session.sendStop]);

  /** 终止单个后台任务（主对话与其他后台任务不受影响） */
  const handleStopAgentTask = useCallback((taskId: string) => {
    setStoppingTaskIds((ids) => (ids.includes(taskId) ? ids : [...ids, taskId]));
    session.stopAgentTask(taskId);
    window.setTimeout(() => setStoppingTaskIds((ids) => ids.filter((id) => id !== taskId)), 10000);
  }, [session.stopAgentTask]);

  /**
   * 处理回退到指定轮次
   *
   * 由 ChatArea 中 user 消息的撤销按钮触发，弹出模式选择弹窗。
   *
   * @param turnsToRewind - 需要回退的轮次数
   */
  const handleRewindToTurn = useCallback((turnsToRewind: number) => {
    setRewindConfirm({ turns: turnsToRewind });
  }, []);

  /**
   * 确认回退 —— 根据用户选择的模式执行 /rewind N mode
   *
   * 通过 submit_line 通道（treat_as_text 缺省=false）直接走命令注册表，
   * 绕过 web_query 的多步弹窗流程。
   *
   * @param mode - 回退模式：code / conversation / both
   */
  const handleConfirmRewind = useCallback((mode: string) => {
    const turns = rewindConfirm?.turns ?? 1;
    setRewindConfirm(null);
    session.setBusyTrue();
    session.sendRequest({ type: 'submit_line', line: `/rewind ${turns} ${mode}` });
  }, [rewindConfirm, session]);

  /**
   * 处理重新生成
   *
   * 找到最后一条 user 消息文本，先 /rewind 1 both 回退一轮，
   * rewind 完成后（busy→false）自动重发 user 消息。
   * pendingRegenerateRef 未消费时忽略重复触发，避免 rewind 期间
   * 多次排队导致回退多轮或重发竞态。
   */
  const handleRegenerate = useCallback(() => {
    if (pendingRegenerateRef.current) return;
    const lastUserMsg = [...session.staticItems].reverse().find((i) => i.role === 'user' && !i.is_command);
    if (!lastUserMsg) return;
    pendingRegenerateRef.current = { text: lastUserMsg.text, images: lastUserMsg.images ?? [] };
    session.setBusyTrue();
    session.sendRequest({ type: 'submit_line', line: '/rewind 1 both' });
  }, [session]);

  // 监听 busy 状态变化：rewind 完成后自动重发 user 消息（重新生成）
  useEffect(() => {
    if (prevBusyRef.current && !session.busy && pendingRegenerateRef.current) {
      const submission = pendingRegenerateRef.current;
      pendingRegenerateRef.current = null;
      session.setBusyTrue();
      session.optimisticSubmit(submission.text, submission.images);
      session.sendRequest({ type: 'submit_line', line: submission.text, images: submission.images, treat_as_text: true });
      imageAttachments.replace([]);
      webElementContexts.clearContexts();
      setRewindDraft(null);
      promptInputRef.current?.setDraft('');
    }
    prevBusyRef.current = session.busy;
  }, [session.busy, session]);

  /** 处理新建会话：直接新建（当前活跃目录）；cwd 指定时在该目录新建。
   *  目录选择由欢迎界面常显的输入框目录按钮承担，不再弹出选择弹窗 */
  const handleNewSession = (cwd?: string) => {
    setRewindDraft(null); // 新建会话清空持久化回退草稿
    setActiveMenu(null); // 切换会话收起所有下拉，避免残留展开态
    session.newSession(cwd);
  };

  /**
   * 切换右栏折叠/展开：展开时按需请求资源快照（缺省 = 活跃会话所在工作区）。
   *
   *  仅当切换时已有文件预览（用户正在覆盖自动布局）才标记为已自定义，后续文件预览不再
   *  自动重置该栏与预览列宽度；仅点开区块栏浏览文件（尚无预览）不标记，保证首次点选
   *  文件后仍自动折叠区块栏并让预览列占满最大宽度。
   *  展开时若已有文件预览，收紧预览列宽度，使「区块栏 + 预览列」总量不超出 1/2 屏上限
   *  （避免在已有最大宽度预览列上继续叠加导致超限）。
   *  收起（隐藏）区块栏时，若两栏之和已到达最大宽度，则预览列自动占满最大宽度（按需接管
   *  释放的空间）；反之保持原预览宽度。关闭文件预览不受影响，保持正常逻辑。
   *
   * @param next - 目标状态；expanded 时按需拉取资源与任务快照
   */
  const changeRightPanel = useCallback((next: RightPanelState) => {
    const willExpand = next !== 'collapsed';
    const previewActive = session.previewTabs.length > 0 && !previewPopOut;
    // 仅当切换时已有文件预览（用户在覆盖自动布局）才标记为已自定义，避免首次点选文件前的
    // 普通展开被误判为用户自定义设置、从而跳过首次预览的自动折叠与满宽
    if (previewActive) userAdjustedPanelsRef.current = true;
    if (willExpand) {
      session.requestResources();
      session.requestAgentTasks();
      // 展开区块栏时若已有文件预览，收紧预览列以便容纳区块栏，总量不超 1/2 屏上限
      if (previewActive) {
        const maxTotal = Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO);
        setPreviewPanelWidth(Math.max(MIN_PREVIEW_PANEL, Math.min(previewPanelWidth, maxTotal - MIN_RIGHT_PANEL)));
      }
    } else if (previewActive) {
      // 收起（隐藏）区块栏时：若两栏之和已达到最大宽度，预览列自动占满最大宽度；
      // 反之（未达最大宽度）保持原预览宽度
      const maxTotal = Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO);
      if (rightPanelWidth + previewPanelWidth >= maxTotal) {
        setPreviewPanelWidth(maxTotal);
      }
    }
    setRightPanelState(next);
  }, [session.requestResources, session.requestAgentTasks, session.previewTabs, previewPopOut, previewPanelWidth, rightPanelWidth]);

  /** 收起右栏：先播放缩小动画，结束后真正折叠并浮出窄条 */
  const handleCollapseRightPanel = useCallback(() => {
    if (rightPanelClosingRef.current) return;
    rightPanelClosingRef.current = true;
    setRightPanelClosing(true);
    panelCloseTimerRef.current = window.setTimeout(() => {
      panelCloseTimerRef.current = null;
      rightPanelClosingRef.current = false;
      setRightPanelClosing(false);
      changeRightPanel('collapsed');
    }, rightPanelTransitionDelay());
  }, [changeRightPanel]);

  /** 展开右栏：窄条先播放缩小动画，结束后展开并以放大动画出现 */
  const handleExpandRightPanel = useCallback(() => {
    if (dockClosingRef.current) return;
    dockClosingRef.current = true;
    setDockClosing(true);
    dockCloseTimerRef.current = window.setTimeout(() => {
      dockCloseTimerRef.current = null;
      dockClosingRef.current = false;
      setDockClosing(false);
      changeRightPanel('expanded');
    }, rightPanelTransitionDelay());
  }, [changeRightPanel]);

  // 其他路径直接切换右栏状态时（会话切换 / 预览最大化）取消进行中的过渡计时
  useEffect(() => {
    if (!rightPanelCollapsed) return;
    if (panelCloseTimerRef.current !== null) {
      window.clearTimeout(panelCloseTimerRef.current);
      panelCloseTimerRef.current = null;
    }
    rightPanelClosingRef.current = false;
    setRightPanelClosing(false);
  }, [rightPanelCollapsed]);
  useEffect(() => {
    if (rightPanelCollapsed) return;
    if (dockCloseTimerRef.current !== null) {
      window.clearTimeout(dockCloseTimerRef.current);
      dockCloseTimerRef.current = null;
    }
    dockClosingRef.current = false;
    setDockClosing(false);
  }, [rightPanelCollapsed]);
  // 会话切换 / 欢迎屏隐藏窄条或进入恢复态时取消进行中的过渡：
  // 窄条展开不改变 rightPanelCollapsed（仍为 collapsed），仅靠上述 effect 不会重跑，
  // 否则迟到回调会在新会话里意外展开右栏
  useEffect(() => {
    if (panelCloseTimerRef.current !== null) {
      window.clearTimeout(panelCloseTimerRef.current);
      panelCloseTimerRef.current = null;
    }
    rightPanelClosingRef.current = false;
    setRightPanelClosing(false);
    if (dockCloseTimerRef.current !== null) {
      window.clearTimeout(dockCloseTimerRef.current);
      dockCloseTimerRef.current = null;
    }
    dockClosingRef.current = false;
    setDockClosing(false);
  }, [session.activeSessionId, hideRightPanelForWelcome, session.restoringSessionId]);
  useEffect(() => () => {
    if (panelCloseTimerRef.current !== null) window.clearTimeout(panelCloseTimerRef.current);
    if (dockCloseTimerRef.current !== null) window.clearTimeout(dockCloseTimerRef.current);
  }, []);

  /**
   * 在右栏文件预览打开计划文件（计划审批卡片"打开"按钮）
   *
   * 展开右栏并打开计划文件预览：先取消进行中的收起过渡，并置位"用户已手动
   * 调整右栏"标记，避免新预览 tab 触发的自动最大化把刚展开的右栏再次折叠。
   */
  const handleOpenPlanPreview = useCallback((plan: string, planPath?: string) => {
    if (panelCloseTimerRef.current !== null) {
      window.clearTimeout(panelCloseTimerRef.current);
      panelCloseTimerRef.current = null;
    }
    rightPanelClosingRef.current = false;
    setRightPanelClosing(false);
    userAdjustedPanelsRef.current = true;
    setPreviewHidden(false);
    setPreviewPopOut(false);
    changeRightPanel('expanded');
    session.openPlanPreview(plan, planPath);
  }, [changeRightPanel, session.openPlanPreview]);

  // 右栏数据源回调：useCallback 稳定引用，避免内联箭头导致
  // FileTreeSection / GitSection 的自动拉取 effect 每帧重跑（无效抖动）
  const handleRequestFileTree = useCallback((path?: string, force?: boolean) => {
    session.requestFileTree(path, force);
  }, [session.requestFileTree]);
  const handleRequestGitStatus = useCallback(() => {
    session.requestGitStatus();
  }, [session.requestGitStatus]);
  const handleRefreshResources = useCallback(() => {
    session.requestResources();
  }, [session.requestResources]);
  const handleRequestSessionFiles = useCallback(() => {
    session.requestSessionFiles();
  }, [session.requestSessionFiles]);
  /** 右栏资源行点击：在预览列打开资源定义文件（技能/插件/规则/MCP 配置）。
   *  预览列被用户收起（最小化）时先恢复显示，避免点击后静默无响应 */
  const handleOpenResourceFile = useCallback((path: string) => {
    setPreviewHidden(false);
    session.openFilePreview(path);
  }, [session.openFilePreview]);
  /** 右栏目录树点击：打开内容预览（预览列收起时先恢复） */
  const handleOpenFile = useCallback((path: string) => {
    setPreviewHidden(false);
    session.openFilePreview(path);
  }, [session.openFilePreview]);
  /** 右栏 Git 变更点击：打开 diff 预览（预览列收起时先恢复） */
  const handleOpenFileDiff = useCallback((path: string) => {
    setPreviewHidden(false);
    session.openFileDiff(path);
  }, [session.openFileDiff]);
  /** 右栏会话文件点击：打开内容预览（预览列收起时先恢复） */
  const handleOpenSessionFileContent = useCallback((path: string) => {
    setPreviewHidden(false);
    session.openSessionFile(path);
  }, [session.openSessionFile]);
  // 单轮变更条点击文件：稳定包装（内联箭头函数会让 memo(TurnView) 全量失效）。
  // Git 内文件开 diff 变更视图；deleted/工作区外/非 Git 降级内容预览
  const handleOpenSessionFile = useCallback((path: string, kind: 'content' | 'diff') => {
    setPreviewHidden(false);
    if (kind === 'diff') session.openFileDiff(path);
    else session.openSessionFile(path);
  }, [session.openFileDiff, session.openSessionFile]);

  // 执行详情入口：稳定回调，避免聊天工具卡每次渲染都让 memo 失效
  const handleOpenExecution = useCallback((toolUseId: string, title: string, toolName?: string) => {
    setPreviewHidden(false);
    // 合成 Tab 的 payload 恒为 null，弹窗模式看不到内容——先退出放大
    setPreviewPopOut(false);
    session.openExecutionTab(toolUseId, title, toolName);
  }, [session.openExecutionTab]);

  /** Markdown 链接动作：本地文件在预览列打开，外部链接在内置浏览器打开 */
  const markdownLinkActions = useMemo(() => ({
    openFile: (path: string) => {
      setPreviewHidden(false);
      // 弹窗查看态下点击文件链接：关闭弹窗，让新标签页回到停靠列可见
      setPreviewPopOut(false);
      session.openFilePreview(path);
    },
    openExternal: (url: string) => {
      expandForBrowser({ activateNewestBrowserTab: true });
      session.sendRequest({ type: 'web_browser_tabs', browser_action: 'new', url });
    },
  }), [expandForBrowser, session.openFilePreview, session.sendRequest]);

  /**
   * 在预览列查看任务，区块栏与后台运行浮层共用同一条路径。
   *
   * @param task - 当前会话中用户点击的智能体或命令任务
   */
  const handleViewAgentTask = (task: AgentTaskItem) => {
    if (task.type === 'agent' && task.tool_use_id) {
      handleOpenExecution(task.tool_use_id, task.title, 'agent');
      return;
    }
    setPreviewHidden(false);
    setPreviewPopOut(false);
    // 命令和没有过程 ID 的活跃任务可读取当前输出；历史智能体沿用摘要视图。
    if (task.type === 'task' || task.can_stop) session.openTaskOutput(task.id, task.title);
    else session.viewAgentSummary(task.id, t(lang, 'agent_summary'));
  };
  const agentTaskProps = {
    agentTasks: session.agentTasks,
    onRequestAgentTasks: session.requestAgentTasks,
    onViewAgentTask: handleViewAgentTask,
    onStopAgentTask: handleStopAgentTask,
    stoppingTaskIds,
  };

  // 分叉会话（聊天气泡底部 fork 按钮触发）：保留前 N 轮复制为新会话，
  // 后端完成后经 web_restore_completed 自动切换视图
  const handleForkTurn = useCallback((turnsToKeep: number) => {
    session.forkSession(turnsToKeep);
  }, [session.forkSession]);

  // 文件/diff/浏览器预览出现时自动调整布局：折叠区块栏，让预览列占满最大
  // 宽度（1/2 屏）。以 tab 键（kind|path）首次出现为触发（打开新文件/切视图
  // 再次调整），载荷刷新（加载中→内容）不重复调整。若用户已手动点开区块栏
  // 或调整过各栏宽度（userAdjustedPanelsRef），不再自动折叠区块栏或调整
  // 预览列宽度，尊重用户自定义设置。进入浏览器与点击文件同样最大化。
  useEffect(() => {
    if (previewPopOut) return;
    // 用户已手动调整过右栏：不重置其折叠状态与预览列宽度
    if (userAdjustedPanelsRef.current) return;
    const tabs = session.previewTabs;
    if (tabs.length === 0) return;
    const seen = autoWidenKeysRef.current;
    // 浏览器标签页与文件一致：首次出现即折叠区块栏 + 预览列满宽（最大化）
    const newKey = tabs.map((tb) => tb.key).find((k) => !seen.has(k));
    if (!newKey) return;
    seen.add(newKey);
    maximizePreview();
  }, [session.previewTabs, previewPopOut, maximizePreview]);

  // 硬约束：区块栏与预览列同时可见时，两者总量不超 1/2 屏上限。
  // 用户拖宽区块栏或调整宽度后触发，仅收紧预览列以保证不越界，不改其余用户设置
  useEffect(() => {
    if (session.previewTabs.length === 0 || previewPopOut || rightPanelCollapsed) return;
    const maxTotal = Math.floor(window.innerWidth * MAX_RIGHT_STACK_RATIO);
    if (rightPanelWidth + previewPanelWidth > maxTotal) {
      setPreviewPanelWidth(Math.max(MIN_PREVIEW_PANEL, maxTotal - rightPanelWidth));
    }
  }, [session.previewTabs, previewPopOut, rightPanelCollapsed, rightPanelWidth, previewPanelWidth]);

  // 切换会话 / 切换目录时重置右栏 UI：折叠右栏、关闭全部预览标签页（tab 随会话
  // 隔离，避免残留上一会话/目录的文件预览）；清空预览扩宽的防重入标记并复位"用户手动调整"
  // 标记（新工作区/新会话视为新上下文，恢复首次预览的自动折叠 + 满宽）。
  // 数据清理由 hook 内部的活跃会话切换 effect 承担（跨目录全量清空、同目录
  // 仅清会话隔离数据），并统一触发 refreshRightPanel 重拉。
  useEffect(() => {
    if (!session.activeSessionId) return; // 尚未建立会话时不处理
    // 仅在会话真正切换时重置：浏览器/文件预览 tab 与右栏状态跨渲染保持，
    // 非切换触发的重置会让面板"展开又折叠"（闪烁根因）
    if (prevActiveSessionRef.current === session.activeSessionId) return;
    prevActiveSessionRef.current = session.activeSessionId;
    if (browserPaneOpen) return; // 浏览器面板锁存期间不重置布局
    setPreviewHidden(false);
    setRightPanelState('collapsed');
    setPreviewPopOut(false);
    autoWidenKeysRef.current = new Set();
    userAdjustedPanelsRef.current = false;
    session.closeFilePreview();
  }, [session.activeSessionId, session.closeFilePreview, browserPaneOpen]);

  /**
   * 处理选择会话（A 通道，零 suppress）
   *
   * 点击会话项 → 发送 web_restore_session（携带所属目录，跨工作区路由），
   * 前端立即进入 restoring 态显示加载动画，收到 web_restore_completed 后
   * 清除动画并替换转录。不再有 /resume 弹框副作用。
   *
   * @param id - 会话 ID
   * @param cwd - 会话所属工作区目录（可选，恢复请求路由依据）
   */
  const handleSelectSession = useCallback((id: string, cwd?: string) => {
    // 视图已就绪的会话纯本地切换（瞬时，无加载态）；未恢复的会话由
    // hook 自动发送 web_restore_session 并显示加载动画
    setRewindDraft(null); // 切换会话清空持久化回退草稿
    setActiveMenu(null); // 切换会话收起所有下拉，避免残留展开态
    session.activateSession(id, cwd);
  }, [session.activateSession]);

  /** 处理列出会话（A 通道，后端推送 web_sessions） */
  const handleListSessions = useCallback(() => {
    session.sendRequest({ type: 'web_request_sessions' });
  }, [session.sendRequest]);

  /** 处理删除会话：打开删除弹窗（数据源来自 session.sessions 主列表） */
  const handleDeleteSessions = useCallback(() => {
    setDeleteSelected(new Set());
    setDeleteModalClosing(false);
    setDeleteModalOpen(true);
  }, []);

  /**
   * 处理重命名单个会话（侧边栏会话项操作菜单触发）
   *
   * 直接打开文本输入模态框（复用 /rename 通道），携带目标会话 ID，
   * 提交后由 handleCustomSubmit 的 rename 分支发送 web_query。
   *
   * @param sid - 会话 ID
   */
  const handleRenameSession = useCallback((sid: string) => {
    setActiveMenu(null); // 收起输入框/工具栏下拉，避免遮挡
    setCustomInputModal({
      prompt: t(lang, 'rename_enter_name'),
      command: 'rename',
      targetSessionId: sid,
    });
  }, [lang]);

  /**
   * 处理删除单个会话（侧边栏会话项操作菜单触发）
   *
   * 打开自定义确认模态；确认后直接删除目标会话。若删除的是当前会话，
   * 后端原子化新建空会话，与删除弹窗的批量删除路径保持一致。
   * 注意：这里必须用 React 模态而非原生 window.confirm——原生 confirm
   * 在 Electron 桌面壳中会阻塞渲染进程，关闭后遗留焦点异常，导致
   * 跳转欢迎界面后输入框无法聚焦输入（最小化/最大化才恢复）。
   *
   * @param sid - 会话 ID
   */
  const handleDeleteOneSession = useCallback((sid: string) => {
    setDeleteConfirm(sid);
  }, []);

  /** 确认删除单个会话（自定义确认模态的确定按钮） */
  const handleConfirmDeleteOne = useCallback(() => {
    if (!deleteConfirm) return;
    setDeleteConfirm(null);
    // 运行中的会话后端会跳过删除（保持任务进行），若本地先行移除会导致
    // 会话"短暂消失又出现"，用户误以为删除失败——此处直接提示并中止
    if (session.sessions.some((s) => s.value === deleteConfirm && s.busy)) {
      showToast(t(lang, 'delete_session_busy'), 'info');
      return;
    }
    setRewindDraft(null); // 删除会话（可能新建空会话）清空持久化回退草稿
    session.deleteSessions([deleteConfirm]);
  }, [deleteConfirm, session.sessions, session.deleteSessions, showToast, lang]);

  /** 取消删除单个会话（自定义确认模态的取消/遮罩点击） */
  const handleCancelDeleteOne = useCallback(() => {
    setDeleteConfirm(null);
  }, []);

  // 删除确认模态键盘支持：Escape 取消（对齐 CustomInputModal 的键盘交互）
  useEffect(() => {
    if (!deleteConfirm) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') handleCancelDeleteOne();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [deleteConfirm, handleCancelDeleteOne]);

  // 弹窗打开时把焦点移到"取消"按钮：无 autoFocus 时焦点可能停留在
  // 输入框，弹窗后的 Enter 会发出消息而非操作弹窗；落在取消上时
  // Enter/Escape 均为安全动作
  const deleteCancelRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (deleteConfirm) deleteCancelRef.current?.focus();
  }, [deleteConfirm]);

  /** 触发删除弹窗退出动画（真正卸载由 handleDeleteModalAnimationEnd 完成） */
  const requestDeleteModalClose = useCallback(() => {
    setDeleteModalClosing(true);
  }, []);

  /** 退出动画结束：真正卸载弹窗并清空选中状态（仅响应弹窗自身动画） */
  const handleDeleteModalAnimationEnd = useCallback((e: React.AnimationEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget) return; // 忽略子元素冒泡的动画事件
    if (!deleteModalClosing) return;
    setDeleteModalOpen(false);
    setDeleteModalClosing(false);
    setDeleteSelected(new Set());
  }, [deleteModalClosing]);

  /**
   * 处理确认删除
   *
   * 删除所有选中的会话。删除全部时限定在当前活跃工作区目录
   * （多目录空间下互不影响）。
   */
  const handleConfirmDelete = useCallback(() => {
    const ids = Array.from(deleteSelected);
    if (ids.length > 0) {
      // 直接发送删除请求；若包含当前会话，后端会原子化地新建空会话，
      // 避免前端"先删后建"两阶段逻辑的竞态。
      setRewindDraft(null); // 删除会话（可能新建空会话）清空持久化回退草稿
      session.deleteSessions(ids);
    }
    requestDeleteModalClose();
  }, [deleteSelected, session.deleteSessions, requestDeleteModalClose]);

  /**
   * 处理关闭删除模态框
   *
   * 触发退出动画后关闭删除会话弹窗并清除选中状态。
   */
  const handleCloseDeleteModal = useCallback(() => {
    requestDeleteModalClose();
  }, [requestDeleteModalClose]);

  /**
   * 切换删除项选中状态
   *
   * @param v - 会话 ID
   */
  const toggleDeleteItem = useCallback((v: string) => {
    setDeleteSelected((prev) => { const n = new Set(prev); n.has(v) ? n.delete(v) : n.add(v); return n; });
  }, []);

  /** 待删除的普通会话列表（来自主会话列表 session.sessions） */
  const regularSessions = session.sessions;
  /** 总是提供"删除全部"入口 */
  const hasAllOption = session.sessions.length > 0;

  /** 目录 basename（删除弹窗分组显示用，与 Sidebar 分组一致） */
  const deleteGroupName = (path: string): string => {
    const parts = (path || '').split(/[\\/]/).filter(Boolean);
    return parts[parts.length - 1] || path || t(lang, 'workspace_unknown');
  };

  /** 删除弹窗按目录分组（保持会话列表顺序，同目录会话归组） */
  const deleteGroups = useMemo(() => {
    const byCwd = new Map<string, typeof regularSessions>();
    for (const s of regularSessions) {
      const key = s.cwd || '';
      const bucket = byCwd.get(key);
      if (bucket) bucket.push(s);
      else byCwd.set(key, [s]);
    }
    return Array.from(byCwd.entries()).map(([cwd, items]) => ({
      cwd,
      name: deleteGroupName(cwd),
      sessions: items,
    }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [regularSessions, lang]);

  /** 整组删除：删除该目录下的全部会话 */
  const handleDeleteGroup = useCallback((group: { name: string; sessions: { value: string }[] }) => {
    if (!window.confirm(t(lang, 'delete_group_confirm')
      .replace('{name}', group.name)
      .replace('{count}', String(group.sessions.length)))) {
      return;
    }
    setRewindDraft(null); // 整组删除（可能删除当前会话并新建空会话）清空持久化回退草稿
    session.deleteSessions(group.sessions.map((s) => s.value));
    requestDeleteModalClose();
  }, [session.deleteSessions, lang, requestDeleteModalClose]);

  /**
   * 处理权限响应
   *
   * @param requestId - 请求 ID
   * @param allowed - 是否允许
   * @param sessionAllow - 是否允许本会话内（不持久化）
   * @param toolName - 工具名称
   */
  const handlePermissionResponse = (requestId: string, allowed: boolean, sessionAllow: boolean, toolName: string) => {
    session.sendRequest({ type: 'permission_response', request_id: requestId, allowed, session_allow: sessionAllow, tool_name: toolName });
    session.clearModal();
  };

  /**
   * 处理问答响应
   *
   * @param requestId - 请求 ID
   * @param answer - 用户回答
   */
  const handleQuestionResponse = (requestId: string, answer: string) => {
    session.sendRequest({ type: 'question_response', request_id: requestId, answer });
    session.clearModal();
  };

  /**
   * 当前激活预览标签页是否有 Git 变更（决定是否显示"Diff"切换按钮）
   *
   * - Git 快照未加载 / 无激活 tab：返回 null（未知，默认显示以保留既有行为）
   * - 非 Git 仓库：返回 false（无 diff 可看，隐藏 Diff 按钮）
   * - 文件出现在变更列表（含未跟踪）中：返回 true
   * - 其余（已跟踪但无变更）：返回 false，隐藏 Diff 按钮，避免展示空的 diff
   */
  const previewHasDiff = useMemo(() => {
    const git = session.gitStatus;
    const previewPath = session.activePreviewTab?.path;
    if (!git || !previewPath) return null;
    if (!git.is_repo) return false;
    // 预览 path 可能为绝对路径原串（单轮变更条统一下发），gitStatus.files
    // 为工作区内 posix 相对路径：规范化分隔符并剥离工作区前缀后再比较
    const p = previewPath.replace(/\\/g, '/');
    const cwd = (session.activeWorkspaceCwd || session.resourcesCwd || '')
      .replace(/\\/g, '/').replace(/\/+$/, '');
    const rel = cwd && p.toLowerCase().startsWith(`${cwd.toLowerCase()}/`)
      ? p.slice(cwd.length + 1)
      : p;
    // 已知限制：rel 剩余部分大小写敏感；工作区为仓库子目录时 porcelain
    // 路径（仓库根相对）多一层前缀仍不匹配 → 仅丢失 Diff 入口（降级内容
    // 视图可接受），不影响数据正确性
    return (git.files ?? []).some((f) => f.path === rel);
  }, [session.gitStatus, session.activePreviewTab, session.activeWorkspaceCwd, session.resourcesCwd]);

  /**
   * 预览头部根目录标识（如 "illusion-agent/"）
   *
   * 根目录文件（相对路径无目录前缀）的头部只显示文件名，与带目录的
   * 文件风格不统一；用工作区目录名补全路径展示。合成 tab（智能体摘要）
   * 不补。取活跃会话工作区目录的末段目录名。
   */
  const previewRootLabel = useMemo(() => {
    const cwd = session.activeWorkspaceCwd || session.resourcesCwd;
    if (!cwd) return null;
    const name = cwd.replace(/\\/g, '/').split('/').filter(Boolean).pop();
    return name ? `${name}/` : null;
  }, [session.activeWorkspaceCwd, session.resourcesCwd]);

  /** 工具行目录选择数据（欢迎态显示：宽屏独立按钮 / 窄态并入合并浮层） */
  const toolbarWorkspace = useMemo<WorkspacePickerData>(() => ({
    connected: session.connected,
    activeCwd: session.activeWorkspaceCwd,
    workspaces: session.workspaces,
    onPick: (cwd) => handleNewSession(cwd),
    onAdd: (path) => session.addWorkspace(path),
    onManage: () => { setSetupInitialTab('workspaces'); setShowSetupForm(true); },
  }), [session.connected, session.activeWorkspaceCwd, session.workspaces, session.addWorkspace, handleNewSession]);

  /** 输入框 + 工具栏合并为单卡片（欢迎态注入标题下方，非欢迎态置于底部） */
  const composer = (
    <div className="pointer-events-auto glass-surface rounded-3xl focus-within:shadow-glow">
      <PromptInput ref={promptInputRef} lang={lang} status={session.status} busy={session.busy} connected={session.connected}
        images={imageAttachments.images} imagesReading={imageAttachments.reading} imageError={imageAttachments.error}
        onImageFiles={imageAttachments.addFiles} onRemoveImage={imageAttachments.remove}
        onSubmit={handleSubmit} onStop={handleStop} stopping={session.stopping}
        inlineOptions={session.inlineOptions} onInlineSelect={handleInlineSelect} onInlineClose={handleInlineClose}
        activeCwd={session.activeWorkspaceCwd}
        welcomeVisible={welcomeVisible}
        initialDraft={rewindDraft ?? undefined}
        onConsumeInitialDraft={() => setRewindDraft(null)}
        subscribeFileMentions={session.subscribeFileMentions}
        onRequestFileMentions={session.requestFileMentions}
        activeMenu={activeMenu} onMenuOpen={setActiveMenu}
        webElementContexts={webElementContexts.contexts}
        onRemoveWebElementContext={webElementContexts.removeContext}
        onClearWebElementContexts={webElementContexts.clearContexts}>
        <Toolbar lang={lang} status={session.status}
          modelOptions={session.modelOptions}
          onSetSetting={(key, value) => {
            if (key === 'model') session.setModelSwitching(true);
            session.sendRequest({ type: 'web_set_setting', setting_key: key, setting_value: value });
          }}
          onRequestModels={() => session.sendRequest({ type: 'web_request_models' })}
          modelSwitching={session.modelSwitching}
          workspace={toolbarWorkspace}
          showWorkspace={welcomeVisible}
          activeMenu={activeMenu} onMenuOpen={setActiveMenu} />
      </PromptInput>
    </div>
  );

  return (
    <MediaResolveContext.Provider value={session.readMedia}>
    <MarkdownLinkContext.Provider value={markdownLinkActions}>
    <SlashCatalogContext.Provider value={slashCatalog}>
    <div className="flex flex-col h-screen">
      {/* 桌面壳自定义顶部栏：与主内容同门控——遮罩期不渲染，避免品牌图标/字体
          浮在遮罩层上方（浏览器端 TitleBar 本身返回 null） */}
      {revealReady && !session.bootstrapping && <TitleBar lang={lang} />}
      {/* 首帧引导（bootstrapping）未结束 / 遮罩未褪去（revealReady）期间
          不渲染主界面，只保留全屏遮罩覆盖，避免"主界面先露出、遮罩后淡入"
          的翻转闪烁；首个会话内容呈现完成后一次性渲染主界面。 */}
      {revealReady && !session.bootstrapping && (
      <div className="flex flex-1 min-h-0">
      <Sidebar lang={lang} connected={session.connected} sessions={session.sessions}
        workspaces={session.workspaces} activeWorkspaceCwd={session.activeWorkspaceCwd}
        onNewSession={handleNewSession} onSelectSession={handleSelectSession}
        onListSessions={handleListSessions}
        onDeleteSessions={handleDeleteSessions}
        onRenameSession={handleRenameSession}
        onDeleteSession={handleDeleteOneSession}
        collapsed={sidebarCollapsed} onToggle={() => setSidebarCollapsed(!sidebarCollapsed)}
        width={sidebarWidth} restoringSessionId={session.restoringSessionId}
        onOpenSettings={() => { setSetupInitialTab('settings'); setShowSetupForm(true); }}
        onSetLanguage={handleSetUiLanguage} />
      <div className="flex flex-col flex-1 min-w-0 min-h-0 relative">
        <ChatArea lang={lang} staticItems={session.staticItems} assistantBuffer={session.assistantBuffer}
          liveTurnStartIndex={session.liveTurnStartIndex}
          streamingReasoning={session.streamingReasoning} pendingToolCalls={session.pendingToolCalls}
          reasoningStreaming={session.reasoningStreaming}
          busy={session.busy} goalVerifying={session.goalVerifying} goalStarting={session.goalStarting}
          retryStatus={session.retryStatus} compactionMessage={session.compactionMessage}
          bgAgentLabel={session.bgAgentLabel}
          terminatedTurns={session.terminatedTurns} connected={session.connected}
          modal={session.modal} onPermissionResponse={handlePermissionResponse}
          onQuestionResponse={handleQuestionResponse}
          onOpenPlanPreview={handleOpenPlanPreview}
          bottomInset={composerOverlayHeight}
          restoringSessionId={session.restoringSessionId ?? (session.awaitingNewSession ? '__pending_new__' : null)}
          onRewindToTurn={handleRewindToTurn} onRegenerate={handleRegenerate}
          onForkTurn={handleForkTurn}
          turnOutline={session.turnOutline} firstLoadedTurn={session.firstLoadedTurn}
          loadingHistory={session.loadingHistory} onRequestHistory={session.requestHistory}
          transcriptReplaceTick={session.transcriptReplaceTick}
          onOpenSessionFile={handleOpenSessionFile}
          onOpenExecution={handleOpenExecution}>
          {/* 欢迎态：输入框 + 工具栏注入到标题/副标题下方（ChatArea 内渲染） */}
          {welcomeVisible && composer}
        </ChatArea>
        {/* 非欢迎态或会话恢复中：输入框 + 工具栏悬浮在聊天滚动区底部；宽度比主聊天区
            每边宽 17px（--composer-card-max-width）。恢复中 ChatArea 提前返回加载卡不渲染
            欢迎态 composer，故不会重复渲染。GoalBar 停靠在输入框卡片上方。
            遮挡层铺满输入区（右侧留出滚动条槽），消息在输入区上方裁切，滚动条贯穿整列 */}
        {showComposerOverlay && (
          <div
            ref={composerOverlayRef}
            className="absolute inset-x-0 bottom-0 z-20 pointer-events-none"
          >
            <div
              aria-hidden="true"
              className="absolute inset-y-0 left-0 right-[16px] sm:right-[14px] bg-[var(--body-bg)] pointer-events-auto"
            />
            <div className="relative mx-auto max-w-[var(--composer-card-max-width)] w-full min-w-0 px-6 md:px-10 lg:px-16 pt-0 pb-4 flex flex-col gap-1.5 pointer-events-none">
              <GoalBar lang={lang}
                goal={(session.status?.goal as GoalStatus | null | undefined) ?? null}
                actionError={session.goalActionError}
                onEdit={(objective) => session.sendGoalAction('edit', objective)}
                onPause={() => session.sendGoalAction('pause')}
                onResume={() => session.sendGoalAction('resume')}
                onClear={() => session.sendGoalAction('clear')}
                onDismissError={session.clearGoalActionError} />
              <QueuePanel lang={lang}
                items={session.queue}
                onSendNow={(id) => session.sendQueueAction('send_now', id)}
                onRemove={(id) => session.sendQueueAction('remove', id)} />
              {composer}
            </div>
          </div>
        )}
        {/* 区块栏折叠后浮出窄条按钮组：顶部与右栏高度对齐，右移让出滚动条与间隙 */}
        {!session.restoringSessionId && (showRightControls || showPreviewRestore) && (
          <div className="absolute top-3 right-6 z-20 select-none">
            <div className={`panel-dock ${dockClosing ? 'dock-zoom-out pointer-events-none' : 'dock-zoom-in'}`}>
              {showRightControls ? (
                <RightPanelControls
                  sessionId={session.activeSessionId}
                  lang={lang}
                  {...agentTaskProps}
                  todoItems={session.todoItems}
                  onExpand={handleExpandRightPanel}
                  showPreviewRestore={showPreviewRestore}
                  onRestorePreview={() => setPreviewHidden(false)}
                />
              ) : showPreviewRestore && (
                /* 区块栏已展开时窄条不渲染，单独保留预览恢复入口 */
                <button onClick={() => setPreviewHidden(false)}
                  title={t(lang, 'preview_restore')} aria-label={t(lang, 'preview_restore')}
                  className="w-8 h-8 flex items-center justify-center rounded-lg text-content-secondary hover:bg-surface-hover hover:text-primary transition-colors cursor-pointer">
                  <MaximizeIcon className="w-[15px] h-[15px]" />
                </button>
              )}
            </div>
          </div>
        )}
      </div>
      {!rightPanelCollapsed && !hideRightPanelForWelcome && (
      <div className={`relative shrink-0 ${rightPanelClosing ? 'panel-zoom-out pointer-events-none' : 'panel-zoom-in'}`}>
        {/* 右侧（聊天区|右栏）拉伸热区：透明、不占布局、无视觉条（置于卡片外避免裁剪） */}
        <div className="absolute inset-y-0 -left-2 w-4 cursor-col-resize z-10"
          onPointerDown={(e) => handleResizeStart('right', e)} />
        <RightPanel lang={lang} onToggle={handleCollapseRightPanel}
          onRefreshResources={handleRefreshResources}
          todoItems={session.todoItems}
          {...agentTaskProps}
          fileTree={session.fileTree} fileTreeLoadingPaths={session.fileTreeLoadingPaths}
          gitStatus={session.gitStatus} gitLoading={session.gitLoading}
          sessionFiles={session.sessionFiles}
          sessionFilesLoading={session.sessionFilesLoading}
          onRequestSessionFiles={handleRequestSessionFiles}
          onOpenSessionFile={handleOpenSessionFileContent}
          onRequestFileTree={handleRequestFileTree}
          onRequestGitStatus={handleRequestGitStatus}
          onOpenFile={handleOpenFile}
          onOpenFileDiff={handleOpenFileDiff}
          onOpenResourceFile={handleOpenResourceFile}
          skills={session.skills} plugins={session.plugins}
          rules={session.rules} mcpServers={session.mcpServers}
          width={rightPanelWidth}
          browserState={session.browserState}
          browserOpActive={session.browserOpActive}
          onOpenBrowserPreview={(tabId) => expandForBrowser(tabId ? { tabId } : undefined)}
          onCloseBrowser={() => session.sendRequest({ type: 'web_browser_close' })}
          onOpenAndNavigate={(url) => {
            // 右栏输入网址：总是新开 tab（后端 tabs new 分支对未运行的浏览器
            // 自动 panel_open，未运行=启动+直达、运行中=多开）。不按本地
            // open 状态分流 navigate——ws 重连/会话切换后 open 可能过期，
            // navigate 会替换现有 tab 内容而非新开（desktop 实测替换根因）
            expandForBrowser({ activateNewestBrowserTab: true });
            session.sendRequest({ type: 'web_browser_tabs', browser_action: 'new', url });
          }}
          onPluginToggle={handlePluginToggle}
        />
      </div>
      )}

      {/* 文件预览停靠列（多标签页）：右栏右侧独立显示（右栏折叠时仍在）；
          标签页随会话切换清空，因此仅在有标签页时挂载本列 */}
      {(session.previewTabs.length > 0 || browserPaneOpen) && !previewPopOut && (
        <div
          className="relative shrink-0"
          style={previewHidden || session.previewTabs.length === 0
            // 收起 = 整列移出屏幕保活（同宽、0.001 透明度保留合成层）：
            // 布局空间立即释放（不留空白），guest 与 tab 全部存活。
            // 判据只有用户动作（收起）与"确无标签页"：绝不依赖激活键，
            // 激活键的中间态为空会让整列离屏 = "展开又瞬间折叠"的成因。
            // 欢迎态不参与判据——欢迎屏下右栏可用，点击技能/规则等资源行
            // 同样要看到预览卡片；纳入 welcomeVisible 会导致首次点击
            // "折叠右栏却看不到卡片"，再次点击仅激活已存在标签页、无反应
            ? {
                position: 'fixed', left: -20000, top: 0,
                width: previewPanelWidth, opacity: 0.001, pointerEvents: 'none',
              }
            : undefined}
        >
          {/* 预览列拉伸热区：透明、不占布局、无视觉条 */}
          <div className="absolute inset-y-0 -left-2 w-4 cursor-col-resize z-10"
            onPointerDown={(e) => handleResizeStart('preview', e)} />
          <FilePreviewPanel
            lang={lang}
            tabs={session.previewTabs}
            activeTab={session.activePreviewTab ?? session.previewTabs[0] ?? null}
            width={previewPanelWidth}
            hasDiff={previewHasDiff}
            rootDirLabel={session.activePreviewTab?.synthetic ? null : previewRootLabel}
            onActivateTab={session.activatePreviewTab}
            onCloseTab={session.closePreviewTab}
            onCloseOtherTabs={session.closeOtherPreviewTabs}
            onCloseAllTabs={session.closeAllPreviewTabs}
            onOpenPath={(path) => session.openFilePreview(path)}
            onOpenContent={(key) => session.switchPreviewTabKind(key, 'content')}
            onOpenDiff={(key) => session.switchPreviewTabKind(key, 'diff')}
            onPopOut={() => setPreviewPopOut(true)}
            browserState={session.browserState}
            browserFrameStore={session.browserFrameStore}
            browserOpActive={session.browserOpActive}
            browserStarting={session.browserStarting}
            isDesktop={isDesktopShell}
            sendRequest={session.sendRequest}
            onPickResult={handleBrowserPickResult}
            onOpenBrowser={(url) => {
              // + 面板输入网址：新建后端 tab（顶栏新增一个浏览器标签页），
              // 新 tab 状态到达后自动激活它
              expandForBrowser({ activateNewestBrowserTab: true });
              session.sendRequest({ type: 'web_browser_tabs', browser_action: 'new', url });
            }}
            pickMode={browserPickMode && session.browserState?.open === true}
            onTogglePickMode={() => setBrowserPickMode((v) => !v)}
            onGuestTabOpened={() => session.openBrowserPreview({ activateNewestBrowserTab: true })}
            executionSessionId={session.activeSessionId}
            executionEvents={session.executionEvents}
            executionStatuses={Object.fromEntries(
              session.agentTasks
                .filter((task) => task.tool_use_id)
                .map((task) => [task.tool_use_id as string, task.status]),
            )}
            onRequestExecutionEvents={session.requestExecutionEvents}
            taskOutputs={session.taskOutputs}
            onRefreshTaskOutput={(taskId, title) => session.openTaskOutput(taskId, title)}
            onHideColumn={() => setPreviewHidden(true)} />
        </div>
      )}
      </div>
      )}

      {/* 删除会话弹窗（仅 sidebar 触发；按目录分组查看，支持整组删除） */}
      {deleteModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className={`absolute inset-0 bg-black/35 backdrop-blur-md ${deleteModalClosing ? 'animate-fade-out' : 'animate-fade'}`} onClick={handleCloseDeleteModal} />
          <div
            onAnimationEnd={handleDeleteModalAnimationEnd}
            className={`relative bg-surface-card rounded-2xl border border-border-light shadow-card w-[460px] max-h-[70vh] flex flex-col ${deleteModalClosing ? 'animate-scale-out' : 'animate-scale-in'} modal-origin-center`}
          >
            <div className="px-6 py-4 border-b border-border-light">
              <h3 className="text-lg font-semibold text-content-primary">{t(lang, 'delete_session')}</h3>
            </div>
            <div className="flex-1 overflow-y-auto py-2">
              {regularSessions.length === 0 ? (
                <div className="px-6 py-8 text-center text-sm text-content-disabled">{t(lang, 'no_sessions')}</div>
              ) : deleteGroups.map((group, gi) => (
                <DeleteGroupSection
                  key={group.cwd || `__unknown_${gi}`}
                  group={group}
                  deleteSelected={deleteSelected}
                  onToggleItem={toggleDeleteItem}
                  onDeleteGroup={handleDeleteGroup}
                  lang={lang}
                />
              ))}
            </div>
            <div className="px-6 py-4 border-t border-border-light flex items-center justify-between">
              <div>{hasAllOption && (
                <button onClick={() => {
                  // 删除全部限定在当前活跃工作区目录（多目录空间下互不影响）；
                  // 后端会原子化地新建空会话，避免两阶段竞态
                  session.deleteSessions([], true, session.activeWorkspaceCwd ?? undefined);
                  requestDeleteModalClose();
                }} className="danger-action px-4 py-2 text-sm text-danger rounded-lg cursor-pointer">{t(lang, 'delete_all_workspace')}</button>
              )}</div>
              <div className="flex gap-2">
                <button onClick={handleCloseDeleteModal} className="px-4 py-2 text-sm text-content-secondary glass-option-hover rounded-lg transition-colors cursor-pointer border border-white/40">{t(lang, 'cancel')}</button>
                <button onClick={handleConfirmDelete} disabled={deleteSelected.size === 0}
                  className="px-4 py-2 text-sm text-white bg-danger hover:bg-danger-hover rounded-lg transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed">
                  {t(lang, 'confirm_delete')} ({deleteSelected.size})
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* 回退确认弹窗（选择回退范围） */}
      {rewindConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-black/35 backdrop-blur-md animate-fade-in" onClick={() => setRewindConfirm(null)} />
          <div className="relative bg-surface-card rounded-2xl border border-border-light shadow-card w-[380px] flex flex-col animate-scale-in modal-origin-center">
            <div className="px-6 py-4 border-b border-border-light">
              <h3 className="text-lg font-semibold text-content-primary">{t(lang, 'rewind_confirm_title')}</h3>
            </div>
            <div className="py-2 px-1">
              {([
                { mode: 'both', label: t(lang, 'rewind_both'), desc: t(lang, 'rewind_both_desc') },
                { mode: 'conversation', label: t(lang, 'rewind_conversation'), desc: t(lang, 'rewind_conversation_desc') },
              ] as const).map((opt) => (
                <button
                  key={opt.mode}
                  onClick={() => handleConfirmRewind(opt.mode)}
                  className="w-full text-left px-6 py-3 cursor-pointer glass-option-hover transition-colors rounded-lg flex items-center justify-between group"
                >
                  <div>
                    <div className="text-sm font-medium text-content-primary">{opt.label}</div>
                    <div className="text-xs text-content-disabled mt-0.5">{opt.desc}</div>
                  </div>
                  <svg className="w-4 h-4 text-content-disabled opacity-0 group-hover:opacity-100 transition-opacity" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
                    <path d="M6 3l5 5-5 5" />
                  </svg>
                </button>
              ))}
            </div>
            <div className="px-6 py-4 border-t border-border-light flex justify-end">
              <button onClick={() => setRewindConfirm(null)} className="px-4 py-2 text-sm text-content-secondary glass-option-hover rounded-lg transition-colors cursor-pointer border border-white/40">
                {t(lang, 'cancel')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 单个会话删除确认（侧边栏会话项操作菜单触发）：
          自定义 React 模态替代原生 window.confirm，避免 Electron 桌面壳中
          原生对话框关闭后遗留的焦点异常导致后续输入框无法聚焦 */}
      {deleteConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div className="absolute inset-0 bg-black/35 backdrop-blur-md animate-fade-in" onClick={handleCancelDeleteOne} />
          <div className="relative bg-surface-card rounded-2xl border border-border-light shadow-card w-[380px] flex flex-col animate-scale-in modal-origin-center">
            <div className="px-6 py-4">
              <h3 className="text-lg font-semibold text-content-primary">{t(lang, 'delete_session')}</h3>
            </div>
            <div className="px-6 py-4">
              <p className="text-sm text-content-secondary leading-relaxed">{t(lang, 'confirm_delete_session')}</p>
            </div>
            <div className="px-6 py-4 flex justify-end gap-2">
              <button ref={deleteCancelRef} onClick={handleCancelDeleteOne} className="px-4 py-2 text-sm text-content-secondary glass-option-hover rounded-lg transition-colors cursor-pointer border border-white/40">
                {t(lang, 'cancel')}
              </button>
              {/* 确认按钮不自动聚焦：焦点由上方 effect 移至"取消"，Enter 触发的是安全动作 */}
              <button onClick={handleConfirmDeleteOne}
                className="px-4 py-2 text-sm text-white bg-danger hover:bg-danger-hover rounded-lg transition-colors cursor-pointer">
                {t(lang, 'confirm_delete')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 自定义文本输入模态框（/rename 分支） */}
      {customInputModal && (
        <CustomInputModal
          lang={lang}
          prompt={customInputModal.prompt}
          invalidMessage={customInputModal.invalidMessage}
          mode="text"
          onSubmit={handleCustomSubmit}
          onCancel={handleCustomCancel}
        />
      )}

      {/* 设置配置表单（首次登录自动弹出，可自由关闭；点击左栏 settings 齿轮触发；
          agent 创建/管理/模型设置由"代理"标签页承担） */}
      {showSetupForm && (
        <SetupForm
          lang={lang}
          initialTab={setupInitialTab}
          workspaces={session.workspaces}
          onAddWorkspace={session.addWorkspace}
          onRemoveWorkspace={session.removeWorkspace}
          onRequestWorkspaces={session.requestWorkspaces}
          onSetDefaultWorkspace={(path) => {
            // 默认目录 = settings.working_directory（REST PATCH，语义保留）
            settingsApi.updateWorkingDirectory(path)
              .then(() => session.requestWorkspaces())
              .catch(() => undefined);
          }}
          onSetUiLanguage={handleSetUiLanguage}
          agentsApi={{
            catalog: session.agentCatalog,
            loading: session.agentCatalogLoading,
            opResult: session.agentOpResult,
            tools: session.agentWizardTools,
            models: session.agentWizardModels,
            generated: session.agentGenerated,
            generateLoading: session.agentGenerateLoading,
            generateError: session.agentGenerateError,
            wizardResult: session.agentWizardResult,
            requestAgents: session.requestAgents,
            updateAgent: session.updateAgent,
            deleteAgent: session.deleteAgent,
            toggleAgent: (name, enabled, scope) => handleModuleToggle('agent', name, enabled, scope),
            clearOpResult: session.clearAgentOpResult,
            wizardInit: session.sendAgentWizardInit,
            wizardGenerate: session.sendAgentGenerateRequest,
            wizardSubmit: session.sendAgentWizardSubmit,
            clearWizardState: session.clearAgentWizardState,
          }}
          defaultWorkspace={session.sessions.find((s) => s.active)?.cwd}
          onRequestStatusRefresh={() => session.sendRequest({ type: 'web_refresh_status' })}
          onClose={handleCloseSetupForm}
          onGoalToggle={handleGoalToggle}
          plugins={session.plugins}
          onPluginToggle={handlePluginToggle}
          skills={session.skills}
          rules={session.rules}
          mcpServers={session.mcpServers}
          hookEntries={session.hookEntries}
          resourcesCwd={session.resourcesCwd}
          onModuleToggle={handleModuleToggle}
          onRequestResources={handleRefreshResources}
          sendSetting={(key, value) =>
            session.sendRequest({ type: 'web_set_setting', setting_key: key, setting_value: value })}
        />
      )}

      {/* Toast 通知 */}
      {toastMessage && (
        <div
          key={toastKeyRef.current}
          className={`fixed bottom-8 right-6 z-50 ${toastExiting ? 'animate-toast-out' : 'animate-toast-in'}`}
          onMouseEnter={handleToastMouseEnter} onMouseLeave={handleToastMouseLeave}
        >
          <div className="glass-surface border border-black/10 rounded-2xl max-w-[360px] overflow-hidden relative">
            {/* 滚动容器全宽：右 padding 只是内容让位区（不改变滚动条位置），
                因此滚动条始终贴卡片最右侧；关闭按钮绝对定位悬浮于右上角，
                脱离文档流、不挤占正文与滚动条的任何空间 */}
            <div className="prose toast-md text-sm text-content-primary leading-relaxed max-h-[60vh] overflow-y-auto pl-5 pr-16 pt-4 pb-3">
              <ToastMarkdown text={toastMessage.text} />
            </div>
            <button onClick={closeToast}
              className="absolute top-3 right-7 z-10 w-6 h-6 flex items-center justify-center rounded-md text-content-disabled hover:text-content-primary glass-option-hover transition-colors cursor-pointer">
              <svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M2 2l8 8M10 2l-8 8" /></svg>
            </button>
            {/* 常驻 toast 无时限：不渲染倒计时进度条 */}
            {!toastMessage.persistent && (
              <div className="h-0.5 bg-black/10">
                <div
                  key={toastKeyRef.current}
                  className={`h-full animate-progress-shrink ${
                    toastMessage.type === 'error' ? 'bg-danger/80'
                      : toastMessage.type === 'success' ? 'bg-success/80'
                      : toastMessage.type === 'warning' ? 'bg-warning/80'
                      : 'bg-primary/80'
                  }`}
                  style={{ animationDuration: `${TOAST_DURATION}ms` }}
                />
              </div>
            )}
          </div>
        </div>
      )}

      {/* 全屏遮罩层：仅覆盖连接未建立 / 首帧引导（首个会话内容未呈现）期间，
          首个会话内容呈现完成后先播图标收束动画（arming 门控，播完才允许
          揭幕）再两段式淡出卸载。会话恢复不再走全屏遮罩——由 ChatArea 的
          局部加载卡承担反馈，侧栏/右栏保持可见可交互，避免切换会话时整屏
          闪烁。避免"连接 → 欢迎 → 恢复 → 欢迎"的时序翻转在未就绪时露出
          主界面。 */}
      {overlayMounted && (
        <ConnectingOverlay
          lang={lang}
          fading={overlayFading}
          onFaded={handleOverlayFaded}
          iconPhase={overlayIconPhase}
          onAscendComplete={handleAscendComplete}
          connectionError={session.connectionError}
          onRetry={handleOverlayRetry}
        />
      )}
      {/* 应用内图片预览（Lightbox）：点击 markdown 图片/图片链接时打开 */}
      <ImagePreview lang={lang} />
      {/* 文件预览弹窗：停靠列"弹窗查看"按钮触发放大形态；关闭返回停靠列 */}
      <FileViewerModal
        lang={lang}
        payload={previewPopOut ? session.activePreviewTab?.payload ?? null : null}
        loading={!!session.activePreviewTab?.loading}
        rootDirLabel={session.activePreviewTab?.synthetic ? null : previewRootLabel}
        onClose={() => setPreviewPopOut(false)} />
    </div>
    </SlashCatalogContext.Provider>
    </MarkdownLinkContext.Provider>
    </MediaResolveContext.Provider>
  );
}

/** 删除弹窗中的单个目录分组（可展开/关闭；会话项保持缩进；右侧整组删除） */
function DeleteGroupSection({ group, deleteSelected, onToggleItem, onDeleteGroup, lang }: {
  group: { cwd: string; name: string; sessions: { value: string; label: string }[] };
  deleteSelected: Set<string>;
  onToggleItem: (v: string) => void;
  onDeleteGroup: (g: { cwd: string; name: string; sessions: { value: string; label: string }[] }) => void;
  lang: UiLanguage;
}) {
  const [open, setOpen] = useState(true);

  return (
    <div className="mb-1">
      {/* 组头：点击切换展开/关闭；右侧整组删除按钮独立（不触发展开）。
          卡片尺寸（py-2）与会话项一致；文件图标起点 36px（px-4 + chevron 12px + gap-2 8px） */}
      <div
        role="button"
        tabIndex={0}
        onClick={() => setOpen((v) => !v)}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setOpen((v) => !v); } }}
        className="flex items-center gap-2 px-4 py-2 cursor-pointer glass-option-hover transition-colors rounded-lg"
        title={group.cwd}
      >
        {/* 展开指示（旋转） */}
        <svg className={`w-3 h-3 shrink-0 text-content-secondary transition-transform duration-150 ${open ? 'rotate-90' : ''}`} viewBox="0 0 16 16" fill="currentColor" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
          <path d="M6 3l5 5-5 5" />
        </svg>
        {/* 文件夹双图标（展开=打开文件夹、折叠=关闭文件夹，与侧栏组头一致） */}
        {open ? <FolderOpenIcon className="w-3.5 h-3.5 shrink-0 text-content-secondary" /> : <FolderClosedIcon className="w-3.5 h-3.5 shrink-0 text-content-secondary" />}
        <span className="text-sm text-content-secondary truncate flex-1">{group.name}</span>
        <span className="text-[10px] text-content-disabled tabular-nums shrink-0">{group.sessions.length}</span>
        <button
          onClick={(e) => { e.stopPropagation(); onDeleteGroup(group); }}
          className="text-[11px] text-danger hover:bg-danger/10 rounded-md px-2 py-0.5 transition-colors cursor-pointer shrink-0"
        >
          {t(lang, 'delete_group')}
        </button>
      </div>
      {/* 组内会话 checkbox 列表：外层缩进使 checkbox 与组头文件夹图标同列，
          悬浮背景覆盖选中方框与缩进区 */}
      {open && (
        <div className="space-y-0.5 px-2 pl-4">
          {group.sessions.map((s) => (
            <label key={s.value} className="flex items-center gap-3 pl-5 pr-3 py-2 cursor-pointer glass-option-hover transition-colors rounded-lg">
              <input type="checkbox" checked={deleteSelected.has(s.value)} onChange={() => onToggleItem(s.value)} className="w-4 h-4 rounded accent-danger" />
              <span className="text-sm text-content-secondary truncate flex-1">{s.label}</span>
            </label>
          ))}
        </div>
      )}
    </div>
  );
}
