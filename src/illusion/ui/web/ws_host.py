"""
Web 后端主机模块
===============

本模块实现基于 WebSocket 协议的后端主机，用于与 Web 前端通信。

主要功能：
    - 基于 WebSocket 的 JSON 协议通信
    - 命令处理（/env, /resume, /permissions 等）
    - 权限确认和工作流管理
    - 会话状态快照
    - 任务管理快照
    - MCP 服务器状态管理

类说明：
    - WebHostConfig: Web 后端主机配置数据类
    - WebBackendHost: Web 后端主机实现类

使用示例：
    >>> from illusion.ui.web.ws_host import WebBackendHost, WebHostConfig
    >>> from fastapi import WebSocket
    >>> config = WebHostConfig(model="claude-sonnet-4-20250514")
    >>> host = WebBackendHost(config, websocket)
    >>> await host.run()
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from illusion.api.client import SupportsStreamingMessages
from illusion.auth.manager import AuthManager
from illusion.coordinator.agent_definitions import get_all_agent_definitions
from illusion.engine.messages import ImageAttachment
from illusion.engine.stream_events import (
    AssistantStreamReset,
    AssistantTextDelta,
    AssistantTurnComplete,
    CompactionStatusEvent,
    ErrorEvent,
    GoalStatusEvent,
    StatusEvent,
    StreamEvent,
    ToolChainCompleted,
    ToolChainStarted,
    ToolExecutionCompleted,
    ToolExecutionStarted,
    ToolProgressEvent,
)
from illusion.goal.prompts import is_goal_system_message
from illusion.runtime.session_driver import SessionDriver, SessionWork
from illusion.services.agent_creator import (
    generate_agent_from_description,
    list_available_models,
    list_available_tools,
    validate_agent_definition,
    write_agent_definition,
)
from illusion.services.execution_events import record_events
from illusion.services.session_reference import is_session_reference_snapshot
from illusion.services.session_storage import session_dir_for
from illusion.skills.types import SlashReferences
from illusion.tasks import get_task_manager
from illusion.tasks.types import is_task_notification
from illusion.ui.command_catalog import web_builtin_names
from illusion.ui.execution_progress import (
    add_execution_progress_listener,
    flush_execution_progress,
    remove_execution_progress_listener,
)
from illusion.ui.protocol import (
    BackendEvent,
    FrontendRequest,
    TranscriptItem,
    TranscriptMedia,
    format_permission_mode,
)
from illusion.ui.runtime import (
    RuntimeBundle,
    _on_task_complete,
    _on_task_restart,
    apply_goal_ui_action,
    build_runtime,
    build_session_bundle,
    build_session_engine,
    close_runtime,
    handle_background_completions,
    handle_goal_work,
    handle_line,
    schedule_task_snapshot,
    start_runtime,
    sync_app_state,
)
from illusion.ui.status_events import compaction_status_events, status_toast_event
from illusion.ui.web.security import assert_trusted_authority
from illusion.ui.web.session_runtime import (
    MAX_MATERIALIZED_SESSIONS,
    MAX_PENDING_INPUTS,
    QueuedInput,
    SessionRuntime,
)
from illusion.ui.web.ws_web_api import (
    build_replay_items,
    is_plugin_toggle_command,
    paginate_replay_page,
)
from illusion.utils.aioqueue import Queue, QueueShutDown

# 配置模块级日志记录器
log = logging.getLogger(__name__)


# buildPromptWithWebElementContexts 追加的固定前缀，到首个网页可控字段为止。
# 单独提及同名 Markdown 标题仍是用户正文。重生成时使用同一持久化格式。
_WEB_ELEMENTS_TAIL = re.compile(
    r"(?:\A|(?:\r?\n){2})# Web page elements:\r?\n\r?\n## Element 1\r?\nURL: "
)


def _now_local() -> datetime:
    """返回本地时间（无时区信息）。"""
    return datetime.now(UTC).astimezone().replace(tzinfo=None, microsecond=0)


def _cwd_key(cwd: str | Path) -> str:
    """返回工作区目录的索引键（规范化 + 大小写归一，Windows 兼容）。"""
    return os.path.normcase(os.path.normpath(str(cwd)))


def _goal_status_message(event: GoalStatusEvent) -> str:
    """按后端 i18n（当前 ui_language）本地化 goal 生命周期提示。"""
    from illusion.config.i18n import goal_pause_reason_label
    from illusion.config.i18n import t as _t

    if event.kind == "starting":
        return _t("goal_status_starting")
    if event.kind == "verifying":
        return _t("goal_status_verifying")
    if event.kind == "continued":
        return _t("goal_status_continued", iteration=event.iteration or 0)
    if event.kind == "completed":
        return _t("goal_status_completed")
    if event.kind == "budget_limited":
        return _t("goal_status_budget_limited")
    return _t("goal_status_paused", reason=goal_pause_reason_label(event.reason or ""))


# toast 正文字段最大长度：透传到系统级通知时正文过长会被截断/撑爆气泡，
# 服务端先做统一裁剪
_TOAST_BODY_MAX_CHARS = 400


def _toast_settings_effective() -> tuple[bool, bool]:
    """读取通知开关的生效组合 ``(toast_enabled, play_sound)``。

    settings.json 中 notifications.enabled / sound 两个开关独立保存，
    但音效只在 toast 总开关开启时才处理（enabled=False 时 sound 恒不生效）。
    联动判定统一走 ``Settings.toast_sound_enabled``，与设置页/CLI 同源无漂移。
    配置读取失败时按默认全开处理（通知属于增益功能，不应因配置异常静音）。

    Returns:
        tuple[bool, bool]: (toast 是否启用, toast 是否附带提示音效)
    """
    try:
        from illusion.config.settings import load_settings

        settings = load_settings()
    except Exception:
        log.debug("读取通知设置失败，按默认开启处理", exc_info=True)
        return True, True
    enabled = bool(settings.notifications.enabled)
    return enabled, enabled and settings.toast_sound_enabled


def build_toast_event(
    kind: str,
    level: str,
    title: str,
    body: str = "",
) -> BackendEvent | None:
    """构建 toast 推送事件；notifications.enabled 关闭时返回 None。

    文案已由调用方按 ui_language 本地化（与 goal_status 同一策略：
    前端不再自行本地化，浏览器语言不影响显示）。前端据此决定呈现方式：
    用户正在监管界面则丢弃；其余状态一律仅走系统级通知透传（Electron
    系统通知 / 浏览器 Notification）+ 提示音——生命周期四类事件不再有
    应用内卡片，杜绝"系统横幅 + 应用内 toast"双重打扰。

    Args:
        kind: 类别（task_complete / task_stopped / ask / permission）
        level: 展示级别（success / error / info），决定 toast 颜色与音效样式
        title: 已本地化的标题
        body: 已本地化的正文（超长自动截断）

    Returns:
        BackendEvent | None: toast 事件，总开关关闭时返回 None（不下发）
    """
    enabled, play_sound = _toast_settings_effective()
    if not enabled:
        return None
    return BackendEvent(
        type="toast",
        toast={
            "kind": kind,
            "level": level,
            "title": title,
            "body": (body or "").strip()[:_TOAST_BODY_MAX_CHARS],
            "play_sound": play_sound,
        },
    )


# 空闲工作区 bundle 的最短保留时长：刚构建的 bundle 在此期限内不被驱逐，
# 避免用户在目录间快速切换时反复重建（MCP 连接等初始化开销大）
_WORKSPACE_BUNDLE_GRACE_SECONDS = 60.0


async def _close_bundle_quietly(bundle: RuntimeBundle) -> None:
    """关闭 bundle 并吞掉异常（驱逐/同步路径的 fire-and-forget 清理）。"""
    try:
        await close_runtime(bundle)
    except Exception:
        log.exception("关闭工作区 bundle 失败: cwd=%s", bundle.cwd)


@dataclass
class _WorkspaceState:
    """单个工作区（目录空间）的宿主侧状态。

    bundle 懒构建：仅当该目录首次新建/恢复会话时才 build_runtime；
    该目录无物化会话且非活跃目录时关闭 bundle 释放资源（注册表条目保留，
    下次进入重新构建）。building 任务用于并发请求共享同一次构建。

    Attributes:
        cwd: 规范化后的工作区绝对路径
        bundle: 该工作区的共享运行时 bundle（None 表示未物化）
        building: 进行中的构建任务（防止并发重复构建）
        bundle_built_at: bundle 构建完成时间戳（驱逐宽限期判定）
        last_used: 最近一次被会话使用的 时间戳
    """

    cwd: str
    bundle: RuntimeBundle | None = None
    building: asyncio.Task[RuntimeBundle] | None = None
    bundle_built_at: float = 0.0
    last_used: float = field(default_factory=time.time)

# 版本检查进程级缓存：{"latest": 最新版本号或 None, "at": 检查时间戳}，1 小时内不重复查询
_update_check: dict[str, Any] | None = None
_UPDATE_CHECK_TTL = 3600


# 会话专属状态字段：多会话模式下不随全局 state_snapshot 推送。
# 全局快照只携带工具栏级字段；会话的上下文/用量数据经
# web_sessions / web_restore_completed 按会话推送，避免张冠李戴。
_SESSION_SCOPED_STATE_KEYS = (
    "session_id",
    "phase",
    "context_tokens",
    "context_cache_read",
    "context_cache_creation",
    "context_input",
    "context_output",
    "context_trigger",
    "context_confidence",
    "context_breakdown",
    "context_media_count",
    "context_media_bytes",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "goal",
)

def _strip_tool_previews(text: str, tool_uses: list[Any] | None) -> str:
    """从助手文本中移除工具预览行。

    使用实际工具名称精确匹配，不依赖前导空格数量。
    """
    if not tool_uses:
        return text
    names = [re.escape(tu.name) for tu in tool_uses]
    pattern = re.compile(rf"^\s*(?:{'|'.join(names)})\s*\(", re.IGNORECASE)
    lines = text.split("\n")
    filtered = [line for line in lines if not pattern.match(line)]
    return "\n".join(filtered) if filtered else text


@dataclass(frozen=True)
class WebHostConfig:
    """Web 后端主机配置数据类。

    Attributes:
        model: 使用的模型名称
        max_turns: 最大对话轮次
        base_url: API 基础 URL
        system_prompt: 系统提示词
        api_key: API 密钥
        api_format: API 格式（openai/anthropic）
        api_client: 流式 API 客户端实例
        restore_messages: 恢复的会话消息列表
        restore_session_id: 恢复的会话 ID
        enforce_max_turns: 是否强制限制最大轮次
        effort: 推理强度级别（low/medium/high/xhigh/max）
        trusted_hosts: 信任栅栏受信主机（host[:port] 规范形，仅放行 /ws）
    """

    model: str | None = None
    max_turns: int | None = None
    base_url: str | None = None
    system_prompt: str | None = None
    api_key: str | None = None
    api_format: str | None = None
    api_client: SupportsStreamingMessages | None = None
    restore_messages: list[dict[str, Any]] | None = None
    restore_session_id: str | None = None
    enforce_max_turns: bool = True
    effort: str | None = None
    # 渠道感知：与 illusion 主命令一致，注入渠道提示词和跨渠道工具
    channel_hint: str | None = None
    channel_tools: list[Any] | None = None
    # 信任栅栏：非回环受信 authority（host[:port]）。空元组表示仅回环可信；
    # 条目须为规范形（见 security.assert_trusted_authority）
    trusted_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for entry in self.trusted_hosts:
            assert_trusted_authority(entry)


# 活跃主机的模块级注册表：REST 设置路由（如 /api/settings/model-params）只会把
# settings.json 落盘，此处让路由能找到当前连接运行中的主机，把变更热应用到
# 会话引擎与 app_state（右栏上下文窗口显示、实际请求参数立即生效）并推送刷新。
_active_hosts: set[WebBackendHost] = set()


def iter_active_hosts() -> list[WebBackendHost]:
    """返回当前活跃的 Web 后端主机列表（供 REST 路由应用运行时设置变更）。

    注意：这是进程内注册表，仅适用于单进程部署（REST 与 WS 同一事件循环）。
    多 worker/多进程环境下，REST 落盘的进程可能没有活跃主机，热应用会静默
    失效——此时由前端保存后主动发送的 web_refresh_status（WS 通道）兜底。
    """
    return list(_active_hosts)


class WebBackendHost:
    """Web 后端主机。

    通过 WebSocket 协议与 Web 前端通信，驱动 IllusionAgent 运行时。
    处理所有前端请求并发送后端事件。

    多会话架构：宿主持有共享运行时 bundle（api_client / tool_registry /
    mcp / hooks / app_state 等全局基础设施）与一组会话运行时（_sessions，
    每个会话持有独立 QueryEngine）。行处理任务按会话隔离并发执行，
    互不阻塞；事件按 session_id 路由到前端对应会话视图。

    Attributes:
        _config: Web 后端配置
        _websocket: WebSocket 连接实例
        _bundle: 共享运行时 bundle（初始会话亦复用其引擎）
        _sessions: 会话运行时注册表（session_id -> SessionRuntime）
        _active_session_id: 当前活跃会话 ID
        _write_queue: 写入事件队列（串行化所有 WebSocket 写入）
        _write_task: 单一消费者写循环 Task
        _dispatch_tasks: fire-and-forget task 强引用集合
        _request_queue: 请求队列
        _permission_requests: 权限请求字典（request_id -> Future[Any]）
        _question_requests: 用户问答请求字典
        _session_allowed_tools: 本会话内允许的工具集合（不持久化）
        _running: 是否正在运行
        _ws_closed: WebSocket 是否已关闭
        _periodic_task: 周期状态更新 Task
    """

    def __init__(self, config: WebHostConfig, websocket: WebSocket) -> None:
        self._config = config
        self._websocket = websocket
        self._bundle: RuntimeBundle | None = None
        self._sessions: dict[str, SessionRuntime] = {}
        # 过程事件写盘缓冲：按 (会话目录, 工具 ID) 聚合，减少流式热路径 I/O
        self._execution_buffers: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # 本宿主注册的实时监听器：session_id → (会话目录, listener)
        self._execution_listeners: dict[str, tuple[str, Any]] = {}
        self._active_session_id: str | None = None
        # 多工作区（目录空间）：_cwd_key(cwd) -> _WorkspaceState。
        # 默认工作区 bundle 即 self._bundle；其余工作区懒构建、空闲驱逐。
        # 默认工作区路径不缓存——用户可随时修改 settings.working_directory，
        # 一律通过 workspace_registry.get_default_workspace() 动态解析。
        self._workspaces: dict[str, _WorkspaceState] = {}
        self._write_queue: Queue[BackendEvent] = (
            Queue()
        )  # 替代 _write_lock，串行化所有 WebSocket 写入
        self._write_task: asyncio.Task[None] | None = None  # 单一消费者写循环 Task
        self._dispatch_tasks: set[asyncio.Task[None]] = set()  # fire-and-forget 强引用集合
        self._request_queue: asyncio.Queue[FrontendRequest] = asyncio.Queue()
        self._permission_requests: dict[str, asyncio.Future[bool]] = {}  # 权限请求
        self._question_requests: dict[str, asyncio.Future[str | dict[Any, Any]]] = {}  # 用户问答
        self._session_allowed_tools: set[str] = set()  # 本会话内允许的工具（不持久化）
        self._running = True  # 运行状态
        self._ws_closed = False  # WebSocket 是否已关闭
        self._periodic_task: asyncio.Task[None] | None = None  # 周期状态更新 Task
        # cron 委托拉取循环（周期领取指定会话执行任务，在本地会话中执行）
        self._cron_poll_task: asyncio.Task[None] | None = None
        # modal 串行化锁：前端 modal 是单例，并发 modal_request 会互相覆盖导致
        # 第一个 future 永不 resolve。所有 modal 请求（permission/question/plan）
        # 必须串行执行，前一个完成释放锁后下一个才能发送 modal_request。
        # modal 锁按会话隔离（跨会话不阻塞；同会话串行防覆盖）
        self._modal_locks: dict[str, asyncio.Lock] = {}
        # Web 专属请求分发器（处理 web_* 前缀请求，与 terminal 路径隔离）
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        self._web_api = WebApiDispatcher(self)

    def _slash_command_names(self) -> list[str]:
        """返回 Web 原生命令与当前注册表的交集。"""
        return web_builtin_names(self._bundle)

    async def run(self) -> int:
        """运行后端主机主循环。"""
        # 注册到活跃主机表：REST 设置路由据此把 settings 变更热应用到本主机
        _active_hosts.add(self)
        # 构建运行时环境
        from illusion.services import workspace_registry

        default_cwd = workspace_registry.get_default_workspace()
        initial_sid = self._config.restore_session_id or uuid4().hex[:12]
        try:
            self._bundle = await build_runtime(
                model=self._config.model,
                max_turns=self._config.max_turns,
                base_url=self._config.base_url,
                system_prompt=self._config.system_prompt,
                api_key=self._config.api_key,
                api_format=self._config.api_format,
                api_client=self._config.api_client,
                restore_messages=self._config.restore_messages,
                restore_session_id=initial_sid,
                permission_prompt=self._make_permission_prompt(initial_sid),
                ask_user_prompt=self._make_ask_user_prompt(initial_sid),
                plan_approval_prompt=self._make_plan_approval_prompt(initial_sid),
                effort=self._config.effort,
                channel_hint=self._config.channel_hint,
                channel_tools=self._config.channel_tools,
                cwd=default_cwd,
            )
        except Exception as exc:
            log.exception("Failed to build runtime")
            await self._emit(BackendEvent(type="error", message=str(exc)))
            return 1
        assert self._bundle is not None
        await start_runtime(self._bundle)
        # 内置浏览器：接线右栏可视化事件（与 _get_or_build_bundle 的懒构建路径一致）
        if getattr(self._bundle, "browser_manager", None) is not None:
            self._bundle.browser_manager.on_state_change = self._emit_browser_state
            self._bundle.browser_manager.on_frame = self._emit_browser_frame
        # 首次进入主动 sync，避免 context_window 为 0
        sync_app_state(self._bundle)
        # 初始化多工作区状态（默认工作区挂接已构建 bundle，其余懒构建）
        self._init_workspace_states()
        # 初始会话：共享 bundle 直接作为其会话级 bundle（引擎即初始引擎），
        # 后续新建/恢复的会话通过 build_session_engine 构建独立引擎
        initial_session = SessionRuntime(
            session_id=self._bundle.session_id,
            bundle=self._bundle,
            workspace_cwd=self._bundle.cwd,
        )
        self._sessions[initial_session.session_id] = initial_session
        self._bind_progress_sink(initial_session)
        self._active_session_id = initial_session.session_id

        # 包装 on_task_complete：按任务归属路由到对应会话引擎的
        # background_tracker（多会话并发下避免完成通知投递到错误会话），
        # 并发送 tasks_snapshot、驱动该会话自动恢复处理积压通知。
        # （runtime.build_runtime 内部注册的原回调仅通知单一 tracker，
        #   多会话模式下不再适用，由本路由器完全接管。）
        _task_manager = get_task_manager()

        def _wrapped_on_task_complete(task_id: str, task: Any) -> None:
            target = self._route_task_completion(task)
            if target is not None:
                _on_task_complete(task_id, task, target.engine._background_tracker)
            else:
                # 无归属任务（可能属于其他 WebSocket 连接的 host——task manager
                # 全局共享）：不投递到本 host 的任何 tracker，避免完成通知
                # 注入无关会话导致 LLM 被无意义调用
                log.debug("任务 %s 无归属会话，丢弃完成通知（type=%s）", task_id, task.type)
            # 异步发送 tasks_snapshot，让前端 statusBar 立即更新
            schedule_task_snapshot(self)
            # 后台任务完成且归属会话空闲 → 调度下一项自动工作
            if target is not None and not target.busy:
                self._schedule_followup(target)

        _task_manager.on_task_complete = _wrapped_on_task_complete

        def _wrapped_on_task_restart(task_id: str, task: Any) -> None:
            target = self._route_task_completion(task)
            if target is not None:
                _on_task_restart(task_id, task, target.engine._background_tracker)

        _task_manager.on_task_restart = _wrapped_on_task_restart

        # 启动写循环（单一消费者，串行化所有 WebSocket 写入）
        self._write_task = asyncio.create_task(self._write_loop())
        # 发送就绪事件
        # 计算首次登录标识（无 env_N 且无 working_directory），前端据此自动弹出配置表单
        from illusion.cli.workspace import is_first_login
        from illusion.config.settings import load_settings
        _first_login = is_first_login(load_settings())
        await self._emit(
            BackendEvent.ready(
                self._bundle.app_state.get(),
                get_task_manager().list_tasks(),
                self._slash_command_names(),
                first_login=_first_login,
            )
        )
        # 发送状态快照
        await self._emit(self._status_snapshot())
        # Web 前端专属：ready 后推送会话列表（含内存会话与活跃标记）
        await self._push_sessions()
        # Web 前端专属：ready 后推送工作区列表（默认 + 注册目录）
        await self._push_workspaces()
        # Web 前端专属：ready 后推送活跃会话的转录与状态（前端据此
        # materialize 当前会话视图；若为全新会话则为空转录）。
        # 长会话分页：只发最近 RESTORE_PAGE_TURNS 轮 + 全量轮次大纲
        #（前端左侧轮次导航据此预览/跳转未载入轮次），与
        # handle_web_restore_session 的下发口径一致
        assert self._active_session_id is not None
        active_session = self._sessions[self._active_session_id]
        _outline, _page_items, _first_turn = paginate_replay_page(
            build_replay_items(active_session.engine.messages))
        await self._emit(
            BackendEvent(
                type="web_restore_completed",
                session_id=active_session.session_id,
                items=_page_items,  # type: ignore[arg-type]
                state=self._session_state_payload(active_session),
                web_queue=self._queue_payload(active_session),
                turn_outline=_outline,
                first_loaded_turn=_first_turn,
                total_turns=len(_outline),
            ),
            session_id=active_session.session_id,
        )
        # Web 前端专属：ready 后推送资源与模型选项（替代旧 setTimeout 串行发指令 hack）；
        # 资源随活跃会话所属工作区（初始为默认工作区）
        _ready_bundle = self._active_bundle() or self._bundle
        await self._web_api._push_resources(_ready_bundle)
        await self._web_api._push_models(_ready_bundle)
        # Web 前端专属：ready 后推送浏览器初始状态。缺失时客户端在会话中途
        # 重载后拿不到 open=true，桌面模式 BrowserHostLayer 不挂载 → agent
        # 新建 tab 的 create 指令无人接（waitForAttach 超时阻塞分发循环）
        _ready_manager = getattr(_ready_bundle, "browser_manager", None)
        if _ready_manager is not None:
            await self._web_api._push_browser_state(_ready_manager)

        # 版本更新检查：ready 后异步查询 PyPI（to_thread 不阻塞连接流程），
        # 有新版本则通过 update_available 事件推送
        self._create_background_task(self._push_update_notice())

        # 创建请求读取任务
        reader = asyncio.create_task(self._read_requests())

        # 创建定期状态更新任务（每秒刷新一次，用于 agent 计数等实时状态）
        async def _periodic_status_update() -> None:
            while self._running and not self._ws_closed:
                await asyncio.sleep(1.0)
                # 定期落盘过程缓冲，保证期间打开详情也能读到完整历史
                await self.flush_execution_buffers()
                if self._running and not self._ws_closed and self._bundle is not None:
                    await self._emit(self._status_snapshot())

        self._periodic_task = asyncio.create_task(_periodic_status_update())

        # 创建 cron 委托拉取循环：周期领取指定会话执行的 cron 任务并在
        # 本地会话中执行（busy 转化、会话列表刷新天然同步）。守护进程
        # 未运行时循环静默跳过（任务由守护进程回退为子进程执行）。
        self._cron_poll_task = asyncio.create_task(
            self._cron_delegation_poll(), name="cron-delegation-poll"
        )

        try:
            # 主循环：处理请求
            while self._running:
                request = await self._request_queue.get()
                try:
                    should_continue = await self._dispatch_request(request)
                except asyncio.CancelledError:
                    # 主循环自身被取消（如 uvicorn shutdown / disconnect 关闭路径）：
                    # 必须重新抛出。asyncio 取消是"一次性"的，吞掉后下一次
                    # _request_queue.get() 会永久阻塞，后端无法退出。
                    # （行任务取消由 reader 的 stop 分支直接处理，不会到达此处。）
                    raise
                except Exception:
                    # 请求级异常不应拖垮后端进程（与 backend_host 主循环同理）：
                    # 未捕获异常会让进程异常退出，Windows 上解释器 shutdown 期间
                    # daemon 线程竞争 stdio 缓冲锁会触发原生崩溃（0xC0000005）。
                    log.exception("处理请求异常: type=%s", request.type)
                    should_continue = True
                    try:
                        await self._emit(BackendEvent(type="error", message="Internal error, please retry"))
                        await self._emit(BackendEvent(type="line_complete"))
                    except Exception:
                        log.exception("发送错误事件失败")
                if not should_continue:
                    break
        finally:
            # 清理资源：取消 reader，_shutdown 处理其余 task/队列，最后关闭运行时
            _active_hosts.discard(self)
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("读取任务关闭异常")
            await self._finalize()
        return 0

    async def _finalize(self) -> None:
        """连接结束时的收尾清理（_shutdown + 关闭所有工作区 bundle）。

        终端连按两次 Ctrl+C 时 uvicorn 进入 force_exit，会取消本任务：
        取消若落在清理的 await 上，CancelledError（BaseException）会穿透
        ``_close_bundle_quietly`` 的 ``except Exception`` 与 gather，上报到
        ASGI 层被记录成 "Exception in ASGI application"。

        这里捕获该取消并**放弃剩余清理**后返回：force_exit 的语义本就是
        立即退出，若把清理挪到后台任务继续，它会在事件循环关闭时卡在
        MCP/浏览器等不可中断的关闭 await 上，导致进程无法退出（Ctrl+C
        多次也无效）。
        """
        try:
            await self._shutdown_and_close()
        except asyncio.CancelledError:
            log.warning("收尾清理被强制退出取消，剩余资源未释放（force_exit）")

    async def _shutdown_and_close(self) -> None:
        """收尾清理主体：先 _shutdown，再关闭所有工作区 bundle。"""
        await self._shutdown()
        # 关闭所有工作区 bundle（含默认 bundle，去重后逐个 close_runtime）
        await self._close_workspace_bundles()

    async def _dispatch_request(self, request: FrontendRequest) -> bool:
        """处理单个前端请求。

        Args:
            request: 前端请求

        Returns:
            bool: 是否继续主循环（False 表示请求要求关闭后端）
        """
        # Web 前端专属请求：委托给 WebApiDispatcher（与 terminal 路径隔离）
        if request.type.startswith("web_"):
            await self._web_api.handle(request)
            return True
        # 关闭请求
        if request.type == "shutdown":
            await self._emit(BackendEvent(type="shutdown"))
            return False
        # 停止指定会话的任务（request.session_id 缺省时回退到活跃会话）
        if request.type == "stop":
            await self._stop_active_line(request.session_id)
            return True
        # 权限响应
        if request.type == "permission_response":
            future = (
                self._permission_requests.pop(request.request_id, None)
                if request.request_id
                else None
            )
            if future is not None and not future.done():
                future.set_result(bool(request.allowed))
            # 会话级允许：加入本会话工具集合（不持久化）
            if request.session_allow and request.tool_name:
                self._session_allowed_tools.add(request.tool_name)
            await self._emit(BackendEvent(type="modal_request", modal=None))
            return True
        # 用户问答响应
        if request.type == "question_response":
            if request.request_id in self._question_requests:
                answer: str | dict[Any, Any] = request.answer or ""
                # 尝试解析 JSON 格式的多选答案
                try:
                    parsed = json.loads(answer) if isinstance(answer, str) else answer
                    if isinstance(parsed, dict):
                        answer = parsed
                except (json.JSONDecodeError, TypeError):
                    pass
                question_future = (
                    self._question_requests.pop(request.request_id, None)
                    if request.request_id
                    else None
                )
                if question_future is not None and not question_future.done():
                    question_future.set_result(answer)
            await self._emit(BackendEvent(type="modal_request", modal=None))
            return True
        # 列出会话
        if request.type == "list_sessions":
            await self._handle_list_sessions()
            return True
        from illusion.config.i18n import t as _t

        # 选择命令
        if request.type == "select_command":
            session = self._resolve_session(request.session_id)
            if session is not None:
                if session.busy:
                    # 行任务进行中不接受选择器拉取：本通道的错误反馈若补发
                    # line_complete 会误清进行中回合的 busy（输入闸此前已拦）
                    await self._emit_command_error(
                        _t("session_busy"),
                        session_id=session.session_id,
                        finish=False,
                    )
                    return True
                await self._handle_select_command(request.command or "", session)
            return True
        # 应用选择命令（按会话隔离，fire-and-forget，不阻塞主循环）
        if request.type == "apply_select_command":
            session = self._resolve_session(request.session_id)
            if session is None:
                return True
            if session.busy:
                # 与 select_command 同口：busy 反馈走 toast，不写入转录
                await self._emit_command_error(
                    _t("session_busy"),
                    session_id=session.session_id,
                    finish=False,
                )
                return True
            session.busy = True
            self._spawn_session_line(
                session,
                self._apply_select_command(
                    session,
                    request.command or "",
                    request.value or "",
                    request_id=getattr(request, "request_id", None),
                ),
            )
            return True
        # agent 向导
        if request.type == "agent_wizard_init":
            await self._handle_agent_wizard_init(request)
            return True
        if request.type == "agent_wizard_submit":
            await self._handle_agent_wizard_submit(request)
            return True
        if request.type == "agent_generate_request":
            await self._handle_agent_generate_request(request)
            return True
        # GoalBar 状态栏操作（pause/resume/edit/clear；terminal 走 /goal 命令）
        if request.type == "goal_action":
            await self._handle_goal_action(request)
            return True
        # 未知请求类型
        if request.type != "submit_line":
            await self._emit(
                BackendEvent(type="error", message=f"Unknown request type: {request.type}")
            )
            return True
        # 插件面板是 Web 启停写入口。旧式命令须在会话回退前处理。
        line = (request.line or "").strip()
        if not request.treat_as_text and is_plugin_toggle_command(line):
            await self._web_api.reject_legacy_plugin_toggle(request)
            return True
        # 提交行（按会话隔离，fire-and-forget，不阻塞主循环）
        session = self._resolve_session(request.session_id)
        if session is None:
            return True
        if not line and not request.images:
            return True
        if session.busy or session.stopping:
            if len(session.pending_inputs) >= MAX_PENDING_INPUTS:
                from illusion.config.i18n import t as _t

                await self._emit_command_error(
                    _t("queue_full", max=MAX_PENDING_INPUTS),
                    session_id=session.session_id,
                    finish=False,
                )
                return True
            queued = self._make_queued_input(request, immediate=request.delivery == "now")
            if request.delivery == "now":
                # 立即发送排到已有立即项之后，随后中断当前回合并消费队首
                self._insert_immediate_input(session, queued)
                if session.busy and not session.stopping:
                    self._create_background_task(
                        self._preempt_active_line(session, expected_task=session.active_line_task)
                    )
            else:
                session.pending_inputs.append(queued)
                await self._emit_queue(session)
            return True
        session.busy = True
        # 文本通道仅跳过内置命令分派；资源、引用、转录与队列提交使用相同入口。
        session.current_request_id = request.request_id or None
        self._spawn_session_line(
            session, self._process_line(
                session, line, treat_as_text=bool(request.treat_as_text) or bool(request.images),
                images=request.images,
            ),
        )
        return True

    def _make_queued_input(self, request: FrontendRequest, immediate: bool = False) -> QueuedInput:
        """由提交请求构造队列项。"""
        return QueuedInput(
            id=f"q-{uuid4().hex[:12]}",
            line=(request.line or "").strip(),
            images=list(request.images or []),
            treat_as_text=bool(request.treat_as_text) or bool(request.images),
            request_id=request.request_id,
            immediate=immediate,
        )

    def _insert_immediate_input(self, session: SessionRuntime, item: QueuedInput) -> None:
        """把立即发送项插到已有序立即项之后、普通排队项之前，保持先后顺序。"""
        item.immediate = True
        index = 0
        while index < len(session.pending_inputs) and session.pending_inputs[index].immediate:
            index += 1
        session.pending_inputs.insert(index, item)

    def _queue_payload(self, session: SessionRuntime) -> list[dict[str, Any]]:
        """序列化会话待发送队列（不含图片 base64 数据）。"""
        items: list[dict[str, Any]] = []
        for item in session.pending_inputs:
            if item.immediate:
                continue
            items.append({
                "id": item.id,
                "text": item.line,
                "request_id": item.request_id or "",
                "images": [
                    {
                        "id": image.id,
                        "filename": image.filename,
                        "mime": image.mime,
                        "size": image.size,
                    }
                    for image in item.images
                ],
            })
        return items

    async def _emit_queue(self, session: SessionRuntime) -> None:
        """推送会话待发送队列快照。"""
        await self._emit(
            BackendEvent(type="web_queue", web_queue=self._queue_payload(session)),
            session_id=session.session_id,
        )

    async def _handle_queue_action(self, request: FrontendRequest) -> None:
        """处理待发送队列操作：删除队列项或立即发送指定项。"""
        from illusion.config.i18n import t as _t

        session = self._resolve_session(request.session_id)
        if session is None:
            return
        action = request.queue_action or ""
        item_id = request.queue_item_id or ""

        async def _emit_result(success: bool, error: str | None = None) -> None:
            await self._emit(
                BackendEvent(
                    type="web_queue_action_result",
                    queue_action=action,
                    queue_item_id=item_id,
                    success=success,
                    error=error,
                ),
                session_id=session.session_id,
            )

        index = next(
            (i for i, item in enumerate(session.pending_inputs) if item.id == item_id),
            -1,
        )
        if index < 0 or action not in ("remove", "send_now"):
            await self._emit_queue(session)
            await _emit_result(False, _t("queue_item_not_found" if index < 0 else "queue_action_invalid"))
            return
        if action == "remove":
            session.pending_inputs.pop(index)
            await self._emit_queue(session)
            await _emit_result(True)
            return
        # send_now：标记为立即项并排到已有立即项之后，占有会话时中断当前回合
        item = session.pending_inputs.pop(index)
        self._insert_immediate_input(session, item)
        await _emit_result(True)
        if session.busy:
            if not session.stopping:
                self._create_background_task(
                    self._preempt_active_line(session, expected_task=session.active_line_task)
                )
        else:
            self._schedule_followup(session)

    async def _preempt_active_line(
        self, session: SessionRuntime, *, expected_task: asyncio.Task[Any] | None = None
    ) -> None:
        """中断当前回合并立即消费队首输入（不发停止提示）。"""
        from illusion.ui.runtime import stop_session_work

        if session.stopping:
            return
        if expected_task is None:
            # 发起抢占时无独立行任务占用（如 cron 委托回合）：不抢占之后可能开启的新行
            if not session.busy:
                self._schedule_followup(session)
            return
        # 发起抢占时记录的回合已结束或已被替换：后续队列由正常收尾流程消费
        if session.active_line_task is not expected_task:
            if not session.busy:
                self._schedule_followup(session)
            return
        # 当前回合已结束（正在收尾）：直接按队列顺序消费
        if not session.busy:
            self._schedule_followup(session)
            return
        session.stopping = True
        try:
            await stop_session_work(
                session.engine,
                session.bundle,
                session.active_line_task,
                session_ids=[session.session_id],
                pause_goal=False,
            )
            session.busy = False
            await self._update_phase(session, "idle")
            await self._emit(
                BackendEvent(type="modal_request", modal=None),
                session_id=session.session_id,
            )
            await self._emit(
                BackendEvent(type="state_snapshot", state=self._session_state_payload(session)),
                session_id=session.session_id,
            )
            await self._emit(self._status_snapshot())
            await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))
            await self._emit(
                BackendEvent(type="line_complete"),
                session_id=session.session_id,
            )
            await self._push_sessions()
        finally:
            session.stopping = False
        if session.pending_inputs and not session.busy:
            self._schedule_followup(session)

    async def _read_requests(self) -> None:
        """从 WebSocket 读取请求。"""
        while self._running:
            try:
                payload = await self._websocket.receive_text()
            except WebSocketDisconnect:
                self._ws_closed = True
                # 入队 shutdown 请求以唤醒主循环（可能正阻塞在 _request_queue.get()）
                await self._request_queue.put(FrontendRequest(type="shutdown"))
                await self._shutdown()
                return
            except (RuntimeError, OSError):
                self._ws_closed = True
                self._running = False
                log.warning("WebSocket read error, shutting down")
                await self._request_queue.put(FrontendRequest(type="shutdown"))
                return
            payload = payload.strip()
            if not payload:
                continue
            try:
                request = FrontendRequest.model_validate_json(payload)
                log.info("_read_requests: 解析请求 type=%s", request.type)
            except ValidationError as exc:  # 防御性协议处理
                log.warning("_read_requests: 请求解析失败: %s, payload=%s", exc, payload[:200])
                try:
                    raw = json.loads(payload)
                except ValueError:
                    raw = None
                if isinstance(raw, dict) and raw.get("type") == "web_plugin_toggle":
                    cwd = raw.get("cwd")
                    await self._web_api.emit_plugin_toggle_error(
                        f"Invalid plugin toggle request: {exc}", cwd if isinstance(cwd, str) else None,
                    )
                else:
                    await self._emit(
                        BackendEvent(type="error", message=f"Invalid request: {exc}"),
                        session_id=(raw.get("session_id") if isinstance(raw, dict) else None),
                    )
                continue

            # 立即解析模态对话框交互以避免死锁
            # 主循环在 _process_line() 中等待用户输入
            if request.type == "permission_response":
                if request.request_id in self._permission_requests:
                    self._permission_requests[request.request_id].set_result(bool(request.allowed))
                if request.session_allow and request.tool_name:
                    self._session_allowed_tools.add(request.tool_name)
                await self._emit(BackendEvent(type="modal_request", modal=None))
                continue
            if request.type == "stop":
                await self._stop_active_line(request.session_id)
                continue
            if request.type == "question_response":
                if request.request_id in self._question_requests:
                    self._question_requests[request.request_id].set_result(request.answer or "")
                await self._emit(BackendEvent(type="modal_request", modal=None))
                continue

            await self._request_queue.put(request)

    async def _make_render_event(self, session: SessionRuntime) -> Callable[[StreamEvent], Awaitable[None]]:
        """创建会话级流式事件渲染器。

        返回一个 _render_event 闭包，供 _process_line /
        _process_bg_completions 共用，消除重复代码并确保 TodoWrite/
        plan_mode_change 等事件处理一致。所有事件携带会话 ID，供前端
        按会话路由。

        Args:
            session: 目标会话运行时

        Returns:
            异步事件渲染函数
        """
        session_id = session.session_id

        async def _render_event(event: StreamEvent) -> None:
            """渲染流式事件。"""
            if not session.execution_dir:
                session.execution_dir = str(session_dir_for(
                    session.workspace_cwd or session.bundle.cwd, session_id,
                ))
            execution_dir = session.execution_dir
            # 模型请求从头重试：通知前端丢弃在途流片段，按重试输出重新展示
            if isinstance(event, AssistantStreamReset):
                await self._emit(
                    BackendEvent(type="assistant_reset"),
                    session_id=session_id,
                )
                return
            # 助手文本增量
            if isinstance(event, AssistantTextDelta):
                reasoning = getattr(event, "reasoning", None)
                await self._emit(
                    BackendEvent(
                        type="assistant_delta",
                        message=event.text,
                        reasoning=reasoning if reasoning else None,
                    ),
                    session_id=session_id,
                )
                return
            # 助手回合完成
            if isinstance(event, AssistantTurnComplete):
                reasoning = event.message.thinking_text
                cleaned = _strip_tool_previews(event.message.text.strip(), event.message.tool_uses)
                await self._emit(
                    BackendEvent(
                        type="assistant_complete",
                        message=cleaned,
                        reasoning=reasoning if reasoning else None,
                        # 该回合后是否跟随工具链：有 tool_use 则为中间步骤（true），
                        # 无 tool_use 则为最终答案（false，前端据此立即退出 busy）
                        tool_chain_follows=bool(event.message.tool_uses),
                        item=TranscriptItem(
                            role="assistant",
                            text=cleaned,
                            reasoning=reasoning if reasoning else None,
                        ),
                    ),
                    session_id=session_id,
                )
                # 任务完成 toast：仅在最终答案回合（不跟随工具链）且有实际
                # 内容时下发——中间步骤、空回复不打扰。后台 agent 恢复轮的
                # 最终答案同样经过此路径，用户离开时也能看到任务结果。
                if not event.message.tool_uses and cleaned:
                    from illusion.config.i18n import t as _t

                    self._create_background_task(
                        self._emit_toast(
                            "task_complete",
                            "success",
                            _t("toast_title_task_complete"),
                            cleaned,
                            session_id=session_id,
                        )
                    )
                await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))
                # 透传最新累积用量与反推值到前端
                if self._bundle is not None:
                    sync_app_state(session.bundle)
                    # 更新会话 meta（CheckpointStore 已在 query_engine 内每轮 append）
                    from illusion.ui.runtime import _update_session_meta
                    _update_session_meta(session.bundle)
                    # 刷新列表展示字段并推送：每轮回复完成后右栏的
                    # 上下文用量/输入输出/缓存分项随 web_sessions 即时更新，
                    # 不必等整轮行任务结束
                    self._refresh_session_display(session)
                    await self._push_sessions()
                return
            # 工具链开始
            if isinstance(event, ToolChainStarted):
                await self._update_phase(session, "tool_executing")
                await self._emit(
                    BackendEvent(type="tool_chain_started", tool_count=event.tool_count),
                    session_id=session_id,
                )
                return
            # 工具链完成
            if isinstance(event, ToolChainCompleted):
                await self._update_phase(session, "thinking")
                await self._emit(
                    BackendEvent(type="tool_chain_completed", phase="thinking"),
                    session_id=session_id,
                )
                return
            # 工具开始执行
            if isinstance(event, ToolExecutionStarted):
                tool_use_id = getattr(event, "tool_use_id", "") or ""
                if event.tool_input:
                    session.last_tool_inputs[event.tool_name] = event.tool_input
                # 只有 agent 工具需要右侧执行过程，其他工具不写侧车
                if tool_use_id and event.tool_name == "agent":
                    session.execution_tool_ids.add(tool_use_id)
                    if event.tool_input:
                        await self._buffer_execution_event(
                            execution_dir, tool_use_id,
                            {
                                "type": "start", "tool_name": event.tool_name,
                                "tool_input": event.tool_input,
                            },
                        )
                if tool_use_id and tool_use_id in session.emitted_tool_started_ids:
                    if event.tool_input:
                        await self._emit(
                            BackendEvent(
                                type="tool_input_updated",
                                tool_name=event.tool_name,
                                tool_input=event.tool_input,
                                tool_use_id=tool_use_id,
                            ),
                            session_id=session_id,
                        )
                    return
                if tool_use_id:
                    session.emitted_tool_started_ids.add(tool_use_id)
                await self._emit(
                    BackendEvent(
                        type="tool_started",
                        tool_name=event.tool_name,
                        tool_input=event.tool_input,
                        item=TranscriptItem(
                            role="tool",
                            tool_name=event.tool_name,
                            tool_input=event.tool_input if event.tool_input else None,
                            tool_use_id=tool_use_id or None,
                            text=f"{event.tool_name} {json.dumps(event.tool_input, ensure_ascii=True)}"
                            if event.tool_input
                            else event.tool_name,
                        ),
                    ),
                    session_id=session_id,
                )
                return
            # 工具进度消息（对称于 backend_host，转发为 tool_progress 事件）
            if isinstance(event, ToolProgressEvent):
                # 交互轮次内的进度走队列，由宿主写入侧车；
                # 后台轮次结束后的进度走引擎级 sink，两者不重复。
                if (event.tool_use_id and event.tool_use_id in session.execution_tool_ids
                    and event.progress_type not in {"file_content", "file_diff"}):
                    await self._buffer_execution_event(
                        execution_dir, event.tool_use_id,
                        {
                            "type": "progress", "message": event.message,
                            "progress_type": event.progress_type,
                        },
                    )
                await self._emit(
                    BackendEvent(
                        type="tool_progress",
                        tool_use_id=event.tool_use_id or None,
                        message=event.message,
                        progress_type=event.progress_type,
                    ),
                    session_id=session_id,
                )
                return
            # 工具执行完成
            if isinstance(event, ToolExecutionCompleted):
                tool_use_id = getattr(event, "tool_use_id", "") or ""
                if tool_use_id and tool_use_id in session.execution_tool_ids:
                    output = event.output
                    structured = {
                        key: value
                        for key, value in (event.structured_output or {}).items()
                        if key not in {"media_data"}
                    }
                    await self._buffer_execution_event(
                        execution_dir, tool_use_id,
                        {
                            "type": "result", "tool_name": event.tool_name,
                            "output": output, "is_error": event.is_error,
                            "structured_output": structured,
                        },
                    )
                    # 完成事件立即落盘，避免打开详情时缺最终结果
                    await self._flush_execution_key((str(execution_dir), tool_use_id))
                # 浏览器工具截图：附到转录项（聊天卡片渲染）并推送右栏画面帧
                # （浏览器回合结束展示事件）
                media = None
                meta = event.structured_output or {}
                if event.tool_name.startswith("browser_") and meta.get("media_category") == "image":
                    media = TranscriptMedia(
                        mime=str(meta.get("media_type", "image/jpeg")),
                        data=str(meta.get("media_data", "")),
                    )
                    if meta.get("media_data"):
                        self._create_background_task(self._emit(BackendEvent(
                            type="browser_frame",
                            frame={
                                "url": "",
                                "jpeg_base64": meta.get("media_data", ""),
                                "source": "tool",
                                "tool_name": event.tool_name,
                                # 截图来源 tab：多 tab 并存时前端按 tab 过滤，防串帧
                                "tab_id": str(meta.get("tab_id") or ""),
                            },
                        )))
                await self._emit(
                    BackendEvent(
                        type="tool_completed",
                        tool_name=event.tool_name,
                        output=event.output,
                        is_error=event.is_error,
                        tool_use_id=tool_use_id or None,
                        # 变更工具（edit_file/write_file）的增减行数等结构化数据：
                        # 与 backend_host（terminal）保持一致转发，前端工具气泡
                        # 与单轮变更卡片据此显示 +N/-M
                        structured_output=event.structured_output,
                        item=TranscriptItem(
                            role="tool_result",
                            text=event.output,
                            tool_name=event.tool_name,
                            is_error=event.is_error,
                            tool_use_id=tool_use_id or None,
                            media=media,
                        ),
                    ),
                    session_id=session_id,
                )
                # === Task/Todo 双向同步 ===
                # 仅 in_process_teammate 类型参与互通；同步后再发射快照保证前端看到一致状态
                _manager = get_task_manager()
                if event.tool_name in ("TodoWrite", "todo_write"):
                    tool_input = session.last_tool_inputs.get(event.tool_name, {})
                    todos = tool_input.get("todos") or []
                    if isinstance(todos, list):
                        todo_items = []
                        for item in todos:
                            if isinstance(item, dict):
                                todo_items.append(
                                    {
                                        "content": item.get("content", ""),
                                        "status": item.get("status", "pending"),
                                        "activeForm": item.get(
                                            "activeForm", item.get("content", "")
                                        ),
                                    }
                                )
                        if (
                            all(t.get("status") == "completed" for t in todo_items)
                            and len(todo_items) >= 1
                        ):
                            todo_items = []
                        await self._emit(
                            BackendEvent(type="todo_update", todo_items=todo_items),
                            session_id=session_id,
                        )
                await self._emit(BackendEvent.tasks_snapshot(_manager.list_tasks()))
                await self._emit(self._status_snapshot())
                # 计划相关工具完成时发送 plan_mode_change 事件
                # （仅 enter_plan_mode / exit_plan_mode 两个工具存在）
                if event.tool_name in ("enter_plan_mode", "exit_plan_mode"):
                    raw_mode = session.engine.permission_checker.effective_mode.value
                    formatted_mode = format_permission_mode(raw_mode)
                    session.bundle.app_state.set(permission_mode=raw_mode)
                    await self._emit(
                        BackendEvent(type="plan_mode_change", plan_mode=formatted_mode),
                        session_id=session_id,
                    )
                    await self._emit(self._status_snapshot())
                return
            # 错误事件
            if isinstance(event, ErrorEvent):
                if session.current_line_is_command:
                    # 斜杠命令的执行反馈属于即时告知信息，走 toast 通道，
                    # 不把 error: 前缀的提示写进主会话持久记录
                    await self._emit_command_error(
                        event.message, session_id=session_id, finish=False
                    )
                    return
                if event.retry_exhausted:
                    # 自动重试耗尽：失败原因改发常驻 toast（前端无消失时限，
                    # 用户手动关闭才消失），不再写入主聊天转录
                    await self._emit(
                        BackendEvent(
                            type="web_retry_failed",
                            message=event.message,
                        ),
                        session_id=session_id,
                    )
                    return
                # 行级失败标记：前端据此把本行记为终止轮（过程块保持展开）；
                # 正常状态消息（StatusEvent）不会下发该事件
                await self._emit(
                    BackendEvent(type="web_line_failed", message=event.message),
                    session_id=session_id,
                )
                await self._emit(
                    BackendEvent(
                        type="transcript_item",
                        item=TranscriptItem(role="system", text=event.message),
                    ),
                    session_id=session_id,
                )
                return
            # 状态事件
            if isinstance(event, StatusEvent):
                if event.bg_agent:
                    await self._emit(
                        BackendEvent(type="bg_agent_status", message=event.message),
                        session_id=session_id,
                    )
                elif event.retry_attempt is not None:
                    # 模型请求重试进度：结构化事件驱动思考指示器
                    # （思考中→重连中...N/10），重试噪声不写进主聊天转录
                    await self._emit(
                        BackendEvent(
                            type="web_retry_status",
                            retry_status={
                                "attempt": event.retry_attempt,
                                "max": event.retry_max or event.retry_attempt,
                                "message": event.message,
                            },
                        ),
                        session_id=session_id,
                    )
                elif event.presentation == "toast":
                    # 压缩等过程状态走 toast，不写入主聊天转录
                    await self._emit(status_toast_event(event), session_id=session_id)
                else:
                    await self._emit(
                        BackendEvent(
                            type="transcript_item",
                            item=TranscriptItem(role="system", text=event.message),
                        ),
                        session_id=session_id,
                    )
                return
            # 压缩生命周期：结构化状态驱动思考指示器，同时发 toast
            if isinstance(event, CompactionStatusEvent):
                for backend_event in compaction_status_events(event):
                    await self._emit(backend_event, session_id=session_id)
                if event.stage == "finished":
                    # 压缩成功：真实锚点已失效，立即回推会话状态让 UI 切到估算口径
                    sync_app_state(session.bundle)
                    await self._emit(
                        BackendEvent(
                            type="state_snapshot",
                            state=self._session_state_payload(session),
                        ),
                        session_id=session_id,
                    )
                return
            # goal 轮次生命周期：结构化事件（web 端 toast 呈现，不进转录）。
            # 附带后端本地化的 message：toast 文案完全由后端 i18n 生成，
            # 前端直接展示，避免浏览器语言/前端字符串副本影响显示。
            if isinstance(event, GoalStatusEvent):
                await self._emit(
                    BackendEvent(
                        type="goal_status",
                        goal_status={
                            "kind": event.kind,
                            "iteration": event.iteration,
                            "reason": event.reason,
                            "message": event.message or _goal_status_message(event),
                        },
                    ),
                    session_id=session_id,
                )
                return

        return _render_event

    def _schedule_followup(self, session: SessionRuntime) -> None:
        """空闲时调度下一项工作：待处理用户输入优先，其次自动工作。"""
        if session.busy or session.stopping or self._bundle is None:
            return
        if session.pending_inputs:
            queued = session.pending_inputs.pop(0)
            session.busy = True
            session.current_request_id = queued.request_id or None
            self._create_background_task(self._emit_queue(session))
            self._spawn_session_line(
                session,
                self._process_line(
                    session,
                    queued.line,
                    treat_as_text=queued.treat_as_text or bool(queued.images),
                    images=queued.images,
                ),
            )
            return
        self._create_background_task(self._auto_work(session))

    async def _auto_work(self, session: SessionRuntime) -> None:
        """执行一项自动工作，结束后继续调度直到没有待处理项。"""
        if session.busy or session.stopping:
            return
        session.busy = True
        session.active_line_task = asyncio.current_task()
        cancelled = False
        did_work = False
        try:
            driver = SessionDriver(session.engine)
            announced_kind = driver.pending_kind()
            if announced_kind is not None:
                await self._emit_auto_line_started(session, announced_kind)
            work = await driver.next_work()
            if work is None:
                if announced_kind is not None:
                    # 宣告后工作未成立（如 goal 验证期间目标被暂停/清除）：
                    # 清理等待指示并收尾，避免前端运行态悬空。
                    if announced_kind == "goal":
                        await self._emit(
                            BackendEvent(type="goal_status", goal_status={"kind": "idle"}),
                            session_id=session.session_id,
                        )
                    await self._finish_session_line(session)
            else:
                did_work = True
                if announced_kind is None:
                    # 预判与准备之间的竞态（如准备期间出现完成通知）补发信号
                    await self._emit_auto_line_started(session, work.kind)
                if work.kind == "background":
                    await self._process_bg_completions(session)
                else:
                    await self._process_goal_work(session, work)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            log.exception("会话 %s 自动回合执行出错", session.session_id)
            await self._update_phase(session, "idle")
            await self._emit(
                BackendEvent(type="error", message="Internal error, please retry"),
                session_id=session.session_id,
            )
            await self._emit(BackendEvent(type="line_complete"), session_id=session.session_id)
            await self._push_sessions()
        finally:
            # 自动回合可能在 _finish_session_line 释放 busy 后被用户回合接管；
            # 仅当当前任务仍持有会话时清理状态并继续调度，避免并发回合
            owns_session = session.active_line_task is asyncio.current_task()
            if owns_session:
                session.active_line_task = None
                session.busy = False
            tracker = getattr(session.engine, "_background_tracker", None)
            has_completions = bool(tracker is not None and tracker.has_completions())
            if (
                owns_session
                and (did_work or session.pending_inputs or has_completions)
                and not cancelled
                and not session.stopping
            ):
                self._schedule_followup(session)

    async def _emit_auto_line_started(
        self, session: SessionRuntime, kind: Literal["background", "goal"]
    ) -> None:
        """下发后端发起行的运行态信号（line_started + goal 等待文案）。

        自动工作（后台完成恢复 / goal 续跑）没有用户提交事件可驱动
        前端进入运行态；在工作准备（goal 验证）与模型请求等待前先
        下发 line_started，与收尾的 line_complete 成对。

        Args:
            session: 目标会话运行时
            kind: 自动工作类型（background / goal）
        """
        await self._update_phase(session, "thinking")
        await self._emit(
            BackendEvent(type="line_started"),
            session_id=session.session_id,
        )
        if kind != "goal":
            return
        service = getattr(session.engine, "goal_service", None)
        record = service.record if service is not None else None
        if record is None:
            return
        status_kind = (
            "starting"
            if record.continuations == 0 and record.last_verification is None
            else "verifying"
        )
        await self._emit(
            BackendEvent(
                type="goal_status",
                goal_status={
                    "kind": status_kind,
                    "message": _goal_status_message(GoalStatusEvent(kind=status_kind)),
                },
            ),
            session_id=session.session_id,
        )

    async def _process_bg_completions(self, session: SessionRuntime) -> bool:
        """处理积压的后台完成通知，不新增用户输入。

        Args:
            session: 目标会话运行时
        """
        # 后台完成处理属对话流，清除上一行的命令标志
        session.current_line_is_command = False
        assert self._bundle is not None
        session.emitted_tool_started_ids.clear()
        session.execution_tool_ids.clear()

        async def _print_system(message: str) -> None:
            """打印系统消息。"""
            await self._emit(
                BackendEvent(type="transcript_item", item=TranscriptItem(role="system", text=message)),
                session_id=session.session_id,
            )

        _render_event = await self._make_render_event(session)
        await handle_background_completions(
            session.bundle,
            print_system=_print_system,
            render_event=_render_event,
        )
        await self._finish_session_line(session)
        return True

    async def _process_goal_work(self, session: SessionRuntime, work: SessionWork) -> None:
        """执行一次 goal 续跑工作并完成会话收尾。"""
        assert self._bundle is not None
        session.current_line_is_command = False
        session.emitted_tool_started_ids.clear()
        session.execution_tool_ids.clear()

        async def _print_system(message: str) -> None:
            await self._emit(
                BackendEvent(type="transcript_item", item=TranscriptItem(role="system", text=message)),
                session_id=session.session_id,
            )

        _render_event = await self._make_render_event(session)
        await handle_goal_work(
            session.bundle,
            work,
            print_system=_print_system,
            render_event=_render_event,
        )
        await self._finish_session_line(session)

    async def _finish_session_line(self, session: SessionRuntime) -> None:
        """收尾一轮会话行处理（状态快照 + 列表刷新 + line_complete）。

        先复位 session.busy 再发 line_complete——前端收到 line_complete 后
        可能立即发起下一次请求（如重新生成的自动重发、连续撤销），若
        busy 尚未复位，新提交会进入待发送队列而非立即执行。
        line_complete 提前后 busy 在回合结束瞬间释放，其余收尾事件
        （列表刷新/状态快照）随后发送，顺序无副作用。
        """
        # 绑定自动标题完成回调。后台标题任务约数秒后才完成，远晚于
        # 本方法执行，保证标题一生成即刷新侧边栏，不必等下一轮。
        if getattr(session.engine, "_title_on_generated", None) is None:
            async def _on_title_generated(_title: str) -> None:
                sr = self._sessions.get(session.session_id)
                if sr is None:
                    return
                if _title:
                    self._refresh_session_display(sr)
                await self._push_sessions()
            session.engine._title_on_generated = _on_title_generated
        # 清 busy 再推送：避免列表推送携带过期的 busy=true，
        # （前端以本地事件为准实时更新运行态，此处推送仅作兜底同步）
        session.busy = False
        await self._emit(BackendEvent(type="line_complete"), session_id=session.session_id)
        await self._update_phase(session, "idle")
        self._refresh_session_display(session)
        await self._push_sessions()
        await self._emit(self._status_snapshot())
        await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))

    def _refresh_session_after_submit(self, session: SessionRuntime, line: str) -> None:
        """提交消息后立即刷新会话列表显示字段并推送。

        引擎在 submit_message 时才把 user 消息写入 messages，而列表推送
        需要发生在这之前（新会话提交后应立刻出现在侧栏）。此时
        _refresh_session_display 因引擎无消息会判定为空会话，故对尚无
        摘要的新会话手动写入显示字段；已有内容的会话由后续
        assistant_complete / 行结束的常规刷新接管。

        Args:
            session: 目标会话运行时
            line: 用户提交的文本
        """
        if not session.summary:
            session.summary = line.strip()[:80]
            session.turn_count = 1
            session.message_count = 1
            ts = time.strftime("%m/%d %H:%M", time.localtime(session.created_at))
            session.label = f"{ts}  1轮  {session.summary}"
        self._create_background_task(self._push_sessions())

    async def _process_line(
        self,
        session: SessionRuntime,
        line: str,
        *,
        transcript_line: str | None = None,
        collect_output: list[str] | None = None,
        treat_as_text: bool = False,
        images: list[ImageAttachment] | None = None,
    ) -> bool:
        """处理用户输入的行内容（会话隔离）。

        Args:
            session: 目标会话运行时
            line: 用户输入的行
            transcript_line: 指定转录显示文本；默认显示用户原文，普通内置指令静默
            collect_output: 非 None 时收集最终助手文本（cron 委托执行回传用）
            treat_as_text: 用户文本通道，跳过内置指令分派

        Returns:
            bool: 是否继续会话（始终 True，web 端退出由 shutdown 请求控制）
        """
        assert session.bundle is not None
        # 清除上一轮的工具调用去重记录
        session.emitted_tool_started_ids.clear()
        session.execution_tool_ids.clear()
        # 更新会话阶段为思考中
        await self._update_phase(session, "thinking")
        # 文本通道（含重新生成）不执行内置命令；已注册动态资源也属于真实用户消息。
        parsed_cmd = None if treat_as_text else session.bundle.commands.lookup(line)
        # 标记本行是否斜杠命令：行内 ErrorEvent 据此改走 toast 通道。
        # /goal 命令行属于对话流操作，其行内错误持久化到转录而非 toast
        is_command_line = parsed_cmd is not None
        if parsed_cmd is not None and parsed_cmd[0].name == "goal":
            is_command_line = False
        session.current_line_is_command = is_command_line
        is_goal_create = False
        if parsed_cmd is not None and parsed_cmd[0].name == "goal":
            from illusion.commands.goal import is_goal_create_args

            is_goal_create = is_goal_create_args(parsed_cmd[1])
        async def _emit_user(references: SlashReferences) -> None:
            # 命令产物标记：按命令注册表判定而非文本前缀——用户消息也可能以
            # / 开头，前缀判断会误吞真实消息。cron 委托场景 line 为任务 prompt
            # （非命令），因此 is_command=False。/goal 创建命令原文作为真实
            # user 消息入库（record_goal_command），转录不打命令产物标记
            await self._emit(
                BackendEvent(
                    type="transcript_item",
                    item=TranscriptItem(
                        role="user",
                        text=transcript_line or line,
                        is_command=parsed_cmd is not None and not is_goal_create,
                        slash_references=references,
                        images=images or [],
                    ),
                ),
                session_id=session.session_id,
            )
            # 提交即刷新列表：新会话立即出现在侧栏（label 带摘要），
            # 不必等行任务结束才推送
            self._refresh_session_after_submit(session, line or ("[Image attachment]" if images else line))

        if parsed_cmd is not None and (transcript_line is not None or is_goal_create):
            await _emit_user({})

        async def _print_system(message: str) -> None:
            """打印系统消息。"""
            await self._emit(
                BackendEvent(
                    type="transcript_item", item=TranscriptItem(role="system", text=message)
                ),
                session_id=session.session_id,
            )

        # 复用会话级的事件渲染器（含 TodoWrite/plan_mode_change 处理）
        _render_event = await self._make_render_event(session)
        # cron 委托执行时收集最终助手文本作为回传的 stdout
        if collect_output is not None:
            _inner_render = _render_event

            async def _render_with_collect(ev: Any) -> None:
                if isinstance(ev, AssistantTextDelta):
                    collect_output.append(ev.text or "")
                await _inner_render(ev)

            _render_event = _render_with_collect

        async def _replay_transcript_item(item: dict[str, Any]) -> None:
            """重播 transcript_item。"""
            await self._emit(
                BackendEvent(type="transcript_item", item=TranscriptItem(**item)),
                session_id=session.session_id,
            )

        async def _clear_output() -> None:
            """清空输出。"""
            await self._emit(BackendEvent(type="clear_transcript"), session_id=session.session_id)

        async def _command_result_emitter(
            message: str, result_type: str, suppress_toast: bool = False
        ) -> None:
            """发射指令结果事件。"""
            data: dict[str, Any] = {
                "message": message,
                "type": result_type,
                "suppress_toast": suppress_toast,
            }
            # 回传当前请求的 ID（用于前端精确匹配响应）
            req_id = session.current_request_id
            if req_id:
                data["request_id"] = req_id
                session.current_request_id = None  # 消费后清除，避免泄漏到后续事件
            await self._emit(
                BackendEvent(
                    type="command_result",
                    command_result_data=data,
                ),
                session_id=session.session_id,
            )

        async def _replace_transcript_items(items: list[dict[str, Any]]) -> None:
            """替换转录项列表（一次性清空并替换，避免 Ink Static 重复渲染）。"""
            transcript_items = [TranscriptItem(**item) for item in items]
            await self._emit(
                BackendEvent(type="replace_transcript", items=transcript_items),
                session_id=session.session_id,
            )

        async def _rewind_restored(text: str, restored_images: list[dict[str, Any]]) -> None:
            """恢复被回退的用户正文与图片快照。"""
            await self._emit(
                BackendEvent(type="session_rewind", restored_text=text,
                             restored_images=[ImageAttachment.model_validate(i) for i in restored_images]),
                session_id=session.session_id,
            )

        attachment = _WEB_ELEMENTS_TAIL.search(line)
        await handle_line(
            session.bundle,
            line,
            slash_input_end=attachment.start() if attachment else None,
            user_submission_emitter=_emit_user,
            print_system=_print_system,
            render_event=_render_event,
            clear_output=_clear_output,
            replay_transcript_item=_replay_transcript_item,
            command_result_emitter=_command_result_emitter,
            replace_transcript_items=_replace_transcript_items,
            rewind_images_emitter=_rewind_restored,
            images=images,
            treat_as_text=treat_as_text,
        )

        await self._finish_session_line(session)
        return True

    # === cron 委托执行（指定会话执行的 cron 任务由本地会话接管） ===

    async def _cron_delegation_poll(self) -> None:
        """周期领取 cron 委托任务并在本地会话中执行。

        与 cron 守护进程的轮询拉取协议：每 3s 领取一次，领取到任务后在
        目标会话中执行（busy 转化、会话列表刷新天然同步），执行完上报结果。
        守护进程未运行时静默跳过（任务由守护进程回退为子进程执行）。
        """
        from illusion.services.cron_delegation import claim_delegated_job

        while self._running and not self._ws_closed:
            try:
                job = await claim_delegated_job()
                if job is not None:
                    await self._run_delegated_cron_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cron 委托拉取/执行异常")
            await asyncio.sleep(3.0)

    async def _materialize_session(self, session_id: str, cwd: str | None = None) -> SessionRuntime | None:
        """从磁盘惰性恢复会话运行时（web_restore_session 同一创建路径）。

        会话在内存中则直接返回；磁盘上不存在（meta 缺失）返回 None。
        目标工作区由 cwd 指定（前端会话条目携带），缺省时按内存/注册表
        扫描定位；定位到的工作区 bundle 不存在时懒构建。

        Args:
            session_id: 目标会话 ID
            cwd: 会话所属工作区目录（可选，优先信任前端携带值）

        Returns:
            SessionRuntime | None: 会话运行时；不存在时返回 None
        """
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        from illusion.services.session_storage import read_meta

        target_cwd = cwd or self._locate_session_workspace(session_id)
        if target_cwd is None:
            return None
        meta = read_meta(target_cwd, session_id)
        if not meta:
            return None
        bundle = await self._get_or_build_bundle(target_cwd)
        engine = build_session_engine(
            bundle,
            session_id,
            permission_prompt=self._make_permission_prompt(session_id),
            ask_user_prompt=self._make_ask_user_prompt(session_id),
            plan_approval_prompt=self._make_plan_approval_prompt(session_id),
        )
        from illusion.ui.runtime import build_session_bundle

        session = SessionRuntime(
            session_id=session_id,
            bundle=build_session_bundle(bundle, session_id, engine),
            workspace_cwd=bundle.cwd,
        )
        self._sessions[session_id] = session
        self._bind_progress_sink(session)
        self._maybe_evict_sessions()
        return session

    async def _buffer_execution_event(
        self, execution_dir: str, tool_use_id: str, event: dict[str, Any],
    ) -> None:
        """把过程事件写入内存缓冲，达到批次后一次性落盘。"""
        key = (str(execution_dir), tool_use_id)
        buffer = self._execution_buffers.setdefault(key, [])
        buffer.append(event)
        if len(buffer) >= 64:
            await self._flush_execution_key(key)

    async def _flush_execution_key(self, key: tuple[str, str]) -> None:
        events = self._execution_buffers.pop(key, None)
        if events:
            await asyncio.to_thread(record_events, key[0], key[1], events)

    async def flush_execution_buffers(self) -> None:
        """立即落盘所有缓冲，供打开执行详情前读取完整过程。"""
        for key in list(self._execution_buffers):
            await self._flush_execution_key(key)
        # 引擎级 sink 维护自己的缓冲（后台 Agent 进度）
        for session in list(self._sessions.values()):
            await flush_execution_progress(session.engine)

    def _bind_progress_sink(self, session: SessionRuntime) -> None:
        """为会话引擎注入轮次结束后的进度接收器。

        后台 agent 在父轮次返回后仍会产出思考与工具输出；此时
        progress_queue 已清理，宿主直接持久化并推送，右栏可持续回看。
        """
        session_id = session.session_id
        listeners = getattr(self, "_execution_listeners", None)
        if listeners is None:
            listeners = {}
            self._execution_listeners = listeners
        if session_id in listeners:
            return
        if not session.execution_dir:
            session.execution_dir = str(session_dir_for(
                session.workspace_cwd or session.bundle.cwd, session_id,
            ))

        async def _listener(tool_use_id: str, message: str, progress_type: str) -> None:
            """引擎 sink 持久化后，宿主只负责实时推送。"""
            if not tool_use_id:
                return
            await self._emit(
                BackendEvent(
                    type="tool_progress", tool_use_id=tool_use_id,
                    message=message, progress_type=progress_type,
                ),
                session_id=session_id,
            )

        add_execution_progress_listener(session.execution_dir, _listener)
        listeners[session_id] = (session.execution_dir, _listener)

    def _unbind_progress_listener(self, session_id: str) -> None:
        """移除本宿主为会话注册的实时监听器，避免重连泄漏。"""
        listeners = getattr(self, "_execution_listeners", {})
        entry = listeners.pop(session_id, None)
        if entry is not None:
            remove_execution_progress_listener(entry[0], entry[1])

    async def _run_delegated_cron_job(self, job: dict[str, Any]) -> None:
        """在目标会话中执行委托的 cron 任务。

        - 目标会话所属工作区与 job.cwd 不一致时回报 not_supported（守护
          进程重新入队或回退子进程）；多目录空间下按会话实际所属工作区
          匹配，而非 Web 进程的全局工作目录
        - 目标会话不在内存时从磁盘惰性恢复（跨工作区定位）；不存在回报 error
        - 会话 busy（用户正在使用）时等待空闲（上限 60s）
        - 执行走 _run_session_line（busy 转化 + 完成清理 + _push_sessions
          列表刷新），执行完上报结果

        Args:
            job: 委托任务字典（含 id/session_id/prompt/cwd）
        """
        from illusion.services.cron_delegation import report_delegated_result

        if self._bundle is None:
            return
        job_id = str(job.get("id", ""))
        job_cwd = os.path.normcase(os.path.normpath(str(job.get("cwd") or "")))
        target_sid = str(job.get("session_id") or "").strip()
        prompt = str(job.get("prompt") or "").strip()
        started_at = _now_local()

        # 定位目标会话所属工作区（内存优先，注册表磁盘扫描兜底）
        owner_cwd = self._locate_session_workspace(target_sid)
        if owner_cwd is None:
            log.warning("cron 委托目标会话不存在: id=%s session=%s", job_id, target_sid)
            await report_delegated_result(job_id, {
                "status": "error",
                "returncode": -1,
                "stdout": "",
                "stderr": f"Session not found: {target_sid}",
            })
            return
        if job_cwd != os.path.normcase(os.path.normpath(owner_cwd)):
            log.info(
                "cron 委托任务与会话所属工作区不匹配，回报 not_supported: id=%s target=%s owner=%s",
                job_id, job_cwd, owner_cwd,
            )
            await report_delegated_result(job_id, {"status": "not_supported"})
            return

        session = await self._materialize_session(target_sid, owner_cwd)
        if session is None:
            log.warning("cron 委托目标会话物化失败: id=%s session=%s", job_id, target_sid)
            await report_delegated_result(job_id, {
                "status": "error",
                "returncode": -1,
                "stdout": "",
                "stderr": f"Session not found: {target_sid}",
            })
            return

        # 等待会话空闲（用户正在使用时排队，上限 60s）
        waited = 0
        while session.busy and waited < 60:
            await asyncio.sleep(1.0)
            waited += 1
        if session.busy:
            log.warning("cron 委托任务等待会话空闲超时: id=%s", job_id)
            await report_delegated_result(job_id, {
                "status": "error",
                "returncode": -1,
                "stdout": "",
                "stderr": "Session busy timeout",
            })
            return

        # 执行：走 _run_session_line（busy 转化 + 异常兜底 + 完成清理 +
        # _push_sessions 列表刷新），收集助手文本作为回传的 stdout
        session.busy = True
        collected: list[str] = []
        try:
            display = f"[cron] {prompt[:60]}"
            await self._run_session_line(
                session,
                self._process_line(
                    session,
                    prompt,
                    transcript_line=display,
                    collect_output=collected,
                ),
                schedule_followup=False,
            )
            session.busy = True
            await self._drive_session_until_idle_collect(session, collected)
            result: dict[str, Any] = {
                "status": "success",
                "returncode": 0,
                "stdout": "".join(collected),
                "stderr": "",
            }
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cron 委托任务执行异常: id=%s", job_id)
            result = {
                "status": "error",
                "returncode": -1,
                "stdout": "".join(collected),
                "stderr": "Internal error while executing delegated cron job",
            }
        finally:
            session.busy = False
            self._create_background_task(self._push_sessions())
            if session.pending_inputs and not session.stopping:
                self._schedule_followup(session)
        result["started_at"] = started_at.isoformat()
        result["ended_at"] = _now_local().isoformat()
        await report_delegated_result(job_id, result)

    async def _drive_session_until_idle_collect(
        self, session: SessionRuntime, collected: list[str]
    ) -> None:
        """cron 委托：循环处理后台通知与 goal 续跑并收集最终文本。"""
        from illusion.ui.runtime import drive_session_until_idle

        base_render = await self._make_render_event(session)

        async def _render_collect(ev: Any) -> None:
            if isinstance(ev, AssistantTextDelta):
                collected.append(ev.text or "")
            await base_render(ev)

        async def _print_system(message: str) -> None:
            await self._emit(
                BackendEvent(type="transcript_item", item=TranscriptItem(role="system", text=message)),
                session_id=session.session_id,
            )

        await drive_session_until_idle(
            session.bundle,
            print_system=_print_system,
            render_event=_render_collect,
        )

    async def _handle_rewind_message_selected(self, session: SessionRuntime, value: str) -> bool:
        """rewind 第一步：用户选择了要回退的消息，弹出模式选择。"""
        if self._bundle is None:
            return True
        try:
            target_idx = int(value)
        except ValueError:
            return True
        session.rewind_target_idx = target_idx
        state = session.bundle.app_state.get()
        zh = str(state.ui_language or "zh-CN").lower().startswith("zh")
        options = [
            {
                "value": "both",
                "label": "回退代码与对话" if zh else "Rewind code & conversation",
                "description": "撤销文件修改并移除对话"
                if zh
                else "Revert files and remove conversation",
            },
            {
                "value": "conversation",
                "label": "仅回退对话" if zh else "Rewind conversation only",
                "description": "只移除对话，保留文件修改"
                if zh
                else "Remove conversation, keep files",
            },
            {
                "value": "code",
                "label": "仅回退代码" if zh else "Rewind code only",
                "description": "只撤销文件修改，保留对话"
                if zh
                else "Revert files, keep conversation",
            },
        ]
        await self._emit(
            BackendEvent(
                type="select_request",
                modal={
                    "kind": "select",
                    "title": "回退方式" if zh else "Rewind mode",
                    "command": "rewind_mode",
                },
                select_options=options,
            ),
            session_id=session.session_id,
        )
        return True

    async def _handle_rewind_mode_selected(self, session: SessionRuntime, value: str) -> bool:
        """rewind 第二步：用户选择了回退模式，执行回退。"""
        if self._bundle is None or session.rewind_target_idx is None:
            return True
        target_idx = session.rewind_target_idx
        session.rewind_target_idx = None
        mode = value.strip()
        if mode not in ("both", "conversation", "code"):
            return True
        messages = session.engine.messages
        # 计算 target 之后需回退的真实用户轮次（排除后台任务完成通知、goal
        # 注入消息与会话引用快照；命令不会进入 engine.messages，真实 /
        # 前缀消息须计入）
        turns = sum(
            1
            for i, msg in enumerate(messages)
            if i >= target_idx
            and msg.role == "user"
            and msg.text.strip()
            and not is_task_notification(msg.text)
            and not is_goal_system_message(msg.text)
            and not is_session_reference_snapshot(msg.text)
        )
        if turns <= 0:
            return True
        return await self._process_line(session, f"/rewind {turns} {mode}", transcript_line="/rewind")

    async def _apply_select_command(
        self, session: SessionRuntime, command_name: str, value: str, request_id: str | None = None
    ) -> bool:
        """应用选择的命令值（会话隔离）。"""
        # 存储当前请求 ID，供 _command_result_emitter 回传
        session.current_request_id = request_id
        command = command_name.strip().lstrip("/").lower()
        selected = value.strip()
        # 特殊路由：context → change window 时弹出子选择器
        if command == "context" and selected == "__change_window__":
            await self._handle_select_command("context-window", session)
            return True
        # context-window → __custom__ 由前端 CustomInputModal 接管，此处不应到达
        # 防御性处理：静默忽略并提示前端关闭选择框
        if command == "context-window" and selected == "__custom__":
            await self._emit(BackendEvent(type="line_complete"), session_id=session.session_id)
            return True
        # rewind 两步选择：第一步（选消息）→ 存储目标，弹出模式选择
        if command == "rewind":
            return await self._handle_rewind_message_selected(session, selected)
        # rewind 两步选择：第二步（选模式）→ 执行回退
        if command == "rewind_mode":
            return await self._handle_rewind_mode_selected(session, selected)
        # resume 命令：独立处理，不通过 _process_line，避免触发输入框命令交互
        if command == "resume":
            return await self._restore_session(session, selected)
        line = self._build_select_command_line(command, selected)
        if line is None:
            await self._emit_command_error(
                f"Unknown select command: {command_name}", session_id=session.session_id
            )
            return True
        return await self._process_line(session, line, transcript_line=f"/{command}")

    async def _restore_session(self, session: SessionRuntime, session_id: str) -> bool:
        """恢复会话（apply_select_command 的 resume 分支）。

        多会话架构下恢复操作作用于目标会话的独立运行时（与
        web_restore_session 同一流程），不污染当前会话的引擎。

        Args:
            session: 当前会话运行时（兼容旧签名，恢复目标由 session_id 指定）
            session_id: 要恢复的会话 ID

        Returns:
            bool: 是否继续会话（始终 True）
        """
        await self._web_api.handle_web_restore_session(
            FrontendRequest(type="web_restore_session", session_id=session_id)
        )
        return True

    def _build_select_command_line(self, command: str, value: str) -> str | None:
        """构建选择命令的实际命令字符串。"""
        if command == "env":
            return f"/env {value}"
        if command == "resume":
            return f"/resume {value}" if value else "/resume"
        if command == "permissions":
            return f"/permissions {value}"
        if command == "language":
            return f"/language {value}"
        if command == "effort":
            return f"/effort {value}"
        if command == "max-tokens":
            # custom 由前端转为数字字符串，直接透传
            return f"/max-tokens {value}"
        if command == "turns":
            return f"/turns {value}"
        if command == "agent":
            return f"/agent {value}"
        if command == "model":
            return f"/model set {value}"
        if command == "delete":
            if value == "__all__":
                return "/delete all"
            return f"/delete {value}"
        if command == "rules":
            return f"/rules {value}"
        if command == "skills":
            return f"/skills {value}"
        if command == "context":
            if value == "__usage__":
                return "/context __usage__"
            return None
        if command == "context-window":
            return f"/context set {value}"
        return None

    def _status_snapshot(self) -> BackendEvent:
        """生成全局状态快照事件（工具栏级：model/effort/language 等）。

        多工作区：快照取自当前活跃会话所在 bundle（cwd/mcp 状态等随
        活跃目录切换），无活跃会话时回退默认 bundle。

        会话专属字段（上下文用量/输入输出/缓存分项）从全局快照中剔除，
        由 web_sessions / web_restore_completed 按会话推送，避免多会话
        并发时把某会话的上下文数据张冠李戴到其他会话。
        """
        assert self._bundle is not None
        bundle = self._active_bundle() or self._bundle
        from illusion.ui.protocol import _state_payload

        payload = _state_payload(bundle.app_state.get())
        for key in _SESSION_SCOPED_STATE_KEYS:
            payload.pop(key, None)
        return BackendEvent(
            type="state_snapshot",
            state=payload,
            mcp_servers=[
                {
                    "name": server.name,
                    "state": server.state,
                    "detail": server.detail,
                    "transport": server.transport,
                    "auth_configured": server.auth_configured,
                    "tool_count": len(server.tools),
                    "resource_count": len(server.resources),
                }
                for server in bundle.mcp_manager.list_statuses()
            ],
        )

    def _session_state_payload(self, session: SessionRuntime) -> dict[str, Any]:
        """生成会话级状态载荷。

        在会话所在 bundle 的 app_state 载荷基础上，用会话引擎的实时数据
        覆盖 session_id / phase / context_tokens / usage 等会话专属字段，
        避免多会话并发时共享 app_state 的字段互相污染。

        Args:
            session: 目标会话运行时

        Returns:
            dict[str, Any]: 会话状态载荷
        """
        from illusion.ui.protocol import _state_payload

        payload = _state_payload(session.bundle.app_state.get())
        payload["session_id"] = session.session_id
        payload["phase"] = session.phase
        engine = session.engine
        payload["goal"] = engine.goal_status_payload()
        context_usage = engine.context_usage()
        payload["context_tokens"] = context_usage.total_tokens
        payload.update(context_usage.to_payload())
        # 最后一次 API 调用的真实分项：引擎无调用记录时显式置 0。
        # 不能依赖 app_state 的值——全局 app_state 可能残留其他会话 sync 的
        # 分项数据，新建会话（无 last_api_usage）时会显示上一会话的旧值。
        last_usage = engine.last_api_usage
        payload["context_cache_read"] = last_usage.cache_read_input_tokens if last_usage else 0
        payload["context_cache_creation"] = last_usage.cache_creation_input_tokens if last_usage else 0
        payload["context_input"] = last_usage.input_tokens if last_usage else 0
        payload["context_output"] = last_usage.output_tokens if last_usage else 0
        total = engine.total_usage
        payload["input_tokens"] = total.input_tokens
        payload["output_tokens"] = total.output_tokens
        payload["cache_read_input_tokens"] = total.cache_read_input_tokens
        payload["cache_creation_input_tokens"] = total.cache_creation_input_tokens
        return payload

    def _refresh_session_display(self, session: SessionRuntime) -> None:
        """刷新会话列表展示字段（label/summary/title/turn_count/message_count）。

        以会话引擎实时数据为准（对话进行中摘要/轮数即时可见），
        引擎无消息时回退到磁盘 meta。
        title（自定义名称）优先于 summary 用于 label 显示。

        Args:
            session: 目标会话运行时
        """
        assert self._bundle is not None
        from illusion.engine.messages import ToolResultBlock
        from illusion.services.session_storage import read_meta

        zh = str(
            session.bundle.app_state.get().ui_language or session.bundle.current_settings().ui_language
        ).lower().startswith("zh")
        engine = session.engine
        messages = engine.messages
        # 摘要：第一条真实用户消息（排除后台任务完成通知与 goal 注入消息；命令
        # 不会进入 engine.messages，真实 / 前缀消息须计入摘要）
        summary = ""
        for msg in messages:
            if msg.role == "user" and msg.text.strip():
                if (
                    is_task_notification(msg.text)
                    or is_goal_system_message(msg.text)
                    or is_session_reference_snapshot(msg.text)
                ):
                    continue
                summary = msg.text.strip()[:80]
                break
        # 回退：首条真实用户消息不存在（如 goal 注入消息开局）时摘要为空，
        # 用当前 goal 的 objective 兜底，避免会话标题显示"新会话"
        if not summary:
            goal_service = engine.goal_service
            if goal_service is not None and goal_service.record is not None:
                summary = goal_service.record.objective.strip()[:80]
        # 轮数：真正由用户输入的消息数（与 _update_session_meta 口径一致）。
        # /goal 命令原文已作为真实 user 消息入库（record_goal_command），计入轮次；
        # goal 自动续跑的 <goal_continuation> 注入消息非用户输入，不再单独加成
        turn_count = sum(
            1
            for m in messages
            if m.role == "user"
            and not any(isinstance(b, ToolResultBlock) for b in m.content)
            and m.text.strip()
            and not is_task_notification(m.text)
            and not is_goal_system_message(m.text)
            and not is_session_reference_snapshot(m.text)
        )
        message_count = len(messages)
        # 读取磁盘 meta 获取自定义 title（rename 写入的名称）——
        # 按会话所属工作区读取（多目录空间下各目录会话分区存储）
        meta = None
        try:
            meta = read_meta(session.bundle.cwd, session.session_id)
        except (OSError, ValueError):
            meta = None
        title = (meta or {}).get("title") or ""
        session.summary = summary
        session.title = title
        session.turn_count = turn_count
        session.message_count = message_count
        session.context_tokens = engine.current_context_tokens()
        # label：title 优先于 summary
        display = title or summary
        if display:
            ts = time.strftime("%m/%d %H:%M", time.localtime(session.created_at))
            session.label = f"{ts}  {turn_count}轮  {display}"
        elif meta and meta.get("summary"):
            ts = time.strftime("%m/%d %H:%M", time.localtime(meta.get("created_at") or session.created_at))
            session.label = f"{ts}  {meta.get('turn_count', 0)}轮  {meta.get('summary', '')}"
        else:
            session.label = "新会话" if zh else "New session"

    # === 工作区（目录空间）管理 ===

    def _init_workspace_states(self) -> None:
        """按注册表初始化工作区状态（默认工作区挂接已构建的 bundle）。"""
        from illusion.services import workspace_registry

        self._workspaces.clear()
        default_key = _cwd_key(self._bundle.cwd) if self._bundle is not None else ""
        for view in workspace_registry.resolve_workspace_views():
            cwd = view["path"]
            state = _WorkspaceState(cwd=cwd)
            if default_key and _cwd_key(cwd) == default_key:
                state.bundle = self._bundle
                state.bundle_built_at = time.time()
            self._workspaces[_cwd_key(cwd)] = state

    def _sync_workspace_states_from_registry(self) -> None:
        """注册表变更后同步工作区状态。

        新增条目懒建（bundle=None）；被移除的条目丢弃状态并异步关闭其
        bundle（若已构建）。默认工作区恒在注册表视图中，不会被移除。
        """
        from illusion.services import workspace_registry

        views = workspace_registry.resolve_workspace_views()
        valid_keys: set[str] = set()
        for view in views:
            cwd = view["path"]
            key = _cwd_key(cwd)
            valid_keys.add(key)
            if key not in self._workspaces:
                self._workspaces[key] = _WorkspaceState(cwd=cwd)
        for key in list(self._workspaces):
            if key in valid_keys:
                continue
            state = self._workspaces.pop(key)
            if state.bundle is not None and state.bundle is not self._bundle:
                self._create_background_task(_close_bundle_quietly(state.bundle))

    def _resolve_workspace_cwd(self, cwd: str | None) -> str:
        """把请求携带的 cwd 归一化到已知工作区；未知/缺省回退默认工作区。

        默认工作区动态解析（不缓存）：用户可在设置中随时修改
        working_directory（PATCH /api/settings/working_directory 不通知
        host），缓存会与实际配置分叉。
        """
        if cwd:
            state = self._workspaces.get(_cwd_key(cwd))
            if state is not None:
                return state.cwd
        from illusion.services import workspace_registry

        default = workspace_registry.get_default_workspace()
        if default:
            return default
        if self._bundle is not None:
            return self._bundle.cwd
        return os.getcwd()

    def _workspace_bundle_for(self, cwd: str | None) -> RuntimeBundle | None:
        """返回指定工作区已构建的 bundle（未构建/未知返回 None）。"""
        if not cwd:
            return None
        state = self._workspaces.get(_cwd_key(cwd))
        return state.bundle if state is not None else None

    def _locate_session_workspace(self, session_id: str) -> str | None:
        """定位会话所属的工作区目录（内存会话优先，磁盘 meta 兜底扫描）。"""
        session = self._sessions.get(session_id)
        if session is not None:
            return session.bundle.cwd
        from illusion.services.session_storage import read_meta

        for state in self._workspaces.values():
            if read_meta(state.cwd, session_id):
                return state.cwd
        return None

    async def _get_or_build_bundle(self, cwd: str) -> RuntimeBundle:
        """获取工作区 bundle，未构建时懒构建（并发调用共享同一构建任务）。"""
        key = _cwd_key(cwd)
        state = self._workspaces.get(key)
        if state is None:
            state = _WorkspaceState(cwd=cwd)
            self._workspaces[key] = state
        state.last_used = time.time()
        if state.bundle is not None:
            return state.bundle
        if state.building is not None and not state.building.done():
            return await asyncio.shield(state.building)

        async def _build() -> RuntimeBundle:
            bundle = await build_runtime(
                model=self._config.model,
                max_turns=self._config.max_turns,
                base_url=self._config.base_url,
                system_prompt=self._config.system_prompt,
                api_key=self._config.api_key,
                api_format=self._config.api_format,
                api_client=self._config.api_client,
                effort=self._config.effort,
                channel_hint=self._config.channel_hint,
                channel_tools=self._config.channel_tools,
                cwd=state.cwd,
            )
            await start_runtime(bundle)
            sync_app_state(bundle)
            # 内置浏览器：接线右栏可视化事件（browser_state / browser_frame）
            if getattr(bundle, "browser_manager", None) is not None:
                bundle.browser_manager.on_state_change = self._emit_browser_state
                bundle.browser_manager.on_frame = self._emit_browser_frame
            # 同步 UI 语言：全局设置在所有 bundle 的 app_state 间保持一致
            if self._bundle is not None:
                lang = self._bundle.app_state.get().ui_language
                if lang:
                    bundle.app_state.set(ui_language=lang)
            return bundle

        state.building = asyncio.create_task(_build(), name="workspace-bundle-build")
        try:
            bundle = await state.building
        finally:
            state.building = None
        state.bundle = bundle
        state.bundle_built_at = time.time()
        return bundle

    def _active_bundle(self) -> RuntimeBundle | None:
        """当前活跃会话所在的 bundle（无活跃会话时回退默认 bundle）。"""
        session = self._active_session()
        if session is not None:
            return session.bundle
        return self._bundle

    def _workspace_bundles(self) -> list[RuntimeBundle]:
        """所有已构建的工作区 bundle（按对象去重）。"""
        bundles: list[RuntimeBundle] = []
        seen: set[int] = set()
        for state in self._workspaces.values():
            if state.bundle is not None and id(state.bundle) not in seen:
                seen.add(id(state.bundle))
                bundles.append(state.bundle)
        if self._bundle is not None and id(self._bundle) not in seen:
            seen.add(id(self._bundle))
            bundles.append(self._bundle)
        return bundles

    def apply_runtime_settings_sync(self) -> None:
        """REST 设置落盘后的运行时热生效（供 /api/settings/model-params 等路由调用）。

        与 A 通道 _apply_setting 的分工互补：REST 路由直接改 settings.json，
        本方法把 context_window/max_tokens/max_turns 同步到运行中主机——
        刷新活跃 bundle 的 app_state（context_window/max_tokens 为全局字段，
        由 state_snapshot 权威驱动，右栏上下文窗口据此更新），并把
        max_tokens/max_turns 应用到所有已物化会话的独立引擎（真实请求参数）。
        新建/恢复的会话在 build_session_engine 时按最新 settings 自然生效。
        """
        if self._bundle is None:
            return
        # 1. app_state 刷新（context_window / max_tokens 等全局字段）：
        #    sync_app_state 内部按 current_settings()（重新读 settings.json）取值
        try:
            sync_app_state(self._active_bundle() or self._bundle)
        except Exception:
            log.exception("同步 app_state 失败")
        # 2. 会话引擎即时生效：每会话持有独立 bundle/引擎，
        #    sync_app_state 只覆盖 bundle.engine 的 max_turns，其余引擎逐一同步
        for sr in self._sessions.values():
            try:
                settings = sr.bundle.current_settings()
                sr.bundle.engine.max_tokens = settings.max_tokens
                sr.bundle.engine.set_max_turns(settings.max_turns)
            except Exception:
                log.exception("同步模型参数到会话 %s 失败", sr.session_id)
        # 2.5 兜底：活跃/共享 bundle 引擎（尚未物化会话的工作区 bundle）
        try:
            active_bundle = self._active_bundle() or self._bundle
            active_bundle.engine.max_tokens = active_bundle.current_settings().max_tokens
        except Exception:
            log.exception("同步 max_tokens 到活跃 bundle 失败")
        # 3. 推送全局状态快照，前端右栏上下文窗口立即刷新
        self._create_background_task(self._emit(self._status_snapshot()))

    def apply_goal_settings_sync(self) -> None:
        """REST 设置 /api/settings/goal 落盘后的运行时热生效（供 env_routes 调用）。

        与浏览器插件热切换（ws_web_api.handle_web_plugin_toggle）同一套约束：
        session bundle 是工作区 bundle 的浅拷贝（build_session_engine 对
        goal_service / tool_metadata 做了创建时快照拷贝），只更新工作区
        原引擎会漏掉用户正在对话的会话——必须按 engine 身份去重后同时
        覆盖工作区原引擎与全部已物化会话引擎。新建/恢复的会话在
        build_session_engine 时按最新 settings 自然生效。系统提示词无需
        处理：每条用户消息前由 runtime 按 current_settings() 重建，goal
        段落随之增删。
        """
        if self._bundle is None:
            return
        try:
            settings = (self._active_bundle() or self._bundle).current_settings()
        except Exception:
            log.exception("读取 goal 设置失败，跳过热切换")
            return
        from illusion.tools.goal_tools import apply_goal_toggle
        from illusion.ui.runtime import _resolve_goal_service

        enabled = bool(getattr(getattr(settings, "goal", None), "enabled", False))
        handled_engines: set[int] = set()
        # 1. 工作区 bundle 原引擎（管理器生命周期归属 + 尚未物化会话的工作区）。
        # GoalService 持有会话级可变状态与 checkpoint 回写，与
        # build_session_engine 一样每个引擎必须持有独立实例。
        for bundle in self._workspace_bundles():
            try:
                service = _resolve_goal_service(bundle.engine.goal_service, settings)
                apply_goal_toggle(bundle.engine, bundle.tool_registry, service, enabled)
                handled_engines.add(id(bundle.engine))
            except Exception:
                log.exception("热切换 goal 失败: cwd=%s", bundle.cwd)
        # 2. 已物化会话的独立引擎（浅拷贝 bundle，逐会话补齐）
        for sr in self._sessions.values():
            engine = getattr(sr, "engine", None)
            s_bundle = getattr(sr, "bundle", None)
            if engine is None or s_bundle is None or id(engine) in handled_engines:
                continue
            try:
                service = _resolve_goal_service(engine.goal_service, settings)
                apply_goal_toggle(engine, s_bundle.tool_registry, service, enabled)
                handled_engines.add(id(engine))
            except Exception:
                log.exception("热切换 goal 到会话 %s 失败", sr.session_id)
        # 3. 推送全局状态快照（goal 状态本身随会话维度推送，GoalBar 在下一次
        # 会话级刷新/用户操作后反映启停；此处保证右栏资源快照不过期）
        self._create_background_task(self._emit(self._status_snapshot()))

    async def _close_workspace_bundles(self) -> None:
        """关闭所有已构建的工作区 bundle（连接生命周期结束时调用）。"""
        bundles = self._workspace_bundles()
        for state in self._workspaces.values():
            state.bundle = None
        if bundles:
            await asyncio.gather(*(_close_bundle_quietly(b) for b in bundles))

    # === 内置浏览器：右栏可视化事件（browser_state / browser_frame） ===

    async def _emit_browser_state(self, payload: dict[str, Any]) -> None:
        """BrowserManager 状态变化回调 → browser_state 事件（广播）。"""
        await self._emit(BackendEvent(type="browser_state", browser=payload))

    async def _emit_browser_frame(self, payload: dict[str, Any]) -> None:
        """BrowserManager 截图回调 → browser_frame 事件（广播）。"""
        await self._emit(BackendEvent(type="browser_frame", frame=payload))

    def _evict_idle_workspace_bundles(self) -> None:
        """关闭空闲工作区的 bundle（无物化会话且非活跃目录且过宽限期）。"""
        active_key: str | None = None
        session = self._active_session()
        if session is not None:
            active_key = _cwd_key(session.bundle.cwd)
        now = time.time()
        used_keys = {_cwd_key(sr.bundle.cwd) for sr in self._sessions.values()}
        for state in list(self._workspaces.values()):
            bundle = state.bundle
            if bundle is None or state.building is not None:
                continue
            if bundle is self._bundle:
                continue  # 默认 bundle 由 run() 生命周期管理
            key = _cwd_key(state.cwd)
            if key == active_key or key in used_keys:
                continue
            if now - state.bundle_built_at < _WORKSPACE_BUNDLE_GRACE_SECONDS:
                continue
            state.bundle = None
            self._create_background_task(_close_bundle_quietly(bundle))

    async def _push_workspaces(self) -> None:
        """推送工作区列表（默认 + 注册目录，含可用性与默认标记）。

        推送前重新同步工作区状态：默认工作区可能已被设置修改
        （settings.working_directory PATCH），新默认目录需建立 state，
        被替换的旧默认目录（未注册）需移除并关闭其 bundle。
        """
        from illusion.services import workspace_registry

        self._sync_workspace_states_from_registry()
        views = await asyncio.to_thread(workspace_registry.resolve_workspace_views)
        await self._emit(BackendEvent(type="web_workspaces", web_workspaces=views))

    async def _push_sessions(self) -> None:
        """推送会话列表（全部工作区：磁盘快照 + 内存运行时合并）。

        内存会话（含空会话）始终显示且携带 busy/phase/active 等实时状态；
        未 materialized 的磁盘会话标记 in_memory=False，由前端惰性恢复。
        每个条目携带 cwd（所属工作区目录），供前端按目录分组渲染。
        """
        bundle = self._bundle
        if bundle is None:
            return
        from illusion.services.session_storage import list_session_snapshots

        lang_bundle = self._active_bundle() or bundle
        locale = str(lang_bundle.app_state.get().ui_language or lang_bundle.current_settings().ui_language)
        zh = locale.lower().startswith("zh")
        # 磁盘扫描（iterdir + 解析 meta.json）移到线程池，避免阻塞事件循环
        # （_push_sessions 在每次行任务结束/模态等待时调用，频率较高）；
        # 多工作区并行扫描，任一目录缺失/损坏只影响该目录（返回空列表）
        cwds = [state.cwd for state in self._workspaces.values()] or [bundle.cwd]
        snapshots_lists = await asyncio.gather(
            *(asyncio.to_thread(list_session_snapshots, cwd, 50) for cwd in cwds)
        )
        disk: dict[str, dict[str, Any]] = {}
        disk_cwd: dict[str, str] = {}
        for cwd, snapshots in zip(cwds, snapshots_lists):
            for s in snapshots:
                sid = s["session_id"]
                if sid not in disk:
                    disk[sid] = s
                    disk_cwd[sid] = cwd
        options: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 已移除工作区的内存会话不再展示：其目录不在 _workspaces 中，
        # 会话列表应随之消失（磁盘会话本就只按 _workspaces 扫描）
        known_keys = set(self._workspaces.keys())
        for sr in sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True):
            if _cwd_key(sr.bundle.cwd) not in known_keys:
                continue
            # 跳过无内容的纯内存空会话：列表只展示有内容的会话，
            # 空会话（未发消息）由主区域承载，避免出现"新会话"占位条目
            if sr.message_count == 0 and sr.session_id not in disk:
                continue
            seen.add(sr.session_id)
            if not sr.label:
                self._refresh_session_display(sr)
            # 会话级上下文/用量实时数据（供右栏展示，行任务结束时随列表刷新）
            total = sr.engine.total_usage
            last_usage = sr.engine.last_api_usage
            context_usage = sr.engine.context_usage()
            options.append({
                "id": sr.session_id,
                "label": sr.label or ("新会话" if zh else "New session"),
                "created_at": sr.created_at,
                "message_count": sr.message_count,
                "turn_count": sr.turn_count,
                "summary": sr.summary,
                "title": sr.title,
                "busy": sr.busy,
                "phase": sr.phase,
                "active": sr.session_id == self._active_session_id,
                "in_memory": True,
                "cwd": sr.bundle.cwd,
                "context_tokens": context_usage.total_tokens,
                **context_usage.to_payload(),
                "input_tokens": total.input_tokens,
                "output_tokens": total.output_tokens,
                "cache_read_input_tokens": total.cache_read_input_tokens,
                "cache_creation_input_tokens": total.cache_creation_input_tokens,
                "context_cache_read": last_usage.cache_read_input_tokens if last_usage else 0,
                "context_cache_creation": last_usage.cache_creation_input_tokens if last_usage else 0,
                "context_input": last_usage.input_tokens if last_usage else 0,
                "context_output": last_usage.output_tokens if last_usage else 0,
                "goal": sr.engine.goal_status_payload(),
            })
        # 磁盘上存在但未 materialized 的会话
        for sid, meta in disk.items():
            if sid in seen:
                continue
            ts = time.strftime("%m/%d %H:%M", time.localtime(meta.get("created_at", 0)))
            title = meta.get("title") or ""
            summary = (meta.get("summary", "") or ("（无摘要）" if zh else "(no summary)"))[:50]
            display = title or summary
            options.append({
                "id": sid,
                "label": f"{ts}  {meta.get('turn_count', 0)}轮  {display}",
                "created_at": meta.get("created_at", 0),
                "message_count": meta.get("message_count", 0),
                "turn_count": meta.get("turn_count", 0),
                "summary": meta.get("summary", ""),
                "title": title,
                "busy": False,
                "phase": "idle",
                "active": False,
                "in_memory": False,
                "cwd": disk_cwd.get(sid, ""),
                "context_tokens": 0,
                "context_trigger": 0,
                "context_confidence": "estimated",
                "context_breakdown": None,
                "context_media_count": 0,
                "context_media_bytes": 0,
            })
        await self._emit(BackendEvent(
            type="web_sessions",
            web_sessions=options,
            active_session_id=self._active_session_id,
        ))

    # === 会话运行时管理 ===

    def _resolve_session(self, session_id: str | None) -> SessionRuntime | None:
        """按 ID 解析会话运行时，缺省回退到活跃会话。

        Args:
            session_id: 会话 ID（可为 None）

        Returns:
            SessionRuntime | None: 会话运行时；无活跃会话时返回 None
        """
        if session_id and session_id in self._sessions:
            return self._sessions[session_id]
        if self._active_session_id and self._active_session_id in self._sessions:
            return self._sessions[self._active_session_id]
        return None

    def _active_session(self) -> SessionRuntime | None:
        """返回当前活跃会话运行时。"""
        if self._active_session_id and self._active_session_id in self._sessions:
            return self._sessions[self._active_session_id]
        return None

    async def _handle_goal_action(self, request: FrontendRequest) -> None:
        """处理 GoalBar 的 pause/resume/edit/clear 操作。"""
        from illusion.config.i18n import t as _t
        from illusion.config.i18n import translate_command_message

        _RESULT_KEYS = {
            "pause": "goal_action_paused",
            "resume": "goal_action_resumed",
            "edit": "goal_action_edited",
            "clear": "goal_action_cleared",
        }
        action = request.goal_action or ""
        session = self._resolve_session(request.session_id)
        if session is None:
            await self._emit(BackendEvent(
                type="goal_action_result",
                success=False,
                goal_action=action,
                goal_error={"code": "no-session", "message": _t("goal_error_no_session")},
            ))
            return
        engine = session.engine
        if engine.goal_service is None:
            await self._emit(BackendEvent(
                type="goal_action_result",
                success=False,
                goal_action=action,
                goal_error={"code": "goal-disabled", "message": _t("goal_error_disabled")},
            ), session_id=session.session_id)
            return
        ok, error = await apply_goal_ui_action(engine, action, request.objective or "")
        if not ok:
            locale = str(
                session.bundle.app_state.get().ui_language
                or session.bundle.current_settings().ui_language
            )
            localized_error = translate_command_message(error, locale=locale)
            await self._emit(BackendEvent(
                type="goal_action_result",
                success=False,
                goal_action=action,
                goal_error={"code": "goal-error", "message": localized_error},
            ), session_id=session.session_id)
            await self._emit(BackendEvent(
                type="command_result",
                command_result_data={
                    "message": _t("goal_action_failed", message=localized_error),
                    "type": "error",
                },
            ), session_id=session.session_id)
            return
        await self._emit(BackendEvent(
            type="goal_action_result",
            success=True,
            goal_action=action,
        ), session_id=session.session_id)
        await self._emit(BackendEvent(
            type="command_result",
            command_result_data={
                "message": _t(_RESULT_KEYS.get(action, "goal_action_edited")),
                "type": "success",
            },
        ), session_id=session.session_id)
        await self._emit(BackendEvent(
            type="state_snapshot",
            state=self._session_state_payload(session),
        ), session_id=session.session_id)
        if action == "resume":
            self._schedule_followup(session)

    def _route_task_completion(self, task: Any) -> SessionRuntime | None:
        """按任务归属路由后台任务完成通知到对应会话。

        任务创建时经 ContextVar stamp 了 owner_session_id（见 tasks.manager），
        多会话并发下据此把完成通知投递到发起会话的 tracker；无归属的任务
        （启动期/terminal 遗留）回退 None，由调用方投递到初始引擎。

        Args:
            task: 任务记录

        Returns:
            SessionRuntime | None: 归属会话运行时；无归属时返回 None
        """
        owner = str(task.metadata.get("owner_session_id", "") if task.metadata else "")
        return self._sessions.get(owner)

    def _set_active_session(self, session_id: str) -> None:
        """切换活跃会话（仅改指针，不触碰任何引擎状态）。"""
        self._active_session_id = session_id
        # 同步会话所在 bundle 的 app_state session_id（状态快照来源 bundle）；
        # 同时清除共享 session_name：切换后上一会话的重命名名称不再属于当前会话，
        # 残留会在 _update_session_meta 兜底时污染"已创建但未输入首条消息"的空会话
        session = self._sessions.get(session_id)
        if session is not None:
            session.bundle.app_state.set(session_id=session_id, session_name="")
            state = self._workspaces.get(_cwd_key(session.bundle.cwd))
            if state is not None:
                state.last_used = time.time()
        elif self._bundle is not None:
            self._bundle.app_state.set(session_id=session_id, session_name="")

    async def _create_session(self, cwd: str | None = None) -> SessionRuntime:
        """创建一个全新的会话运行时（独立引擎 + 独立 CheckpointStore）。

        Args:
            cwd: 目标工作区目录（None 时使用默认工作区）；工作区 bundle
                不存在时懒构建（MCP/插件按该目录的项目级配置初始化）

        Returns:
            SessionRuntime: 新建的会话运行时
        """
        target_cwd = self._resolve_workspace_cwd(cwd)
        ws_bundle = await self._get_or_build_bundle(target_cwd)
        session_id = uuid4().hex[:12]
        engine = build_session_engine(
            ws_bundle,
            session_id,
            permission_prompt=self._make_permission_prompt(session_id),
            ask_user_prompt=self._make_ask_user_prompt(session_id),
            plan_approval_prompt=self._make_plan_approval_prompt(session_id),
        )
        session = SessionRuntime(
            session_id=session_id,
            bundle=build_session_bundle(ws_bundle, session_id, engine),
            workspace_cwd=ws_bundle.cwd,
        )
        # 清除工作区共享 app_state 中残留的重命名名称：session_name 是
        # 工作区级共享字段，被删除/已切换会话的重命名残留值会在新会话
        # 首条消息落盘时被写入新会话的 meta.title（_save_session_snapshot
        # 的兜底逻辑），导致新会话继承上一次的会话名称。新建会话即清除。
        if ws_bundle.app_state.get().session_name:
            ws_bundle.app_state.set(session_name="")
        self._sessions[session_id] = session
        self._bind_progress_sink(session)
        self._maybe_evict_sessions()
        return session

    async def _dispose_session(self, session_id: str) -> None:
        """释放会话运行时（取消行任务并关闭引擎）。

        Args:
            session_id: 会话 ID
        """
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        self._unbind_progress_listener(session_id)
        # 清理会话级 modal 锁（避免无效会话的锁占用 dict 空间）
        self._modal_locks.pop(session_id, None)
        if session.active_line_task is not None and not session.active_line_task.done():
            session.active_line_task.cancel()
        # 停止该会话发起的后台任务（agent/bash/powershell）：
        # 否则任务被孤立，完成通知会因归属会话已不存在而污染其他会话
        from illusion.ui.runtime import stop_all_tasks
        await stop_all_tasks(session.bundle, session_ids=[session_id])
        if self._active_session_id == session_id:
            self._active_session_id = None
        engine = session.engine
        try:
            await engine.aclose()
        except Exception:
            log.exception("关闭会话 %s 引擎失败", session_id)
        # 会话删除可能腾空其工作区：驱动空闲 bundle 驱逐
        self._evict_idle_workspace_bundles()

    def _maybe_evict_sessions(self) -> None:
        """超过内存上限时淘汰最旧的非 busy 非 active 会话运行时。

        防止长时间使用导致会话引擎无限累积（内存膨胀）。被淘汰的会话
        在 _push_sessions 中标记 in_memory=False，前端下次点击时重新
        走 web_restore_session 恢复。
        """
        if len(self._sessions) <= MAX_MATERIALIZED_SESSIONS:
            return
        idle = [
            sr for sr in self._sessions.values()
            if sr.session_id != self._active_session_id and not sr.busy
        ]
        idle.sort(key=lambda s: s.created_at)
        excess = len(self._sessions) - MAX_MATERIALIZED_SESSIONS
        for sr in idle[:excess]:
            self._create_background_task(self._dispose_session(sr.session_id))
        # 淘汰后立即推送列表：前端据此把被淘汰会话标记为需重新恢复，
        # 避免用户点击时走纯本地切换导致提交请求静默丢失
        if excess > 0:
            self._create_background_task(self._push_sessions())
        # 会话淘汰可能腾空某个工作区：顺带驱逐空闲工作区 bundle
        self._evict_idle_workspace_bundles()

    def _spawn_session_line(self, session: SessionRuntime, coro: Coroutine[Any, Any, bool]) -> None:
        """以独立任务启动会话行处理（fire-and-forget，不阻塞主循环）。

        会话行任务并发执行：主循环只做请求分发，任一会话的行任务
        不再阻塞其他会话的请求处理（含新建/切换会话）。

        Args:
            session: 目标会话运行时
            coro: 行处理协程
        """
        task = asyncio.create_task(
            self._run_session_line(session, coro), name=f"session-line-{session.session_id}"
        )
        session.active_line_task = task
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    async def _run_session_line(
        self,
        session: SessionRuntime,
        coro: Coroutine[Any, Any, bool],
        *,
        schedule_followup: bool = True,
    ) -> None:
        """运行会话行任务：设置任务归属上下文、执行、清理 busy 状态。

        Args:
            session: 目标会话运行时
            coro: 行处理协程
            schedule_followup: 结束后是否调度自动工作（cron 自行驱动时传 False）
        """
        from illusion.tasks.manager import session_owner_ctx

        token = session_owner_ctx.set(session.session_id)
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("会话 %s 行任务异常", session.session_id)
            if session.current_line_is_command:
                # 斜杠命令行的运行时异常：反馈走 toast，不写入转录
                await self._emit_command_error(
                    "Internal error, please retry",
                    session_id=session.session_id,
                    finish=False,
                )
            else:
                await self._emit(
                    BackendEvent(type="error", message="Internal error, please retry"),
                    session_id=session.session_id,
                )
            await self._emit(BackendEvent(type="line_complete"), session_id=session.session_id)
            await self._update_phase(session, "idle")
            await self._push_sessions()
        finally:
            session_owner_ctx.reset(token)
            if session.active_line_task is asyncio.current_task():
                session.active_line_task = None
                session.busy = False
                if schedule_followup and not session.stopping:
                    self._schedule_followup(session)

    # === 会话绑定的 modal 回调 ===

    def _make_permission_prompt(self, session_id: str) -> Any:
        """为指定会话构造权限确认回调（modal 事件携带会话 ID）。"""

        async def _ask_permission(tool_name: str, reason: str, high_risk: bool = False) -> bool:
            return await self._ask_permission(session_id, tool_name, reason, high_risk)

        return _ask_permission

    def _make_ask_user_prompt(self, session_id: str) -> Any:
        """为指定会话构造用户问答回调（modal 事件携带会话 ID）。"""

        async def _ask_question(question: str, questions: object = None) -> str | dict[Any, Any]:
            return await self._ask_question(session_id, question, questions)

        return _ask_question

    def _make_plan_approval_prompt(self, session_id: str) -> Any:
        """为指定会话构造计划审批回调（modal 事件携带会话 ID）。"""

        async def _ask_plan_approval(plan: str) -> tuple[bool, str]:
            return await self._ask_plan_approval(session_id, plan)

        return _ask_plan_approval

    def _emit_swarm_status(
        self, teammates: list[dict[str, Any]], notifications: list[dict[str, Any]] | None = None
    ) -> None:
        """同步发送 swarm_status 事件（调度为协程）。"""
        self._create_background_task(
            self._emit(
                BackendEvent(
                    type="swarm_status",
                    swarm_teammates=teammates,
                    swarm_notifications=notifications,
                )
            )
        )

    async def _handle_list_sessions(self, session: SessionRuntime | None = None) -> None:
        """处理列出会话请求（多工作区：按发起会话所属目录列出）。"""
        import time as _time

        from illusion.services.session_storage import list_session_snapshots

        assert self._bundle is not None
        scope_bundle = session.bundle if session is not None else (self._active_bundle() or self._bundle)
        locale = str(
            scope_bundle.app_state.get().ui_language or scope_bundle.current_settings().ui_language
        )
        zh = locale.lower().startswith("zh")
        sessions = list_session_snapshots(scope_bundle.cwd, limit=10)
        if not sessions:
            await self._emit_command_error(
                ("没有已保存的会话。" if zh else "No saved sessions found."),
                session_id=session.session_id if session is not None else None,
            )
            return
        options = []
        for s in sessions:
            ts = _time.strftime("%m/%d %H:%M", _time.localtime(s["created_at"]))
            summary = s.get("summary", "")[:50] or ("（无摘要）" if zh else "(no summary)")
            options.append(
                {
                    "value": s["session_id"],
                    "label": f"{ts}  {s['message_count']}msg  {summary}",
                }
            )
        await self._emit(
            BackendEvent(
                type="select_request",
                modal={
                    "kind": "select",
                    "title": "恢复会话" if zh else "Resume Session",
                    "command": "resume",
                },
                select_options=options,
            )
        )

    async def _handle_select_command(self, command_name: str, session: SessionRuntime) -> None:
        """处理选择命令请求。"""
        assert self._bundle is not None
        command = command_name.strip().lstrip("/").lower()
        if command == "resume":
            await self._handle_list_sessions(session)
            return

        settings = session.bundle.current_settings()
        state = session.bundle.app_state.get()
        locale = str(state.ui_language or settings.ui_language)
        zh = locale.lower().startswith("zh")
        current_model = settings.active_model_name

        if command == "env":
            statuses = AuthManager(settings).get_env_credential_statuses()
            options = [
                {
                    "value": env_key,
                    "label": f"{env_key} ({info['api_format']})",
                    "description": f"{info['api_format']} / {info['model']}"
                    + (" [active]" if info["active"] else ""),
                    "active": info["active"],
                }
                for env_key, info in statuses.items()
            ]
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "环境配置" if zh else "Env Config",
                        "command": "env",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "permissions":
            options = [
                {
                    "value": "default",
                    "label": "默认" if zh else "Default",
                    "description": "写入/执行前询问"
                    if zh
                    else "Ask before write/execute operations",
                    "active": session.engine.permission_checker.effective_mode.value == "default",
                },
                {
                    "value": "full_auto",
                    "label": "自动" if zh else "Auto",
                    "description": "自动允许所有工具（仍受沙箱限制）" if zh else "Allow all tools automatically (still sandboxed)",
                    "active": session.engine.permission_checker.effective_mode.value == "full_auto",
                },
                {
                    "value": "yolo",
                    "label": "YOLO",
                    "description": "绕过沙箱完全运行" if zh else "Bypass sandbox and run fully",
                    "active": session.engine.permission_checker.effective_mode.value == "yolo",
                },
                {
                    "value": "plan",
                    "label": "计划模式" if zh else "Plan Mode",
                    "description": "阻止所有写入操作" if zh else "Block all write operations",
                    "active": session.engine.permission_checker.effective_mode.value == "plan",
                },
            ]
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "权限模式" if zh else "Permission Mode",
                        "command": "permissions",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "effort":
            options = [
                {
                    "value": "low",
                    "label": "低" if zh else "Low",
                    "description": "最快响应" if zh else "Fastest responses",
                    "active": settings.effort == "low",
                },
                {
                    "value": "medium",
                    "label": "中" if zh else "Medium",
                    "description": "平衡推理" if zh else "Balanced reasoning",
                    "active": settings.effort == "medium",
                },
                {
                    "value": "high",
                    "label": "高" if zh else "High",
                    "description": "最深推理" if zh else "Deepest reasoning",
                    "active": settings.effort == "high",
                },
                {
                    "value": "xhigh",
                    "label": "超高" if zh else "XHigh",
                    "description": "超深推理" if zh else "Extra deep reasoning",
                    "active": settings.effort == "xhigh",
                },
                {
                    "value": "max",
                    "label": "最大" if zh else "Max",
                    "description": "最大推理深度" if zh else "Maximum reasoning depth",
                    "active": settings.effort == "max",
                },
            ]
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "推理强度" if zh else "Reasoning Effort",
                        "command": "effort",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "max-tokens":
            current = int(state.max_tokens or settings.max_tokens)
            presets = [
                ("8k", 8192),
                ("16k", 16384),
                ("32k", 32768),
                ("64k", 65536),
                ("128k", 131072),
            ]
            options = [
                {
                    "value": key,
                    "label": key.upper(),
                    "description": f"{tokens} tokens",
                    "active": tokens == current,
                }
                for key, tokens in presets
            ]
            # 自定义档位
            options.append({
                "value": "custom",
                "label": "自定义" if zh else "Custom",
                "description": "手动输入数字" if zh else "Enter custom number",
                "active": current not in {tokens for _, tokens in presets},
            })
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "最大令牌数" if zh else "Max Tokens",
                        "command": "max-tokens",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "turns":
            current_turns: int | None = session.engine.max_turns
            values = {32, 64, 128, 200, 256, 512}
            if isinstance(current_turns, int):
                values.add(current_turns)
            options = [
                {
                    "value": "unlimited",
                    "label": "无限" if zh else "Unlimited",
                    "description": "不对本会话硬性停止" if zh else "Do not hard-stop this session",
                    "active": current_turns is None,
                }
            ]
            options.extend(
                {
                    "value": str(value),
                    "label": (f"{value} 轮" if zh else f"{value} turns"),
                    "active": value == current_turns,
                }
                for value in sorted(values)
            )
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "最大轮数" if zh else "Max Turns",
                        "command": "turns",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "agent":
            # 从 transcript 的 task-notification 提取已完成任务摘要。
            from illusion.config.paths import get_tasks_dir
            from illusion.engine.messages import TextBlock
            from illusion.swarm.agent_executor import agent_type_display
            from illusion.tasks.types import TASK_NOTIFICATION_RE

            task_options: list[dict[str, Any]] = []
            order = 0

            tasks_dir = get_tasks_dir()
            for msg in session.engine.messages:
                if msg.role != "user":
                    continue
                for text_block in msg.content:
                    if not isinstance(text_block, TextBlock):
                        continue
                    match = TASK_NOTIFICATION_RE.search(text_block.text)
                    if not match:
                        continue
                    if match.group("status").strip() != "completed":
                        continue
                    task_id = match.group("task_id").strip()
                    task_name = (match.group("task_name") or "").strip()
                    summary_tag = match.group("summary").strip()
                    result_text = (match.group("result") or "").strip()
                    if not result_text:
                        try:
                            log_file = tasks_dir / f"{task_id}.log"
                            if log_file.exists():
                                content = log_file.read_text(encoding="utf-8", errors="replace")
                                result_text = content[-12000:] if len(content) > 12000 else content
                        except OSError:
                            pass
                    order += 1
                    if task_name:
                        if " · " in task_name:
                            name_part, _, type_part = task_name.rpartition(" · ")
                            label_name = f"{name_part} · {agent_type_display(type_part)}"
                        else:
                            label_name = task_name
                    else:
                        name_match = re.match(r"Agent '([^']+)'", summary_tag)
                        label_name = name_match.group(1) if name_match else (summary_tag or "agent")
                    first_line = result_text.split("\n", 1)[0][:60] if result_text else ("（无摘要）" if zh else "(no summary)")
                    task_options.append({
                        "value": task_id,
                        "label": f"#{order} {label_name}",
                        "description": first_line,
                    })

            if not task_options:
                await self._emit_command_error(
                    ("没有已完成的 agent" if zh else "No completed agents"),
                    session_id=session.session_id,
                )
                return
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={"kind": "select", "title": ("已完成任务摘要" if zh else "Completed Task Summary"), "command": "agent"},
                    select_options=task_options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "language":
            current_lang = str(state.ui_language or "zh-CN")
            options = [
                {
                    "value": "set zh-CN",
                    "label": "简体中文",
                    "description": "中文界面",
                    "active": current_lang == "zh-CN",
                },
                {
                    "value": "set en",
                    "label": "English",
                    "description": "English UI",
                    "active": current_lang == "en",
                },
            ]
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "语言" if zh else "Language",
                        "command": "language",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "model":
            options = self._model_select_options(current_model)
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "模型" if zh else "Model",
                        "command": "model",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "rewind":
            messages = session.engine.messages
            # 过滤后台任务完成通知、goal harness 注入消息与会话引用快照，
            # 它们不应出现在回退选项中
            user_msgs = [
                (i, msg)
                for i, msg in enumerate(messages)
                if msg.role == "user" and msg.text.strip()
                and not is_task_notification(msg.text)
                and not is_goal_system_message(msg.text)
                and not is_session_reference_snapshot(msg.text)
            ]
            if not user_msgs:
                await self._emit_command_error(
                    ("没有可回退的消息。" if zh else "No messages to rewind to."),
                    session_id=session.session_id,
                )
                return
            options = []
            total = len(user_msgs)
            for k, (idx, msg) in enumerate(reversed(user_msgs)):
                text = msg.text.strip()
                label = text[:80] + ("…" if len(text) > 80 else "")
                options.append(
                    {
                        "value": str(idx),
                        "label": label,
                        "description": f"#{total - k}",
                    }
                )
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "回退到" if zh else "Rewind to",
                        "command": "rewind",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "delete":
            import time as _time

            from illusion.services.session_storage import list_session_snapshots

            sessions = list_session_snapshots(session.bundle.cwd, limit=10)
            if not sessions:
                await self._emit_command_error(
                    ("没有已保存的会话。" if zh else "No saved sessions found."),
                    session_id=session.session_id,
                )
                return
            options = []
            for s in sessions:
                ts = _time.strftime("%m/%d %H:%M", _time.localtime(s["created_at"]))
                summary = s.get("summary", "")[:50] or ("（无摘要）" if zh else "(no summary)")
                options.append(
                    {
                        "value": s["session_id"],
                        "label": f"{ts}  {s['message_count']}msg  {summary}",
                    }
                )
            options.append(
                {
                    "value": "__all__",
                    "label": ("清除所有会话" if zh else "Delete all sessions"),
                    "description": (
                        "删除全部已保存的会话快照" if zh else "Remove all saved session snapshots"
                    ),
                }
            )
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "删除会话" if zh else "Delete Session",
                        "command": "delete",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "rules":
            # 加载项目级权限配置
            from illusion.permissions.loader import (
                filter_rules_by_permissions,
                is_rules_disabled,
                load_project_permissions,
            )
            from illusion.skills.loader import get_project_rules_dir

            project_permissions = load_project_permissions(session.bundle.cwd)

            # 检查是否禁用所有 rules
            if is_rules_disabled(project_permissions):
                await self._emit_command_error(
                    ("所有规则已被禁用" if zh else "All rules are disabled"),
                    session_id=session.session_id,
                )
                return

            rules_dir = get_project_rules_dir(session.bundle.cwd)
            all_rule_files = sorted(rules_dir.glob("*.md"))
            if not all_rule_files:
                await self._emit_command_error(
                    (
                        f"没有找到规则文件：{rules_dir}"
                        if zh
                        else f"No rules found in {rules_dir}"
                    ),
                    session_id=session.session_id,
                )
                return

            # 过滤掉被禁用的 rules
            rule_files = filter_rules_by_permissions(all_rule_files, project_permissions)

            options = []
            for path in rule_files:
                content = path.read_text(encoding="utf-8", errors="replace").strip()
                first_line = (
                    content.split("\n", 1)[0][:60] if content else ("（空）" if zh else "(empty)")
                )
                options.append(
                    {
                        "value": path.stem,
                        "label": path.stem,
                        "description": first_line,
                    }
                )
            if not options:
                await self._emit_command_error(
                    ("没有可用的规则文件" if zh else "No available rules files"),
                    session_id=session.session_id,
                )
                return
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "查看规则" if zh else "View Rules",
                        "command": "rules",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "skills":
            from illusion.skills.loader import load_skill_registry

            skill_registry = load_skill_registry(session.bundle.cwd)
            skills = skill_registry.list_skills()

            if not skills:
                await self._emit(
                    BackendEvent(type="error", message="No skills available."),
                    session_id=session.session_id,
                )
                return

            options = []
            for skill in skills:
                source = f" [{skill.source}]"
                first_line = (
                    skill.description.split("\n", 1)[0][:60]
                    if skill.description
                    else ("（空）" if zh else "(empty)")
                )
                options.append(
                    {
                        "value": skill.name,
                        "label": f"{skill.name}{source}",
                        "description": first_line,
                    }
                )

            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "查看技能" if zh else "View Skills",
                        "command": "skills",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "context":
            current_window = settings.context_window
            # 上下文占用：最后一次 API 调用的真实值 + 新增消息估算
            estimated = session.engine.current_context_tokens()
            percentage = round(estimated * 100 / current_window) if current_window > 0 else 0
            options = [
                {
                    "value": "__change_window__",
                    "label": "修改上下文窗口大小" if zh else "Change context window size",
                    "description": f"当前: {current_window:,} tokens"
                    if zh
                    else f"Current: {current_window:,} tokens",
                },
                {
                    "value": "__usage__",
                    "label": "查看上下文使用情况" if zh else "View context usage",
                    "description": f"已用: ~{estimated:,} / {current_window:,} tokens ({percentage}%)"
                    if zh
                    else f"Used: ~{estimated:,} / {current_window:,} tokens ({percentage}%)",
                },
            ]
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "上下文管理" if zh else "Context Management",
                        "command": "context",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        if command == "context-window":
            current = settings.context_window
            preset_values = [128_000, 200_000, 512_000, 1_000_000]
            if current not in preset_values:
                preset_values.append(current)
            preset_values.sort()
            options = [
                {
                    "value": str(v),
                    "label": f"{v:,} tokens",
                    "active": v == current,
                }
                for v in preset_values
            ]
            options.append(
                {
                    "value": "__custom__",
                    "label": "其他（自定义输入）" if zh else "Other (custom)",
                }
            )
            await self._emit(
                BackendEvent(
                    type="select_request",
                    modal={
                        "kind": "select",
                        "title": "上下文窗口大小" if zh else "Context Window Size",
                        "command": "context-window",
                    },
                    select_options=options,
                ),
                session_id=session.session_id,
            )
            return

        await self._emit_command_error(
            (f"/{command} 暂无可选项" if zh else f"No selector available for /{command}"),
            session_id=session.session_id,
        )

    def _model_select_options(self, current_model: str) -> list[dict[str, object]]:
        """从 settings.json 的 env_N 配置中提取所有实际可用的模型。"""
        assert self._bundle is not None
        settings = self._bundle.current_settings()
        envs = settings.list_envs()

        seen: set[str] = set()
        options: list[dict[str, object]] = []

        # 当前模型排第一位（value 用 model 引用，label 用显示名）
        if settings.model:
            seen.add(settings.model)
            options.append(
                {
                    "value": settings.model,
                    "label": current_model,
                    "description": "Current",
                    "active": True,
                }
            )

        # 遍历所有 env，提取 model_N
        for env_key, env in envs.items():
            for model_key, model_name in env.list_models().items():
                ref = f"{env_key}.{model_key}"
                if ref in seen:
                    continue
                seen.add(ref)
                is_current = ref == settings.model
                options.append(
                    {
                        "value": ref,
                        "label": model_name,
                        "description": f"{env_key} ({env.api_format})",
                        "active": is_current,
                    }
                )

        return options

    @contextlib.asynccontextmanager
    async def _acquire_modal_lock(self, session_id: str) -> AsyncIterator[None]:
        """获取指定会话的 modal 串行锁（同会话排队，跨会话不阻塞）。

        前端 modal 按会话路由（patchView(sid)），不同会话的 modal 可同时
        显示——全局串行会让一个会话的长等待（如 ask_user_question 15 分钟
        等待）阻塞其他所有会话的确认。同会话内 modal 是单例仍需串行，前
        一个完成后自然后续继续。
        """
        lock = self._modal_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._modal_locks[session_id] = lock
        async with lock:
            yield

    async def _ask_permission(
        self, session_id: str, tool_name: str, reason: str, high_risk: bool = False
    ) -> bool:
        """请求用户权限确认。

        如果工具在本会话内已获允许，则直接允许。
        否则通过 WebSocket 发送权限请求模态框，等待用户响应。

        Args:
            session_id: 发起请求的会话 ID（modal 事件携带，前端按会话展示）
            tool_name: 工具名称
            reason: 权限请求原因
            high_risk: 是否为高危操作（如 rm / git reset --hard），
                高危只提供两选项（允许一次 / 拒绝），不可会话级豁免

        Returns:
            bool: 用户是否允许
        """
        # 如果工具在本会话内已获允许，则直接允许（不持久化）。
        # 高危操作（high_risk）不可被会话级豁免：即使工具名已放行，仍须重新确认，
        # 防止"本次会话允许"被用作高危命令（如 rm -rf）的通行证。
        if not high_risk and tool_name in self._session_allowed_tools:
            return True
        session = self._sessions.get(session_id)
        if session is not None:
            session.awaiting_input = True
            await self._update_phase(session, "awaiting_input")
            # 实时推送列表：侧栏 phase=awaiting_input 立即可见（不等到行结束）
            self._create_background_task(self._push_sessions())
        # 同会话 modal 串行排队：前端 modal 是单例，前一个完成后自然后续
        # 继续；跨会话互不阻塞（锁按会话隔离）
        async with self._acquire_modal_lock(session_id):
            request_id = uuid4().hex
            future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._permission_requests[request_id] = future
            await self._emit(
                BackendEvent(
                    type="modal_request",
                    modal={
                        "kind": "permission",
                        "request_id": request_id,
                        "tool_name": tool_name,
                        "reason": reason,
                        "high_risk": high_risk,
                    },
                ),
                session_id=session_id,
            )
            # 权限 toast：用户切离界面时（前端按焦点/可见性判定）仍能感知
            # 等待中的权限确认，避免任务静默卡在授权环节
            from illusion.config.i18n import t as _t

            await self._emit_toast(
                "permission",
                "info",
                _t("toast_title_permission"),
                reason.strip() or tool_name,
                session_id=session_id,
            )
            try:
                # 等待用户响应：所有会话的权限请求统一 285s 超时（超时按
                # "超时拒绝"处理，错误回流为工具结果且清理弹窗，防止
                # "未确认权限 + 超时"导致弹窗遗留）。
                from illusion.engine.query import wait_for_permission_decision

                return await wait_for_permission_decision(future, tool_name)
            finally:
                # 兜底：请求被放弃（超时/取消）时确保 future 不被悬挂，
                # 防止仍持有引用的等待路径永久阻塞
                if not future.done():
                    future.set_result(False)
                self._permission_requests.pop(request_id, None)
                if session is not None:
                    session.awaiting_input = False
                # 清理前端的权限弹窗：正常响应路径前端已自行关闭（重复发送
                # modal=None 无害），超时/取消路径必须显式关闭，防止弹窗残留
                await self._emit(
                    BackendEvent(type="modal_request", modal=None),
                    session_id=session_id,
                )

    async def _ask_question(
        self, session_id: str, question: str, questions: object = None
    ) -> str | dict[Any, Any]:
        """向用户提问并等待回答。

        Args:
            session_id: 发起请求的会话 ID（modal 事件携带，前端按会话展示）
            question: 提问内容
            questions: 结构化问题数据（可选）

        Returns:
            str | dict[str, Any]: 用户回答
        """
        session = self._sessions.get(session_id)
        if session is not None:
            session.awaiting_input = True
            await self._update_phase(session, "awaiting_input")
            self._create_background_task(self._push_sessions())
        # 同会话 modal 串行排队：前端 modal 是单例，前一个完成后自然后续
        # 继续；跨会话互不阻塞（锁按会话隔离）
        async with self._acquire_modal_lock(session_id):
            request_id = uuid4().hex
            future: asyncio.Future[str | dict[Any, Any]] = asyncio.get_running_loop().create_future()
            self._question_requests[request_id] = future
            # 优先使用显式传入的结构化问题数据，回退到会话最后工具输入
            questions_data = questions
            if questions_data is None and session is not None:
                tool_input = session.last_tool_inputs.get("ask_user_question", {})
                questions_data = tool_input.get("questions")
            # 如果是 pydantic 模型列表，转为 dict[str, Any]
            if questions_data is not None and isinstance(questions_data, list):
                questions_data = [
                    q.model_dump() if hasattr(q, "model_dump") else q for q in questions_data
                ]
            modal_payload: dict[str, Any] = {
                "kind": "question",
                "request_id": request_id,
                "question": question,
            }
            if questions_data:
                modal_payload["questions"] = questions_data
            await self._emit(
                BackendEvent(
                    type="modal_request",
                    modal=modal_payload,
                ),
                session_id=session_id,
            )
            # 提问 toast：回答等待最长可达 15 分钟，用户不在界面时
            # 需要系统级提醒兜底
            from illusion.config.i18n import t as _t

            await self._emit_toast(
                "ask",
                "info",
                _t("toast_title_ask"),
                question,
                session_id=session_id,
            )
            try:
                # 等待用户回答：提问/沙箱确认统一超时（沙箱确认 285s 超时
                # 拒绝并清理弹窗；ask_user_question 普通问答 15 分钟超时返回
                # 占位答案由 agent 自行决策）。
                from illusion.engine.query import wait_for_ask_user_decision

                # 沙箱确认复用本回调。双条件判定避免误判：questions header 固定
                # "沙箱"/"Sandbox"（query.py 写死），且 question 文本以沙箱分支
                # 的固定前缀开头——用户自定义 header="沙箱" 的 ask_user_question
                # 不会被归类为沙箱确认
                sandbox_confirm = bool(
                    questions_data
                    and isinstance(questions_data, list)
                    and all(
                        isinstance(q, dict) and q.get("header") in ("沙箱", "Sandbox")
                        for q in questions_data
                    )
                    and question.startswith(("沙箱限制：「", "Sandbox restriction:"))
                )
                return await wait_for_ask_user_decision(
                    future, "sandbox confirmation" if sandbox_confirm else "ask_user_question"
                )
            finally:
                # 兜底：请求被放弃（超时/取消）时确保 future 不被悬挂
                if not future.done():
                    future.set_result("")
                self._question_requests.pop(request_id, None)
                if session is not None:
                    session.awaiting_input = False
                # 清理前端的提问/确认弹窗：超时/取消路径必须显式关闭，防残留
                await self._emit(
                    BackendEvent(type="modal_request", modal=None),
                    session_id=session_id,
                )

    async def _ask_plan_approval(self, session_id: str, plan: str) -> tuple[bool, str]:
        """向用户展示计划并等待审批。

        先将计划内容作为 plan 消息写入对话流，再复用 question 模态让用户选择批准或拒绝。
        用户可通过"其他"选项输入反馈文字。

        Args:
            session_id: 发起请求的会话 ID（modal 事件携带，前端按会话展示）
            plan: 计划内容（Markdown 格式）

        Returns:
            tuple[bool, str]: (是否批准, 用户反馈)
        """
        # 将计划写入对话流
        await self._emit(
            BackendEvent(
                type="transcript_item",
                item=TranscriptItem(role="plan", text=plan),
            ),
            session_id=session_id,
        )
        # 复用 question 模态，提供批准/拒绝选项
        from illusion.config.i18n import t as _t

        session = self._sessions.get(session_id)
        if session is not None:
            session.awaiting_input = True
            await self._update_phase(session, "awaiting_input")
            self._create_background_task(self._push_sessions())
        # 同会话 modal 串行排队：前端 modal 是单例，前一个完成后自然后续
        # 继续；跨会话互不阻塞（锁按会话隔离）
        async with self._acquire_modal_lock(session_id):
            request_id = uuid4().hex
            future: asyncio.Future[str | dict[Any, Any]] = asyncio.get_running_loop().create_future()
            self._question_requests[request_id] = future
            approve_label = _t("plan_approve")
            reject_label = _t("plan_reject")
            modal_payload: dict[str, Any] = {
                "kind": "question",
                "request_id": request_id,
                "question": _t("plan_approval"),
                "plan": plan,
                "questions": [
                    {
                        "question": _t("plan_approve_question"),
                        "header": "approval",
                        "options": [
                            {"label": approve_label, "description": _t("plan_start_impl")},
                            {"label": reject_label, "description": _t("plan_return_mode")},
                        ],
                        "multiSelect": False,
                    }
                ],
            }
            # 计划文件路径：前端"打开"按钮据此在右栏文件预览中打开计划文件
            from illusion.config.plan_file import DEFAULT_SESSION_ID, get_plan_file_path
            plan_file = get_plan_file_path(session_id or DEFAULT_SESSION_ID)
            if plan_file.is_file():
                modal_payload["plan_path"] = str(plan_file)
            await self._emit(
                BackendEvent(
                    type="modal_request",
                    modal=modal_payload,
                ),
                session_id=session_id,
            )
            # 计划审批同样属于询问类 toast：审批是有界等待（285s 超时按
            # 拒绝处理），离开界面的用户需要及时感知
            await self._emit_toast(
                "ask",
                "info",
                _t("toast_title_ask"),
                _t("plan_approval"),
                session_id=session_id,
            )
            try:
                # 计划审批是安全闸门：285s 有界等待，超时按拒绝处理
                # （与权限确认一致，避免无限阻塞的孤儿 modal）
                from illusion.engine.query import AGENT_PERMISSION_TIMEOUT_SECONDS

                try:
                    answer = await asyncio.wait_for(
                        future, timeout=AGENT_PERMISSION_TIMEOUT_SECONDS
                    )
                except asyncio.TimeoutError:
                    return False, "Plan approval timed out"
                # 解析用户回答
                answer = str(answer).strip()
                if answer == f"1. {approve_label}" or answer == approve_label:
                    return True, ""
                elif answer == f"2. {reject_label}" or answer == reject_label:
                    return False, ""
                else:
                    # 用户通过"其他"输入的反馈文字
                    return False, answer
            finally:
                self._question_requests.pop(request_id, None)
                if session is not None:
                    session.awaiting_input = False
                # 与 _ask_permission/_ask_question 一致：超时/取消/异常路径
                # 显式关闭计划审批弹窗，防残留
                await self._emit(
                    BackendEvent(type="modal_request", modal=None),
                    session_id=session_id,
                )

    async def _stop_active_line(self, session_id: str | None = None) -> None:
        """停止指定会话的回合；用户主动停止时暂停 active goal。"""
        from illusion.config.i18n import t as _t
        from illusion.ui.runtime import stop_session_work

        session = self._resolve_session(session_id)
        if session is None:
            return
        session.stopping = True
        try:
            stopped = await stop_session_work(
                session.engine,
                session.bundle,
                session.active_line_task,
                session_ids=[session.session_id],
            )
            if not stopped:
                await self._emit(
                    BackendEvent(
                        type="command_result",
                        command_result_data={"message": _t("no_active_task"), "type": "info"},
                    ),
                    session_id=session.session_id,
                )
            else:
                session.busy = False
                await self._update_phase(session, "idle")
                await self._emit(
                    BackendEvent(type="modal_request", modal=None),
                    session_id=session.session_id,
                )
                stopped_message = _t("task_stopped")
                await self._emit(
                    BackendEvent(
                        type="transcript_item",
                        item=TranscriptItem(role="system", text=stopped_message),
                    ),
                    session_id=session.session_id,
                )
                await self._emit_toast(
                    "task_stopped",
                    "info",
                    _t("toast_title_task_stopped"),
                    session.summary or stopped_message,
                    session_id=session.session_id,
                )
                await self._emit(self._status_snapshot())
                await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))
                await self._emit(
                    BackendEvent(type="line_complete"), session_id=session.session_id
                )
                await self._push_sessions()
        finally:
            session.stopping = False
        if session.pending_inputs and not session.busy:
            self._schedule_followup(session)

    async def _update_phase(self, session: SessionRuntime, phase: str) -> None:
        """更新会话阶段。

        Args:
            session: 目标会话运行时
            phase: 新的会话阶段（idle/thinking/tool_executing/awaiting_input）
        """
        assert self._bundle is not None
        session.phase = phase
        # 阶段写入会话所在 bundle 的 app_state（多工作区各 bundle 独立）
        session.bundle.app_state.set(phase=phase)

    async def _write_loop(self) -> None:
        """单一消费者：串行化所有 WebSocket 写入。

        所有 _emit() 调用通过 _write_queue，确保 FIFO 排序和无并发 WebSocket 写入。
        收到 QueueShutDown 后退出循环；写入异常时只记录日志，不退出（与原版
        asyncio.Lock 实现一致），避免瞬态错误导致写循环永久退出、后续所有事件
        （如 modal_request modal=None、task_stopped、line_complete）丢失，
        进而引发权限模态框不消失、Ctrl+X 看似无效等连锁问题。
        """
        while True:
            try:
                event = await self._write_queue.get()
            except QueueShutDown:
                break
            try:
                payload = event.model_dump_json()
                await self._websocket.send_text(payload)
            except (WebSocketDisconnect, RuntimeError, OSError, ValueError, TypeError):
                # 不 break：瞬态写入失败不应终止写循环，否则后续事件全部丢失。
                # 真正的连接断开由 _read_requests 的 WebSocketDisconnect 处理，
                # 它会入队 shutdown 请求并调用 _shutdown 关闭队列。
                log.debug("WebSocket 写入失败，跳过本次发送")

    async def _emit(self, event: BackendEvent, *, session_id: str | None = None) -> None:
        """入队事件给写循环。非阻塞。

        Args:
            event: 要发送的后端事件
            session_id: 可选：标记事件归属会话（前端按此路由到会话视图）
        """
        if session_id:
            event.session_id = session_id
        try:
            self._write_queue.put_nowait(event)
        except QueueShutDown:
            pass  # 正在关闭，丢弃事件

    async def _emit_toast(
        self,
        kind: str,
        level: str,
        title: str,
        body: str = "",
        *,
        session_id: str | None = None,
    ) -> None:
        """按通知开关下发 toast 事件（开关关闭时静默跳过）。

        用户是否在场由前端判定（监管中不弹、页面隐藏时透传系统级通知），
        后端只负责按 settings.json 开关过滤与文案本地化。

        Args:
            kind: 类别（task_complete / task_stopped / ask / permission）
            level: 展示级别（success / error / info）
            title: 已本地化的标题
            body: 已本地化的正文
            session_id: 可选：事件归属会话 ID
        """
        event = build_toast_event(kind, level, title, body)
        if event is None:
            return
        await self._emit(event, session_id=session_id)

    async def _emit_command_error(
        self,
        message: str,
        *,
        session_id: str | None = None,
        finish: bool = True,
    ) -> None:
        """下发命令执行反馈（错误）：经 toast 通道，不写入会话转录。

        斜杠命令的选择器空态、未知命令等"用户操作反馈型"错误属于
        即时告知信息——主会话是任务对话的持久记录，不应混入这类
        一次性提示；前端以红色 toast 呈现并自动消失。

        默认随后补发 line_complete 解除前端 busy——多数调用点是选择器
        的早退分支，历史上只发事件不解 busy，导致"跑一次指令会话就
        卡在运行态"。若外层已有统一的行收尾（line_complete）则传
        finish=False 防止双发。

        Args:
            message: 已本地化的错误描述
            session_id: 事件归属会话 ID
            finish: 是否随事件补发 line_complete（默认 True）
        """
        await self._emit(
            BackendEvent(
                type="command_result",
                command_result_data={"message": message, "type": "error"},
            ),
            session_id=session_id,
        )
        if finish:
            await self._emit(BackendEvent(type="line_complete"), session_id=session_id)

    async def _handle_agent_wizard_init(self, req: FrontendRequest) -> None:
        """处理 agent_wizard_init：返回可用工具/模型列表。"""
        assert self._bundle is not None
        bundle = self._active_bundle() or self._bundle
        tools = list_available_tools(bundle.tool_registry)
        models = list_available_models(bundle.app_state)
        await self._emit(BackendEvent(type="agent_wizard_init_response", tools=tools, models=models))

    async def _handle_agent_wizard_submit(self, req: FrontendRequest) -> None:
        """处理 agent_wizard_submit：校验并写入 agent 定义文件。

        项目级创建时 req.cwd 指定目标工作区（缺省为活跃会话所在工作区），
        使 agent 定义写入该工作区的 .illusion/agents/ 目录。
        """
        assert self._bundle is not None
        bundle = self._active_bundle() or self._bundle
        target_cwd = (req.cwd or "").strip() or bundle.cwd
        fields = req.fields or {}
        scope = req.scope or "user"
        errors = validate_agent_definition(fields, target_cwd)
        if errors:
            await self._emit(BackendEvent(type="agent_wizard_result", success=False, errors=errors))
            return
        try:
            path = write_agent_definition(fields, scope, target_cwd)
        except OSError as exc:
            await self._emit(BackendEvent(type="agent_wizard_result", success=False, errors={"_": str(exc)}))
            return
        await self._emit(BackendEvent(type="agent_wizard_result", success=True, path=str(path)))
        # 新 agent 需要立即可见于派发描述与右栏 agents 区块
        await self._web_api._push_agents()
        await self._web_api._refresh_resources_after_agent_op()

    async def _handle_agent_generate_request(self, req: FrontendRequest) -> None:
        """处理 agent_generate_request：LLM 辅助生成 agent 配置。

        使用发起会话的引擎生成草稿，响应事件携带会话 ID。
        """
        assert self._bundle is not None
        request_id = req.request_id or ""
        session = self._resolve_session(req.session_id)
        if session is None:
            return
        engine = session.engine
        existing = [a.name for a in get_all_agent_definitions()]
        try:
            generated = await generate_agent_from_description(
                req.prompt or "", req.model or "inherit", existing, engine,
            )
            await self._emit(BackendEvent(
                type="agent_generate_response",
                request_id=request_id,
                agent={"identifier": generated.identifier, "when_to_use": generated.when_to_use, "system_prompt": generated.system_prompt},
            ), session_id=session.session_id)
        except Exception as exc:  # noqa: BLE001
            await self._emit(BackendEvent(
                type="agent_generate_response",
                request_id=request_id,
                error=str(exc),
            ), session_id=session.session_id)

    async def _push_update_notice(self) -> None:
        """异步查询 PyPI 最新版本，若有新版本则推送 update_available 事件。

        带进程级缓存（1 小时 TTL），避免每次连接都查询 PyPI；
        检查失败（网络等）静默跳过，不打扰用户。
        """
        global _update_check
        try:
            if self._ws_closed or not self._running:
                return
            from illusion.commands.misc import _check_pypi_latest, _get_current_version

            now = time.time()
            if _update_check is None or now - _update_check["at"] > _UPDATE_CHECK_TTL:
                latest = await asyncio.to_thread(_check_pypi_latest)
                _update_check = {"latest": latest, "at": now}
            latest = _update_check.get("latest")
            if not latest:
                return
            from packaging.version import Version

            current = _get_current_version()
            if Version(latest) > Version(current):
                await self._emit(
                    BackendEvent(type="update_available", latest_version=latest)
                )
        except Exception:
            log.debug("版本检查失败，静默跳过", exc_info=True)

    def _create_background_task(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """创建 fire-and-forget task 并保留强引用，防止 GC 回收未完成 task。

        Args:
            coro: 要执行的协程

        Returns:
            asyncio.Task: 创建的 task，完成后自动从 _dispatch_tasks 移除
        """
        task = asyncio.create_task(coro)
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)
        return task

    def _resolve_pending_futures(self) -> None:
        """resolve 所有 pending permission/question futures，防止永久阻塞。"""
        for fut in self._permission_requests.values():
            if not fut.done():
                fut.set_result(False)  # 默认拒绝
        self._permission_requests.clear()

        for quest_fut in self._question_requests.values():
            if not quest_fut.done():
                quest_fut.set_result("")  # 默认空答
        self._question_requests.clear()

    async def _shutdown(self) -> None:
        """优雅关闭，按严格顺序释放资源。

        不包含 stderr 卸载、SIGINT 移除、stdin 线程停止、runtime 关闭
        （runtime 由 run() finally 块关闭）。
        """
        # 0. 移除本宿主注册的实时监听器
        for sid in list(getattr(self, "_execution_listeners", {})):
            self._unbind_progress_listener(sid)

        # 1. resolve 所有 pending permission/question futures
        self._resolve_pending_futures()

        # 2. 取消周期状态更新 task
        if self._periodic_task is not None and not self._periodic_task.done():
            self._periodic_task.cancel()
            try:
                await self._periodic_task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("周期状态更新 task 关闭异常")

        # 2'. 取消 cron 委托拉取循环
        if self._cron_poll_task is not None and not self._cron_poll_task.done():
            self._cron_poll_task.cancel()
            try:
                await self._cron_poll_task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("cron 委托拉取循环关闭异常")

        # 3. 取消所有会话行任务并关闭会话引擎（初始引擎由 run() finally 的
        #    close_runtime 负责，此处跳过避免双重关闭）
        for session in list(self._sessions.values()):
            if session.bundle is self._bundle:
                continue  # 初始会话：共享 bundle，由 close_runtime 统一关闭
            if session.active_line_task is not None and not session.active_line_task.done():
                session.active_line_task.cancel()
            try:
                await session.engine.aclose()
            except Exception:
                log.exception("关闭会话 %s 引擎失败", session.session_id)
        self._sessions.clear()

        # 4. gather 所有 dispatch tasks（return_exceptions=True 不抛异常）
        if self._dispatch_tasks:
            await asyncio.gather(*self._dispatch_tasks, return_exceptions=True)
            self._dispatch_tasks.clear()

        # 5. 关闭写队列 + 等写循环排空（_write_queue.shutdown() 唤醒 _write_loop）
        self._write_queue.shutdown()
        if self._write_task is not None and not self._write_task.done():
            try:
                await self._write_task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("写循环 task 关闭异常")

        # 6. 标记停止
        self._running = False


__all__ = ["WebBackendHost", "WebHostConfig"]
