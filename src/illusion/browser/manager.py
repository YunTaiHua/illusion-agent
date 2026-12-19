"""
浏览器会话管理器
================

会话级浏览器管理：RuntimeBundle 持有一个
BrowserManager，负责后端选择（桌面桥接优先，否则托管 Playwright）、
懒启动（首次使用时自动装配 runtime）、当前 tab 状态、最后一帧截图缓存，
以及向 WS 宿主推送状态/画面事件的回调。
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from illusion.browser.base import (
    DEFAULT_VIEWPORT_HEIGHT,
    DEFAULT_VIEWPORT_WIDTH,
    BrowserBackend,
    BrowserCommandError,
    TabInfo,
)
from illusion.browser.desktop_bridge import DesktopBridgeBackend, desktop_bridge_available
from illusion.browser.playwright_backend import PlaywrightBackend

logger = logging.getLogger(__name__)

# 页面事件合并窗口：一次导航会连发 framenavigated/domcontentloaded/load，
# 逐事件推送等于 3+ 次全量状态查询 + 截图；窗口内合并为一次
PAGE_CHANGE_COALESCE_S = 0.1

# 状态/画面事件回调：ws_host 注入，用于向右栏推送 browser_state / browser_frame
StateCallback = Callable[[dict[str, Any]], Awaitable[None]]
FrameCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class BrowserConfig:
    """浏览器配置（来自 settings.browser）。"""

    kernel: str = "auto"  # auto | chromium | chrome | msedge（桌面模式忽略）
    headless: bool = True
    viewport_width: int = DEFAULT_VIEWPORT_WIDTH
    viewport_height: int = DEFAULT_VIEWPORT_HEIGHT
    proxy: str = "auto"  # auto（系统代理/env 自动探测）| off | 显式代理 URL


class BrowserManager:
    """会话级浏览器管理器。

    生命周期与 RuntimeBundle 一致：懒启动（首次命令时），bundle aclose 时关闭。
    """

    def __init__(self, config: BrowserConfig | None = None) -> None:
        self.config = config or BrowserConfig()
        self._backend: BrowserBackend | None = None
        self._open = False
        self._start_lock = asyncio.Lock()
        self.last_frame: dict[str, Any] | None = None
        self.on_state_change: StateCallback | None = None
        self.on_frame: FrameCallback | None = None
        self.on_progress: Callable[[str], Awaitable[None]] | None = None
        # 页面事件合并：窗口内发生导航的 tab 集合 + 排水任务（见 _on_page_change）
        self._pending_page_tabs: set[str] = set()
        self._page_change_flush: asyncio.Task[None] | None = None
        # 后台抓帧合并（schedule_capture）：进行中的 key、待补抓 key→最新 source、任务表
        self._capture_inflight: set[str] = set()
        self._capture_repeat: dict[str, str] = {}
        self._capture_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # 后端与生命周期
    # ------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._backend.mode if self._backend else (
            "desktop" if desktop_bridge_available() else "managed"
        )

    @property
    def is_open(self) -> bool:
        return self._open

    def _create_backend(self) -> BrowserBackend:
        if desktop_bridge_available():
            return DesktopBridgeBackend()
        return PlaywrightBackend(
            kernel=self.config.kernel,
            headless=self.config.headless,
            viewport_width=self.config.viewport_width,
            viewport_height=self.config.viewport_height,
            proxy=self.config.proxy,
        )

    async def ensure_started(self, *, prewarm: bool = False) -> BrowserBackend:
        """懒启动：首次使用时装配 runtime 并启动后端（并发调用合并为一次）。

        prewarm=True（bundle 创建时的启动预热）只装配后端进程，不标记面板
        open、不推送状态——预热先于任何用户/agent 意图发生，若置 open 会让
        桌面端把「进程就绪」误判为「浏览器刚被打开」（closed→open 跃迁），
        预览卡片凭空自动展开（未使用浏览器功能时右栏自己弹出浏览器标签页
        的根因）。真实使用（panel_open / 工具 command）走默认路径，照常
        置 open 并推送，桌面端自动展开预览卡片的功能不受影响。
        """
        if self._backend is not None:
            if not prewarm:
                self._open = True
            return self._backend
        async with self._start_lock:
            if self._backend is not None:
                if not prewarm:
                    self._open = True
                return self._backend
            backend = self._create_backend()
            backend.on_page_change = self._on_page_change
            await backend.start()
            self._backend = backend
        if prewarm:
            # 不标记 open、不推送任何状态。此处若推 browser_state（哪怕只为
            # 回报 desktop 桥跨重连存活的 tabs），前端对账会把 tabs 加进预览
            # 标签条并激活 → 恢复/切换会话时预览卡片凭空自动展开（bundle
            # 重建即 prewarm）。存活 tabs 的恢复走惰性路径：bundle 重建后的
            # manager 是全新实例，首次交互（panel_open / tabs new）触发
            # ensure_started 创建后端并推送完整状态（本函数末尾），届时一并
            # 回报 Electron 侧存活的 tabs；prewarm 复用同 bundle 既有后端时
            # 由 panel_open 自己的 notify_state 覆盖。
            return self._backend
        self._open = True
        await self.notify_state()
        return self._backend

    async def aclose(self, *, purge: bool = False) -> None:
        """释放管理器。

        Args:
            purge: 彻底清理。desktop 模式下先 close_all 清空 Electron 侧
                tabs/webview（用户主动关闭面板、禁用插件时 True）；host 退出
                （ws 断开重连场景）保持 False——存活 tabs 是重连恢复的数据源，
                清了会让用户浏览器会话凭空消失。托管模式无论 purge 与否都关
                浏览器进程（无跨连接存活的宿主）。
        """
        # 取消在途后台抓帧：避免关闭后仍向已释放后端取帧
        tasks = list(self._capture_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._capture_tasks.clear()
        self._capture_inflight.clear()
        self._capture_repeat.clear()
        if purge and self._backend is not None:
            close_all = getattr(self._backend, "close_all", None)
            if close_all is not None:
                try:
                    await close_all()
                except Exception:
                    logger.debug("[browser] purge close_all failed", exc_info=True)
        if self._backend is not None:
            try:
                await self._backend.aclose()
            except Exception:
                logger.debug("[browser] backend close failed", exc_info=True)
        self._backend = None
        self._open = False
        self.last_frame = None
        if purge and self.on_state_change is not None:
            # 彻底关闭（用户关面板/禁用插件）必须同步推 closed 态：否则前端
            # 右栏浏览器区块继续渲染已被 purge 的 tabs 与过期计数，点击行
            # 会对 None manager 报 "Browser is unavailable"。desktop 桥 purge
            # 后 Electron 侧 tabs 已清空，closed 是唯一真实状态。
            await self._emit_closed()

    def _require_backend(self) -> BrowserBackend:
        if self._backend is None:
            raise BrowserCommandError("Browser is not open. Call browser_tabs new first.")
        return self._backend

    # ------------------------------------------------------------------
    # 事件推送
    # ------------------------------------------------------------------
    async def notify_state(self) -> None:
        """把当前状态推给前端（工具层与面板共用；未启动时推 closed 态）。"""
        if self.on_state_change is None:
            return
        try:
            backend = self._require_backend()
        except BrowserCommandError:
            await self.on_state_change({"open": False, "mode": self.mode, "tabs": []})
            return
        try:
            state = await backend.get_state()
        except BrowserCommandError:
            return
        if not self._open or self._backend is not backend:
            # 状态查询期间后端可能已被替换/关闭：过期状态不得打回前端
            return
        payload: dict[str, Any] = {
            "open": True,
            "mode": backend.mode,
            "tabs": [t.to_dict() for t in state.tabs],
            "viewport_width": state.viewport_width,
            "viewport_height": state.viewport_height,
        }
        try:
            await self.on_state_change(payload)
        except Exception:
            logger.debug("[browser] state push failed", exc_info=True)

    async def _on_page_change(self, tab_id: str) -> None:
        """导航提交及 DOM 就绪都同步画面，包括导航工具已超时的晚到事件。

        事件按 PAGE_CHANGE_COALESCE_S 合并：窗口内的多次事件只产生一次
        状态推送与一次激活 tab 补拍（排水见 _flush_page_changes）。
        """
        self._pending_page_tabs.add(tab_id)
        if self._page_change_flush is None or self._page_change_flush.done():
            self._page_change_flush = asyncio.create_task(self._flush_page_changes())

    async def _flush_page_changes(self) -> None:
        """等合并窗口关闭后统一推送一次状态；激活 tab 在窗口内导航过才补拍。"""
        await asyncio.sleep(PAGE_CHANGE_COALESCE_S)
        tabs = self._pending_page_tabs
        self._pending_page_tabs = set()
        backend = self._backend
        if not self._open or backend is None or not tabs:
            return
        await self.notify_state()
        tab = await backend.get_active_tab()
        # 激活 tab 已切走时跳过补拍：画面归属别的 tab，硬拍会串帧
        if self._open and self._backend is backend and tab.id in tabs:
            await self.capture_frame(tab.id)

    async def capture_frame(self, tab_id: str, *, source: str = "panel") -> None:
        """捕获一帧并缓存 + 推送（右栏可视化数据源）。

        pending tab（guest 未 attach）拍不到帧：跳过而非抛出——panel_open
        等路径对新建 tab 补拍，抛错会把"打开浏览器"整体变成失败。

        Args:
            source: 帧来源（"tool"=agent 工具操作产生；"panel"=面板/页面
                事件等非 agent 捕获）。前端只对 "tool" 帧自动切换预览标签页，
                避免加载完成后的面板补拍把用户从其他标签页抢回浏览器。
        """
        backend = self._require_backend()
        try:
            shot = await backend.capture_panel_frame(tab_id)
        except BrowserCommandError:
            logger.debug("[browser] capture skipped (tab not ready)", exc_info=True)
            return
        if shot is None or not shot.data:
            return
        try:
            tabs = await backend.list_tabs()
        except BrowserCommandError:
            tabs = []
        active = next((t for t in tabs if t.id == tab_id), None)
        frame: dict[str, Any] = {
            "tab_id": tab_id,
            "url": active.url if active else "",
            "title": active.title if active else "",
            "jpeg_base64": base64.b64encode(shot.data).decode("ascii"),
            "source": source,
        }
        if not self._open or self._backend is not backend:
            # 捕获期间后端可能已被替换/关闭：过期帧不得覆盖新会话画面
            return
        self.last_frame = frame
        if self.on_frame is not None:
            try:
                await self.on_frame(frame)
            except Exception:
                logger.debug("[browser] frame push failed", exc_info=True)

    # ------------------------------------------------------------------
    # 面板（右栏可视化）控制
    # ------------------------------------------------------------------
    async def panel_open(self) -> dict[str, Any]:
        """打开浏览器（右栏「打开浏览器」按钮 / agent 首次建 tab 时调用）。

        不强建空白 tab（面板可为零 tab；前端空白引导层承接
        "输入网址开始浏览"），避免每次激活先闪一个 about:blank。
        """
        backend = await self.ensure_started()
        await self.notify_state()
        # 抓帧由调用方（handle_web_browser_open → handle_web_browser_capture）
        # 统一经 schedule_capture 调度：此处再拍会与面板 capture 请求并发且 key
        # 不同（tab_id vs __active__）无法合并，桌面桥下就是双份截图
        return {"open": True, "mode": backend.mode}

    async def panel_close(self) -> dict[str, Any]:
        """关闭右栏面板。托管模式同时关闭浏览器进程；desktop 模式清空
        Electron 侧 tab 注册表并通知渲染层卸载 guest（用户主动关闭=彻底关，
        与 host 退出时 aclose 的「保活待重连恢复」语义区分）。closed 态由
        aclose(purge=True) 统一广播。"""
        await self.aclose(purge=True)
        return {"open": False}

    async def _emit_closed(self) -> None:
        if self.on_state_change is not None:
            try:
                await self.on_state_change({"open": False, "mode": self.mode, "tabs": []})
            except Exception:
                logger.debug("[browser] closed-state push failed", exc_info=True)

    async def panel_capture(self, tab_id: str | None = None, *, source: str = "panel") -> dict[str, Any]:
        """面板打开/刷新时主动拉一帧。"""
        backend = self._require_backend()
        if tab_id is None:
            state = await backend.get_state()
            active = next((t for t in state.tabs if t.active), None)
            tab_id = active.id if active else (state.tabs[0].id if state.tabs else None)
        if tab_id is None:
            raise BrowserCommandError("No browser tab available")
        await self.capture_frame(tab_id, source=source)
        return self.last_frame or {}

    def schedule_capture(self, tab_id: str | None = None, *, source: str = "panel") -> None:
        """后台抓帧（不阻塞调用方），同 key 请求合并。

        桌面桥截图（HTTP → Electron capturePage）在页面加载慢/首帧未合成时
        可阻塞数秒乃至超时；若在 WS 串行分发循环里同步等待，会拖住后续全部
        请求（新 tab 状态迟到、用户切走标签页后仍被抢回）。这里改为后台任务：
        同一 key 正在抓帧时不再并发排队，只记一次重跑标记，完成后补抓最新画面。

        Args:
            tab_id: 目标 tab（None = 当前激活 tab，每次补抓时重新解析）
            source: 帧来源标记（"panel" / "tool"）
        """
        key = tab_id or "__active__"
        if key in self._capture_inflight:
            # 进行中再请求：只记一次补抓，并采用最新请求的 source 标记
            self._capture_repeat[key] = source
            return
        self._capture_inflight.add(key)
        task = asyncio.create_task(self._run_scheduled_capture(key, tab_id, source))
        self._capture_tasks.add(task)
        task.add_done_callback(self._capture_tasks.discard)

    async def _run_scheduled_capture(self, key: str, tab_id: str | None, source: str) -> None:
        """执行后台抓帧；期间有新请求则完成后按最新 source 补抓一次。"""
        current_source = source
        try:
            while True:
                try:
                    target = tab_id
                    if target is None:
                        backend = self._require_backend()
                        state = await backend.get_state()
                        active = next((t for t in state.tabs if t.active), None)
                        target = active.id if active else (state.tabs[0].id if state.tabs else None)
                    if target is not None:
                        await self.capture_frame(target, source=current_source)
                except BrowserCommandError:
                    break  # 浏览器未运行 / tab 已关闭：没有可抓的画面
                except Exception:
                    logger.debug("[browser] scheduled capture failed", exc_info=True)
                    break
                repeat_source = self._capture_repeat.pop(key, None)
                if repeat_source is None:
                    break
                current_source = repeat_source
        finally:
            self._capture_inflight.discard(key)
            self._capture_repeat.pop(key, None)

    # ------------------------------------------------------------------
    # Web 面板交互转发（web 版截图流上的点击/滚动/键盘）
    # ------------------------------------------------------------------
    async def interact(self, kind: str, x: float = 0.0, y: float = 0.0, dx: float = 0.0,
                       dy: float = 0.0, button: str = "left", key: str = "",
                       text: str = "") -> None:
        """把右栏画面上的用户交互转发到真实页面。

        kind: move（悬停，坐标类）/ click / dblclick / scroll（坐标类）；
        key（按键，Playwright 键名）；input（向当前聚焦元素追加文本——
        先点击聚焦再键入）。move 用于拾取模式：让页面内的选择器脚本
        先获得 hovered 元素，随后 click 才能命中（否则首击被判取消）。
        """
        backend = self._require_backend()
        state = await backend.get_state()
        active = next((t for t in state.tabs if t.active), None)
        if active is None:
            raise BrowserCommandError("No active browser tab")
        tab_id = active.id
        if kind == "move":
            await backend.hover(tab_id, x, y)
            return
        if kind == "click":
            await backend.click(tab_id, x=x, y=y)
        elif kind == "dblclick":
            await backend.click(tab_id, x=x, y=y, double=True)
        elif kind == "scroll":
            # 人类滚轮输入：边界/不可滚动是正常无操作，不走工具级校验
            await backend.wheel(tab_id, x, y, dx, dy)
        elif kind == "key":
            if not key:
                raise BrowserCommandError("key interaction requires a key name")
            await backend.press_key(tab_id, key)
        elif kind == "input":
            if not text:
                return
            await backend.type_text(tab_id, text)
        else:
            raise BrowserCommandError(f"Unknown interaction: {kind}")
        if kind in ("click", "dblclick", "scroll"):
            # 后台补拍：交互回执不等待截图（web 模式下 CDP 截图在慢页上也会
            # 拖住 WS 串行分发循环），抓帧完成后再推帧
            self.schedule_capture(tab_id)

    # ------------------------------------------------------------------
    # 供工具层使用的便捷封装（带事件推送）
    # ------------------------------------------------------------------
    async def command(self, coro_factory: Callable[[BrowserBackend], Any],
                      push_frame_tab: str | None = None) -> Any:
        """执行一个后端操作并推送状态/画面事件。"""
        backend = await self.ensure_started()
        result = await coro_factory(backend)
        await self.notify_state()
        if push_frame_tab:
            try:
                await self.capture_frame(push_frame_tab)
            except BrowserCommandError:
                pass
        return result

    async def active_tab(self) -> TabInfo:
        backend = await self.ensure_started()
        return await backend.get_active_tab()
