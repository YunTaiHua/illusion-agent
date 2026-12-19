"""
Web 专属请求分发层模块
======================

本模块实现 WebApiDispatcher，专门处理所有 ``web_*`` 前缀的前端请求类型。
与 ws_host.WebBackendHost 的 terminal 共用路径（submit_line/apply_select_command 等）
隔离，避免 web 端操作与 terminal 端命令流程相互干扰。

设计要点：
    - 持有 host 引用（共享 bundle、emit、状态锁等基础设施）
    - 每类 web_* 请求对应一个 handle_* 方法，保持单一职责
    - 设置类写入复用统一的 _apply_setting 私有函数（DRY）
    - 不经过 handle_line，避免触发 transcript_item/hook reload 等 terminal 副作用

类说明：
    - WebApiDispatcher: Web 专属请求分发器

使用示例：
    >>> dispatcher = WebApiDispatcher(host)
    >>> await dispatcher.handle(request)
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from illusion.commands.registry import create_default_command_registry
from illusion.commands.session import resume_handler as _resume_handler
from illusion.commands.types import CommandContext, CommandResult
from illusion.config.settings import (
    load_settings as _load_settings,
)
from illusion.config.settings import (
    save_settings as _save_settings,
)
from illusion.permissions import PermissionMode
from illusion.services.file_history import (
    cleanup_file_history as _cleanup_file_history,
)
from illusion.services.session_reference import (
    session_mention_candidates as _session_mention_candidates,
)
from illusion.services.session_storage import (
    delete_session_by_id as _delete_session_by_id,
)
from illusion.services.session_storage import (
    list_session_snapshots as _list_session_snapshots,
)
from illusion.ui.command_catalog import slash_resource_entries

# @ 提及补全候选收集（terminal 与 web 共享，见 illusion.ui.file_mentions）
from illusion.ui.file_mentions import (
    file_mention_candidates as _file_mention_candidates,
)
from illusion.ui.file_mentions import (
    normalize_mention_query as _normalize_mention_query,
)
from illusion.ui.file_mentions import (
    tree_entry_visible as _tree_entry_visible,
)
from illusion.ui.protocol import BackendEvent, FrontendRequest
from illusion.ui.runtime import RuntimeBundle, build_session_engine, user_replay_item
from illusion.ui.web.session_runtime import SessionRuntime

if TYPE_CHECKING:
    from illusion.browser import BrowserManager
    from illusion.hooks.loader import HookRegistry
    from illusion.ui.web.ws_host import WebBackendHost


def is_plugin_toggle_command(line: str) -> bool:
    """只识别命令注册表和 /plugin handler 都会作为启停写操作分发的输入。"""
    command, _, args = line.strip().partition(" ")
    if command != "/plugin":
        return False
    tokens = args.split(maxsplit=1)
    return len(tokens) == 2 and tokens[0] in ("enable", "disable")


def build_replay_items(replay_messages: list[Any] | None) -> list[dict[str, Any]]:
    """将重放消息转换为 TranscriptItem 载荷列表。

    供 WebApiDispatcher.handle_web_restore_session 和
    ws_host.WebBackendHost._restore_session 共用，消除重复逻辑。

    Args:
        replay_messages: ConversationMessage 列表（可能为 None）

    Returns:
        list[Any]: 转录项字典列表（role/text/reasoning/tool_name 等）
    """
    if not replay_messages:
        return []
    from illusion.engine.messages import ToolResultBlock, ToolUseBlock
    items: list[dict[str, Any]] = []
    # 保存 tool_use_id -> tool_name 的映射
    tool_name_map: dict[str, str] = {}
    for msg in replay_messages:
        if msg.role == "user":
            # 跳过后台任务完成通知、goal harness 注入消息与会话引用快照：
            # 仅注入 LLM，不参与前端重放渲染
            if msg.is_user_submission:
                items.append(user_replay_item(msg))
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    items.append({
                        "role": "tool_result",
                        "text": block.text_content,
                        "tool_use_id": block.tool_use_id,
                        "tool_name": tool_name_map.get(block.tool_use_id, "tool"),
                        "is_error": block.is_error,
                    })
        elif msg.role == "assistant":
            reasoning = msg.thinking_text.strip()
            assistant_text = msg.text.strip()
            has_tool_use = any(isinstance(b, ToolUseBlock) for b in msg.content)
            if has_tool_use:
                # 保留 reasoning 与工具前导 text（原实现 text 置空，
                # 恢复会话后工具前导 text 丢失）；先 assistant 后 tool，
                # 与 runtime.py 重放顺序及直播时序一致
                if reasoning or assistant_text:
                    item: dict[str, Any] = {"role": "assistant", "text": assistant_text}
                    if reasoning:
                        item["reasoning"] = reasoning
                    items.append(item)
                # 添加工具调用信息
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        tool_name_map[block.id] = block.name
                        items.append({
                            "role": "tool",
                            "text": block.name,
                            "tool_name": block.name,
                            "tool_input": block.input,
                            "tool_use_id": block.id,
                        })
            elif assistant_text or reasoning:
                items.append({
                    "role": "assistant",
                    "text": assistant_text,
                    **({"reasoning": reasoning} if reasoning else {}),
                })
    return items

log = logging.getLogger(__name__)

# 同一 Web 事件循环的各连接串行执行启停直到 purge 完成。空闲锁随请求释放。
_plugin_toggle_locks: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakValueDictionary()

# === 长会话分页恢复（左侧轮次导航数据源）===

# 恢复会话时下发最近 N 轮（更早轮次由 web_request_history 按页拉取）
RESTORE_PAGE_TURNS = 10
# 单页历史轮次拉取量（"加载更多"每次一页）
HISTORY_PAGE_TURNS = 5
_OUTLINE_PROMPT_LIMIT = 80
_OUTLINE_RESPONSE_LIMIT = 120


def _clip_preview(text: str, limit: int) -> str:
    """折叠空白并截断到预览预算（超长补省略号）。"""
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)] + "…"


def build_turn_outline(replay_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从全量重放条目构建轮次大纲（含未载入轮次的预览）。

    轮界与前端 useStableTurns 一致：user 条目开新轮。prompt 取该轮
    首条用户消息，response 取该轮最后一条有文本的助手回复（流式期间
    前端用本地已载入数据覆盖后缀，大纲只承担"未载入前缀"的预览）。

    Args:
        replay_items: build_replay_items 的输出（已过滤命令/通知消息）

    Returns:
        list[dict[str, Any]]: [{turn, prompt, response}]（turn 从 1 起）
    """
    entries: list[dict[str, Any]] = []
    for item in replay_items:
        role = item.get("role")
        if role == "user":
            entries.append({
                "turn": len(entries) + 1,
                "prompt": _clip_preview(str(item.get("text") or ("[Image attachment]" if item.get("images") else "")), _OUTLINE_PROMPT_LIMIT),
                "response": "",
            })
        elif role == "assistant" and entries:
            text = str(item.get("text") or "").strip()
            if text:
                entries[-1]["response"] = _clip_preview(text, _OUTLINE_RESPONSE_LIMIT)
    return entries


def slice_replay_items_by_turns(
    replay_items: list[dict[str, Any]], first_turn: int, last_turn: int
) -> list[dict[str, Any]]:
    """按轮号区间（1-based，闭区间）切片重放条目。

    user 条目开新轮并归属新轮；切片不会把一轮从中间切开。

    Args:
        replay_items: 全量重放条目
        first_turn: 起始轮号（含）
        last_turn: 结束轮号（含）

    Returns:
        list[dict[str, Any]]: 区间内的条目（保持原顺序）
    """
    if last_turn < first_turn:
        return []
    turns = 0
    out: list[dict[str, Any]] = []
    for item in replay_items:
        if item.get("role") == "user":
            turns += 1
            if turns > last_turn:
                break
        if first_turn <= turns:
            out.append(item)
    return out


def paginate_replay_page(
    replay_items: list[dict[str, Any]], page_turns: int = RESTORE_PAGE_TURNS
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """计算恢复下发的最近一页：返回 (全量大纲, 页内条目, 已载入最小轮号)。

    Args:
        replay_items: 全量重放条目
        page_turns: 页大小（轮数）

    Returns:
        tuple[list, list, int]: (turn_outline, page_items, first_loaded_turn)
    """
    outline = build_turn_outline(replay_items)
    total = len(outline)
    first = max(1, total - page_turns + 1)
    page = slice_replay_items_by_turns(replay_items, first, total)
    return outline, page, first


# 浏览器错误里由「标签页/浏览器被用户关闭或桌面面板已关」引起的一类：后台
# 导航/抓帧与关闭操作并发（页面加载中关闭标签页/浏览器等）时会抛出，属于
# 用户主动关闭的连带中断，不应作为错误 toast 打扰用户（关闭结果本身已由
# browser_state 推送表达）。ERR_ABORTED 不单独匹配——被后续导航抢占的
# ERR_ABORTED 可能是真实失败，只在带 frame detached 等关闭特征时才静默。
_TAB_CLOSED_ERROR_RE = re.compile(
    r"Unknown tab:|Target (?:page|browser|tab).*(?:closed|crashed)|Target crashed"
    r"|(?:has been|was) closed|frame was detached|guest is not attached",
    re.IGNORECASE,
)


class WebApiDispatcher:
    """Web 专属请求分发器。

    处理所有 ``web_*`` 前缀的前端请求。持有 host 引用以复用 bundle、
    emit 写锁、状态快照等基础设施，但请求处理逻辑独立于 terminal 路径。

    Attributes:
        _host: WebBackendHost 实例（提供 bundle/emit/_busy 等访问）
    """

    def __init__(self, host: WebBackendHost) -> None:
        """初始化分发器。

        Args:
            host: WebBackendHost 实例
        """
        self._host = host

    @staticmethod
    def _browser_error_message(exc: Exception) -> str | None:
        """把浏览器异常转成 toast 文案；用户关闭引发的连带错误返回 None。"""
        message = str(exc)
        if _TAB_CLOSED_ERROR_RE.search(message):
            return None
        return message

    async def _report_browser_error(self, exc: Exception) -> None:
        """浏览器错误统一上报入口（关闭类连带错误静默）。"""
        message = self._browser_error_message(exc)
        if message is not None:
            await self._emit(BackendEvent(type="error", message=message))

    async def _schedule_browser_capture(self, manager: Any, tab_id: str | None) -> None:
        """后台抓帧 + 轻量状态推送（URL 栏同步）；抓帧不阻塞分发循环。"""
        if manager is None or not manager.is_open:
            return
        manager.schedule_capture(tab_id)
        await self._push_browser_state(manager)

    async def handle(self, request: FrontendRequest) -> None:
        """分发 web_* 请求到对应的 handle_* 方法。

        所有 handler 异常在此隔离，转译为 error 事件发送给前端，不向主循环冒泡——
        否则任一 web_* 处理异常都会拖垮整个 WebSocket host（表现为后续 emit 报
        "WebSocket write error"）。

        Args:
            request: 前端请求（type 以 web_ 开头）
        """
        handler = self._dispatch_table().get(request.type)
        if handler is None:
            await self._emit(BackendEvent(
                type="error",
                message=f"未实现的 web 请求类型: {request.type}",
            ))
            return
        try:
            await handler(request)
        except Exception as exc:
            log.exception("处理 web 请求 %s 时发生异常", request.type)
            # 异常隔离：发 error 事件而非冒泡，避免拖垮 host
            try:
                if request.type == "web_plugin_toggle":
                    await self.emit_plugin_toggle_error(f"切换插件失败: {exc}", request.cwd)
                    return
                if request.type == "web_query":
                    await self._emit_query_error(request, f"处理 {request.type} 失败: {exc}")
                    return
                await self._emit(BackendEvent(
                    type="error",
                    message=f"处理 {request.type} 失败: {exc}",
                ))
                # 尝试恢复 busy 态，避免前端卡在 loading
                await self._emit(BackendEvent(type="line_complete"))
            except Exception:
                # 连发 error 都失败时只能记录，不再冒泡
                log.exception("发送 web 异常 error 事件也失败")

    def _dispatch_table(self) -> dict[str, Callable[[FrontendRequest], Awaitable[None]]]:
        """返回请求类型到处理方法的映射表。

        Returns:
            dict[str, Any]: {请求类型字符串: 异步处理方法}
        """
        return {
            "web_new_session": self.handle_web_new_session,
            "web_restore_session": self.handle_web_restore_session,
            "web_fork_session": self.handle_web_fork_session,
            "web_request_history": self.handle_web_request_history,
            "web_delete_sessions": self.handle_web_delete_sessions,
            "web_set_setting": self.handle_web_set_setting,
            "web_request_sessions": self.handle_web_request_sessions,
            "web_request_models": self.handle_web_request_models,
            "web_refresh_status": self.handle_web_refresh_status,
            "web_request_resources": self.handle_web_request_resources,
            "web_request_file_tree": self.handle_web_request_file_tree,
            "web_request_git_status": self.handle_web_request_git_status,
            "web_read_file": self.handle_web_read_file,
            "web_read_media": self.handle_web_read_media,
            "web_file_diff": self.handle_web_file_diff,
            "web_request_agent_tasks": self.handle_web_request_agent_tasks,
            "web_execution_events": self.handle_web_execution_events,
            "web_task_output": self.handle_web_task_output,
            "web_stop_task": self.handle_web_stop_task,
            "web_request_session_files": self.handle_web_request_session_files,
            "web_read_session_file": self.handle_web_read_session_file,
            "web_request_file_mentions": self.handle_web_request_file_mentions,
            "web_query": self.handle_web_query,
            "web_queue_action": self.handle_web_queue_action,
            "web_request_workspaces": self.handle_web_request_workspaces,
            "web_add_workspace": self.handle_web_add_workspace,
            "web_remove_workspace": self.handle_web_remove_workspace,
            # agent 管理（web 设置表单 AgentsTab）
            "web_request_agents": self.handle_web_request_agents,
            "web_update_agent": self.handle_web_update_agent,
            "web_delete_agent": self.handle_web_delete_agent,
            # 内置浏览器（右栏可视化面板）
            "web_browser_open": self.handle_web_browser_open,
            "web_browser_close": self.handle_web_browser_close,
            "web_browser_navigate": self.handle_web_browser_navigate,
            "web_browser_back": self.handle_web_browser_back,
            "web_browser_forward": self.handle_web_browser_forward,
            "web_browser_reload": self.handle_web_browser_reload,
            "web_browser_pick_start": self.handle_web_browser_pick_start,
            "web_browser_pick_cancel": self.handle_web_browser_pick_cancel,
            "web_browser_capture": self.handle_web_browser_capture,
            "web_browser_devtools": self.handle_web_browser_devtools,
            "web_browser_tabs": self.handle_web_browser_tabs,
            "web_browser_resize": self.handle_web_browser_resize,
            "web_browser_interact": self.handle_web_browser_interact,
            # 插件启用/禁用开关
            "web_plugin_toggle": self.handle_web_plugin_toggle,
            # 七大扩展模块启停开关（设置页模块 Tab）
            "web_module_toggle": self.handle_web_module_toggle,
        }

    # === emit 辅助：委托给 host ===
    async def _emit(self, event: BackendEvent, *, session_id: str | None = None) -> None:
        """通过 host 发送后端事件。

        Args:
            event: 要发送的后端事件
            session_id: 可选：标记事件归属会话（前端按此路由到会话视图）
        """
        await self._host._emit(event, session_id=session_id)

    # === 以下方法在后续 Task 中实现，骨架阶段先返回 error 占位 ===

    async def handle_web_new_session(self, request: FrontendRequest) -> None:
        """新建会话（多会话并发，多工作区支持）。

        创建全新的会话运行时（独立引擎 + 独立 CheckpointStore），
        设为活跃会话。目标工作区由 request.cwd 指定（缺省默认工作区）；
        工作区 bundle 未构建时懒构建（按该目录的项目级配置初始化）。
        旧会话的运行时与行任务不受影响，可继续运行。

        Args:
            request: 前端请求（cwd 可选：目标工作区目录）
        """
        host = self._host
        bundle = host._bundle
        if bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        try:
            session = await host._create_session(request.cwd)
        except Exception as exc:
            log.exception("新建会话失败: cwd=%s", request.cwd)
            await self._emit(BackendEvent(type="error", message=f"新建会话失败: {exc}"))
            return
        host._set_active_session(session.session_id)
        # 发送空 transcript 的恢复完成事件，前端据此切换到新会话视图
        await self._emit(BackendEvent(
            type="web_restore_completed",
            session_id=session.session_id,
            items=[],
            state=host._session_state_payload(session),
            web_queue=[],
        ), session_id=session.session_id)
        await host._push_sessions()
        # 新会话所在工作区的资源/模型选项随激活同步刷新（右栏配置联动）
        await self._push_resources(session.bundle)
        await self._push_models(session.bundle)
        await self._emit(host._status_snapshot())

    async def handle_web_restore_session(self, request: FrontendRequest) -> None:
        """恢复指定会话（多会话并发，跨工作区）。

        直接调用 resume_handler，不经过 handle_line，避免触发
        select_request/command_result/transcript_item 等 terminal 副作用。
        通过 web_restore_started/completed 显式标注，前端据此显示加载动画。

        内存中已有运行时（前端切走但运行时保留）→ 直接从引擎重建转录，
        不触碰磁盘；否则创建独立引擎并载入会话历史。恢复操作只影响目标
        会话，其他会话的运行时与行任务不受影响。

        多工作区：request.cwd 指定会话所属目录（缺省时按内存/注册表扫描
        定位），目标工作区 bundle 懒构建。

        每个 emit 调用前检查 _ws_closed——WebSocket 已关闭时 _emit 静默返回
        不抛异常，导致 handle() 的 try/except 不触发，前端永远收不到
        web_restore_completed，restoringSessionId 不被清除，页面白屏。

        Args:
            request: 前端请求（session_id 必填，cwd 可选：会话所属工作区）
        """
        host = self._host
        bundle = host._bundle
        if bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        session_id = request.session_id or ""

        # WebSocket 已关闭：直接返回，不尝试 emit
        if host._ws_closed:
            return

        error_msg = None
        replay_items = []
        session = host._sessions.get(session_id)

        # 1. 发送恢复开始事件（前端据此显示动画）
        await self._emit(BackendEvent(type="web_restore_started", session_id=session_id),
                         session_id=session_id)

        # 2. 运行时已存在（内存会话）：直接重建转录，无需读盘
        if session is not None:
            try:
                replay_items = build_replay_items(session.engine.messages)
            except Exception as exc:
                # 罕见：引擎消息结构异常时仍发 completed（带错误），
                # 避免前端 restoring 加载动画永久挂起
                log.exception("重建内存会话 %s 转录失败", session_id)
                error_msg = str(exc)
        else:
            # 2'. 运行时不存在：定位所属工作区并创建独立引擎载入会话历史
            try:
                session = await self._materialize_session(session_id, request.cwd)
                replay_items = build_replay_items(session.engine.messages)
            except Exception as exc:
                log.exception("恢复会话 %s 失败", session_id)
                error_msg = str(exc)
                session = None

        # 3. 恢复成功（或已存在）：设为活跃会话
        if error_msg is None and session is not None:
            host._set_active_session(session.session_id)
            session_id = session.session_id
            host._refresh_session_display(session)

        # 4. WebSocket 在恢复过程中关闭：跳过 emit，直接返回
        if host._ws_closed:
            return

        # 4.5 长会话分页：只下发最近 RESTORE_PAGE_TURNS 轮，更早轮次由
        # web_request_history 按页拉取；全量轻量轮次大纲随事件下发，
        # 供前端左侧轮次导航预览与跳转"尚未载入"的轮次
        outline: list[dict[str, Any]] = []
        page_items = replay_items
        first_loaded_turn = 1
        if error_msg is None:
            outline, page_items, first_loaded_turn = paginate_replay_page(replay_items)

        # 5. 始终发 web_restore_completed——前端据此清除 restoringSessionId
        await self._emit(BackendEvent(
            type="web_restore_completed",
            session_id=session_id,
            items=page_items,  # type: ignore[arg-type]
            state=host._session_state_payload(session) if session is not None else {},
            web_queue=host._queue_payload(session) if session is not None else [],
            web_error=error_msg,
            turn_outline=outline,
            first_loaded_turn=first_loaded_turn,
            total_turns=len(outline),
        ), session_id=session_id)
        # 6. 推送会话列表刷新
        await host._push_sessions()
        # 7. 活跃工作区资源联动刷新（右栏项目配置随目录切换）
        if error_msg is None and session is not None:
            await self._push_resources(session.bundle)
            await self._push_models(session.bundle)
        # 8. 发送任务快照与状态快照
        from illusion.tasks import get_task_manager
        await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))
        await self._emit(self._host._status_snapshot())
        # 9. 恢复出的 active goal 继续由空闲驱动器续跑
        if error_msg is None and session is not None and not session.busy:
            host._schedule_followup(session)

    # _build_replay_items 已提取为模块级函数 build_replay_items()，供本类和 ws_host 共用

    async def _materialize_session(
        self, session_id: str, cwd: str | None
    ) -> SessionRuntime:
        """为磁盘会话创建独立引擎运行时并载入历史（恢复/fork/历史分页共用）。

        定位所属工作区（cwd 缺省时按内存/注册表扫描）→ 懒构建工作区
        bundle → 构建引擎 → resume_handler 载入全量历史。失败时清理
        半成品运行时（pop + 关引擎）后向上抛出，由调用方决定错误呈现。

        Args:
            session_id: 目标会话 ID
            cwd: 会话所属工作区目录（可选）

        Returns:
            SessionRuntime: 已载入历史的会话运行时
        """
        host = self._host
        target_cwd = cwd or host._locate_session_workspace(session_id)
        if target_cwd is None:
            raise FileNotFoundError(f"Session not found: {session_id}")
        from illusion.services.session_storage import read_meta as _read_meta

        if not _read_meta(target_cwd, session_id):
            raise FileNotFoundError(f"Session not found: {session_id}")
        ws_bundle = await host._get_or_build_bundle(target_cwd)
        engine = build_session_engine(
            ws_bundle,
            session_id,
            permission_prompt=host._make_permission_prompt(session_id),
            ask_user_prompt=host._make_ask_user_prompt(session_id),
            plan_approval_prompt=host._make_plan_approval_prompt(session_id),
        )
        from illusion.ui.runtime import build_session_bundle
        session = SessionRuntime(
            session_id=session_id,
            bundle=build_session_bundle(ws_bundle, session_id, engine),
            workspace_cwd=ws_bundle.cwd,
        )
        host._sessions[session_id] = session
        # 恢复/分页创建的运行时同样需要实时进度监听，否则后台 Agent
        # 只能靠前端轮询侧车刷新
        host._bind_progress_sink(session)
        host._maybe_evict_sessions()
        context = CommandContext(
            engine=session.engine,
            hooks_summary=session.bundle.hook_summary(),
            mcp_summary=session.bundle.mcp_summary(),
            plugin_summary=session.bundle.plugin_summary(),
            cwd=session.bundle.cwd,
            tool_registry=session.bundle.tool_registry,
            app_state=session.bundle.app_state,
            session_id=session_id,
        )
        try:
            result = await _resume_handler(session_id, context)
        except Exception:
            # 载入失败：释放刚注册的运行时（关引擎），向上抛出
            host._sessions.pop(session_id, None)
            try:
                await session.engine.aclose()
            except Exception:
                log.exception("关闭恢复失败的会话 %s 引擎出错", session_id)
            raise
        if result.restored_session_id and result.restored_session_id != session_id:
            # resume_handler 可能规范化会话 id（如 # 轮次引用）：
            # 同步注册表 key，避免 dict key 与 session_id 不一致
            # 导致后续请求按新 id 路由时找不到运行时
            host._sessions.pop(session_id, None)
            session.session_id = result.restored_session_id
            session.bundle.session_id = result.restored_session_id
            host._sessions[session.session_id] = session
        return session

    async def handle_web_fork_session(self, request: FrontendRequest) -> None:
        """分叉会话：复制源会话（可截断到前 N 轮）并切换到新会话。

        源会话的运行时与磁盘内容保持原样（fork 只读取）；运行中的
        会话（busy）拒绝分叉——最后一轮尚未落盘，副本会缺最新内容。
        新会话物化后设为活跃，按分页恢复的同一格式推送
        web_restore_completed（前端据此切换视图），并刷新会话列表。

        Args:
            request: 前端请求（session_id 缺省为活跃会话；turns 可选：
                保留前 N 轮；cwd 可选：源会话所属工作区）
        """
        from illusion.services.session_storage import fork_session as _fork_session

        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        source_sid = request.session_id or host._active_session_id
        if not source_sid:
            await self._emit(BackendEvent(type="error", message="缺少源会话 ID"))
            return
        src_session = host._sessions.get(source_sid)
        if src_session is not None and src_session.busy:
            await self._emit(BackendEvent(
                type="error", message="会话正在运行任务，无法分叉（请等待任务完成）"))
            return
        cwd = request.cwd or (
            src_session.bundle.cwd if src_session is not None
            else host._locate_session_workspace(source_sid)
        )
        if cwd is None:
            await self._emit(BackendEvent(type="error", message=f"Session not found: {source_sid}"))
            return
        turns = request.turns
        if turns is not None:
            turns = max(1, int(turns))
        try:
            new_sid = await asyncio.to_thread(_fork_session, cwd, source_sid, turns)
        except Exception as exc:
            log.exception("分叉会话 %s 失败", source_sid)
            await self._emit(BackendEvent(type="error", message=f"分叉会话失败: {exc}"))
            return
        if not new_sid:
            await self._emit(BackendEvent(type="error", message=f"Session not found: {source_sid}"))
            return

        # 物化新会话并激活（物化失败时保持源会话不动）
        try:
            session = await self._materialize_session(new_sid, cwd)
        except Exception as exc:
            log.exception("载入分叉会话 %s 失败", new_sid)
            await self._emit(BackendEvent(type="error", message=f"分叉会话失败: {exc}"))
            return
        host._set_active_session(session.session_id)
        host._refresh_session_display(session)
        sid = session.session_id

        replay_items = build_replay_items(session.engine.messages)
        outline, page_items, first_turn = paginate_replay_page(replay_items)
        await self._emit(BackendEvent(
            type="web_restore_completed",
            session_id=sid,
            items=page_items,  # type: ignore[arg-type]
            state=host._session_state_payload(session),
            web_queue=host._queue_payload(session),
            turn_outline=outline,
            first_loaded_turn=first_turn,
            total_turns=len(outline),
        ), session_id=sid)
        await host._push_sessions()
        await self._push_resources(session.bundle)
        await self._push_models(session.bundle)
        from illusion.tasks import get_task_manager
        await self._emit(BackendEvent.tasks_snapshot(get_task_manager().list_tasks()))
        await self._emit(self._host._status_snapshot())

    async def handle_web_request_history(self, request: FrontendRequest) -> None:
        """加载更早的轮次分页并推送 web_history 事件（长会话导航跳转数据源）。

        请求携带 before_turn（前端当前已载入的最小轮号，1-based），
        返回紧邻其前的一页（HISTORY_PAGE_TURNS 轮）。数据源优先内存
        运行时；已被淘汰的会话先物化（全量载入后切片）。

        Args:
            request: 前端请求（before_turn 必填；session_id 缺省为活跃会话；
                cwd 可选：会话所属工作区）
        """
        host = self._host
        if host._bundle is None:
            return
        session_id = request.session_id or host._active_session_id
        session = host._sessions.get(session_id) if session_id else None
        if session is None and session_id:
            try:
                session = await self._materialize_session(session_id, request.cwd)
            except Exception as exc:
                log.exception("物化会话 %s 以加载历史失败", session_id)
                await self._emit(BackendEvent(
                    type="web_history", session_id=session_id,
                    web_history={"items": [], "first_turn": None, "has_more": False,
                                 "total_turns": 0, "error": str(exc)},
                ), session_id=session_id)
                return
        if session is None:
            await self._emit(BackendEvent(
                type="web_history", session_id=None,
                web_history={"items": [], "first_turn": None, "has_more": False,
                             "total_turns": 0, "error": "session_not_found"},
            ))
            return

        sid = session.session_id
        replay_items = build_replay_items(session.engine.messages)
        outline = build_turn_outline(replay_items)
        total = len(outline)
        before = request.before_turn or (total + 1)
        page_last = max(0, before - 1)
        page_first = max(1, page_last - HISTORY_PAGE_TURNS + 1)
        items = slice_replay_items_by_turns(replay_items, page_first, page_last)
        await self._emit(BackendEvent(
            type="web_history",
            session_id=sid,
            web_history={
                "items": items,
                "first_turn": page_first if items else None,
                "has_more": page_first > 1,
                "total_turns": total,
            },
        ), session_id=sid)

    async def handle_web_delete_sessions(self, request: FrontendRequest) -> None:
        """批量删除会话。

        支持指定 session_ids 列表或 delete_all 删除全部。
        当删除当前会话或全部会话时，后端原子化地新建一个空会话并推送
        web_restore_completed，避免前端"先删后建"两阶段逻辑的竞态
        （delete_all 会误删刚建的新会话，导致状态不一致）。

        Args:
            request: 前端请求（session_ids 或 delete_all）
        """
        host = self._host
        bundle = host._bundle
        if bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        deleted_ids: set[str] = set()
        # 运行中的会话（busy）不删除：整组删除/清除全部时保留进行中的任务，
        # 仅清理其余会话
        busy_ids = {sr.session_id for sr in host._sessions.values() if sr.busy}
        # 删除范围的目标工作区：优先请求携带 cwd（delete_all 限定该目录），
        # 缺省回退活跃会话所属目录，再回退默认工作区
        active_session = host._active_session()
        scope_cwd = host._resolve_workspace_cwd(
            request.cwd or (active_session.bundle.cwd if active_session is not None else None)
        )
        if request.delete_all:
            # delete_all 限定在单个工作区内（多目录空间下互不影响）
            sessions = await asyncio.to_thread(_list_session_snapshots, scope_cwd, 1000)
            sessions = [s for s in sessions if s["session_id"] not in busy_ids]
            # 并行删除：每个 _delete_session_by_id 是同步文件 I/O，用 to_thread 隔离，
            # return_exceptions=True 吞掉单个删除失败，避免一次失败导致整批回滚
            await asyncio.gather(
                *(
                    asyncio.to_thread(_delete_session_by_id, scope_cwd, s["session_id"])
                    for s in sessions
                ),
                return_exceptions=True,
            )
            deleted_ids = {s["session_id"] for s in sessions}
            # 按本工作区会话逐个清理文件历史备份（file-history 独立于会话目录树，
            # 需显式删除；不能调 _cleanup_all_file_histories——它会清掉所有
            # 工作区的撤销/恢复历史，误伤其他目录）
            await asyncio.gather(
                *(asyncio.to_thread(_cleanup_file_history, sid) for sid in deleted_ids),
                return_exceptions=True,
            )
        elif request.session_ids:
            # 运行中的会话跳过，仅删除其余
            target_ids = [sid for sid in request.session_ids if sid not in busy_ids]
            if not target_ids:
                deleted_ids = set()
            else:
                # 逐会话定位所属工作区（跨目录删除时各归各区）；
                # 定位涉及磁盘 meta 读取，移入线程池避免阻塞事件循环。
                # 线程内使用快照：_sessions/_workspaces 会被事件循环并发修改
                # （materialize/registry 同步），直接迭代可能在遍历中抛 RuntimeError。
                def _locate_all(sids: list[str]) -> dict[str, str]:
                    from illusion.services.session_storage import read_meta

                    sessions_snapshot = dict(host._sessions)
                    workspaces_snapshot = list(host._workspaces.values())
                    result: dict[str, str] = {}
                    for sid in sids:
                        session = sessions_snapshot.get(sid)
                        if session is not None:
                            result[sid] = session.bundle.cwd
                            continue
                        for state in workspaces_snapshot:
                            if read_meta(state.cwd, sid):
                                result[sid] = state.cwd
                                break
                        result.setdefault(sid, scope_cwd)
                    return result

                sid_cwds: dict[str, str] = await asyncio.to_thread(
                    _locate_all, target_ids
                )
                await asyncio.gather(
                    *(
                        asyncio.to_thread(_delete_session_by_id, sid_cwds[sid], sid)
                        for sid in target_ids
                    ),
                    return_exceptions=True,
                )
                deleted_ids = set(target_ids)
                # 逐个清理对应会话的文件历史备份目录（独立于会话目录树，需显式删除）
                await asyncio.gather(
                    *(asyncio.to_thread(_cleanup_file_history, sid) for sid in target_ids),
                    return_exceptions=True,
                )
        # 释放被删会话的运行时（取消行任务、关闭引擎）；若删除了活跃会话，
        # 后端原子化地新建一个空会话并推送 web_restore_completed（空转录），
        # 使前端主区域即时进入新会话，无需前端编排两阶段删除。
        # 新会话建在被删活跃会话的同目录（保持用户所在工作区不跳走）。
        active_deleted = host._active_session_id in deleted_ids
        fallback_cwd = scope_cwd if active_session is None else active_session.bundle.cwd
        for sid in list(deleted_ids):
            if sid in host._sessions:
                await host._dispose_session(sid)
        if active_deleted:
            session = await host._create_session(fallback_cwd)
            host._set_active_session(session.session_id)
            await self._emit(BackendEvent(
                type="web_restore_completed",
                session_id=session.session_id,
                items=[],
                state=host._session_state_payload(session),
                web_queue=[],
            ), session_id=session.session_id)
        # 删除后推送刷新的会话列表与状态快照
        await host._push_sessions()
        await self._emit(host._status_snapshot())

    async def handle_web_set_setting(self, request: FrontendRequest) -> None:
        """统一设置标量（A 通道：工具栏/会话控件触发）。

        复用 _apply_setting 私有函数，
        设置成功后发送 web_setting_changed + state_snapshot 强同步事件。
        若 key == model 额外发送 web_models 推送。

        多工作区：设置写入全局 settings.json；app_state/引擎侧变更同步到
        所有已构建工作区 bundle（各 bundle 的 app_state 独立）。

        Args:
            request: 前端请求（setting_key/setting_value 必填）
        """
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        bundle = host._active_bundle() or host._bundle
        key = request.setting_key or ""
        value = request.setting_value
        ok, error = await self._apply_setting(bundle, key, value, session_id=request.session_id)
        if not ok:
            await self._emit(BackendEvent(type="error", message=error or f"设置 {key} 失败"))
            return
        # 全局标量同步到所有工作区 bundle 的 app_state（语言等 UI 态）；
        # 计划模式为会话级覆盖，不向其他 bundle/会话广播
        if key in ("ui_language", "context_window", "effort"):
            for ws_bundle in host._workspace_bundles():
                if ws_bundle is not bundle:
                    try:
                        ws_bundle.app_state.set(**{key: value})
                    except Exception:
                        log.exception("同步设置 %s 到工作区 %s 失败", key, ws_bundle.cwd)
        # 1. 发送单项变更事件（前端工具栏即时更新）
        await self._emit(BackendEvent(
            type="web_setting_changed",
            setting_key=key,
            setting_value=value,
        ))
        # 2. 发送完整状态快照（兜底，保证派生字段一致）
        await self._emit(self._host._status_snapshot())
        # 3. 若是 model 切换：先推送模型选项让 UI 即时更新 active 态，
        #    再重建 API 客户端（重建可能耗时，如 copilot token 刷新，放最后避免阻塞 UI）
        if key == "model":
            await self._push_models(bundle)
            try:
                from illusion.ui.runtime import _rebuild_api_client
                new_settings = _load_settings()
                # 多工作区：每个已构建 bundle 各自重建客户端并同步其会话引擎
                for ws_bundle in host._workspace_bundles():
                    _rebuild_api_client(ws_bundle, new_settings)
                    new_client = ws_bundle.api_client

                    def _sync_engine(e: Any, _client: Any = new_client) -> None:
                        e.set_api_client(_client)
                        e.set_model(new_settings.active_model_name)
                    self._apply_engine_setting_for_bundle(ws_bundle, _sync_engine)
            except Exception as exc:
                log.exception("重建 API 客户端失败")
                await self._emit(BackendEvent(
                    type="error",
                    message=f"模型已切换但 API 客户端重建失败: {exc}",
                ))

    def _apply_engine_setting(self, fn: Callable[[Any], None]) -> None:
        """将引擎级设置应用到所有会话引擎（含各工作区初始引擎）。

        多会话架构下每个会话持有独立引擎；设置类变更（权限检查器/模型/
        effort）必须广播到全部引擎，否则只对初始会话生效——例如切换到
        计划模式后，其他已物化会话仍持有旧的 PermissionChecker，权限
        限制被绕过（安全相关）。

        Args:
            fn: 对单个引擎执行的设置回调
        """
        host = self._host
        seen: set[int] = set()
        for ws_bundle in host._workspace_bundles():
            fn(ws_bundle.engine)
            seen.add(id(ws_bundle.engine))
        for session in host._sessions.values():
            if id(session.engine) not in seen:
                fn(session.engine)
                seen.add(id(session.engine))

    def _apply_engine_setting_for_bundle(
        self, bundle: RuntimeBundle, fn: Callable[[Any], None]
    ) -> None:
        """将引擎级设置应用到单个工作区 bundle 的初始引擎及其会话引擎。"""
        # 延迟导入避免与 ws_host（模块级导入 build_replay_items）循环导入
        from illusion.ui.web.ws_host import _cwd_key as _ws_cwd_key

        host = self._host
        fn(bundle.engine)
        bundle_key = _ws_cwd_key(bundle.cwd)
        for session in host._sessions.values():
            if _ws_cwd_key(session.bundle.cwd) == bundle_key:
                fn(session.engine)

    async def _apply_setting(
        self, bundle: RuntimeBundle, key: str, value: Any, *, session_id: str | None = None
    ) -> tuple[bool, str | None]:
        """应用设置到 settings 与 app_state（A/B 通道共用）。

        复用各设置项的写入模式：settings.<field> = value → save_settings →
        app_state.set。model 跨 env 切换时重建 API 客户端。

        Args:
            bundle: 运行时 bundle
            key: 设置键名（effort/permission_mode/model/context_window/
                 ui_language/turns）
            value: 设置值

        Returns:
            tuple[bool, str | None]: (是否成功, 错误消息)
        """
        settings = _load_settings()
        # 键名 → app_state 字段名映射（settings 字段名可能与 key 不同）
        if key not in (
            "effort", "permission_mode", "model", "context_window",
            "ui_language", "turns",
            # 内置浏览器（browser-use 插件配置；写入 settings.browser.*）
            "browser_kernel", "browser_headless", "browser_proxy",
        ):
            return False, f"不支持的设置键: {key}"

        try:
            if key.startswith("browser_"):
                # 内置浏览器配置：settings.browser.<field>（新会话生效；
                # 托管后端在下一次浏览器启动时读取）
                field = key.removeprefix("browser_")
                if field == "kernel":
                    if str(value) not in ("auto", "chromium", "chrome", "msedge"):
                        return False, f"不支持的浏览器内核: {value}"
                    settings.browser.kernel = str(value)
                elif field == "headless":
                    settings.browser.headless = bool(value)
                elif field == "proxy":
                    settings.browser.proxy = str(value).strip() or "auto"
                else:
                    return False, f"不支持的设置键: {key}"
                _save_settings(settings)
                # 已存在的 BrowserManager 即时刷新配置（未打开的浏览器下次启动生效）
                for ws_bundle in self._host._workspace_bundles():
                    manager = getattr(ws_bundle, "browser_manager", None)
                    if manager is not None:
                        manager.config.kernel = settings.browser.kernel
                        manager.config.headless = settings.browser.headless
                        manager.config.proxy = settings.browser.proxy
                return True, None
            if key == "permission_mode":
                from illusion.permissions import PermissionChecker

                mode = PermissionMode(str(value))
                sessions = getattr(self._host, "_sessions", None)
                target_session = sessions.get(session_id or "") if isinstance(sessions, dict) else None
                target_engine = target_session.engine if target_session is not None else bundle.engine
                if mode == PermissionMode.PLAN:
                    # 计划模式是当前会话的覆盖：不写全局设置，只更新目标引擎，
                    # 并注册该会话的计划文件，保证创建计划文档无需额外确认
                    from illusion.config.plan_file import DEFAULT_SESSION_ID, get_plan_file_path

                    checker = PermissionChecker(settings.permission)
                    engine_cwd = getattr(target_engine, "_cwd", None)
                    anchor = str(engine_cwd) if engine_cwd else (settings.working_directory or bundle.cwd)
                    checker.sync_sandbox_restrictions(settings.sandbox, working_directory=anchor)
                    checker.enter_plan(str(get_plan_file_path(session_id or DEFAULT_SESSION_ID)))
                    from illusion.config.plan_file import save_plan_state

                    save_plan_state(bundle.cwd, session_id or DEFAULT_SESSION_ID, active=True,
                                    pre_mode=checker.pre_plan_mode.value)
                    target_engine.set_permission_checker(checker)
                    if target_session is not None:
                        target_session.bundle.app_state.set(permission_mode=mode.value)
                    else:
                        bundle.app_state.set(permission_mode=mode.value)
                else:
                    # PermissionMode 是枚举，必须整体赋值（.value 只读，不能直接设）
                    settings.permission.mode = mode
                    _save_settings(settings)

                    def _rebuild_checker(e: Any) -> None:
                        engine_cwd = getattr(e, "_cwd", None)
                        anchor = str(engine_cwd) if engine_cwd else (settings.working_directory or bundle.cwd)
                        checker = PermissionChecker(settings.permission)
                        checker.sync_sandbox_restrictions(settings.sandbox, working_directory=anchor)
                        e.set_permission_checker(checker)

                    # 退出计划模式同样只作用于当前会话；其他模式沿用全局广播
                    if target_session is not None:
                        _rebuild_checker(target_engine)
                        from illusion.config.plan_file import DEFAULT_SESSION_ID, save_plan_state

                        save_plan_state(
                            bundle.cwd, session_id or DEFAULT_SESSION_ID, active=False
                        )
                        target_session.bundle.app_state.set(permission_mode=mode.value)
                    else:
                        self._apply_engine_setting(_rebuild_checker)
                        bundle.app_state.set(permission_mode=mode.value)
            elif key == "turns":
                # turns: unlimited → None，否则 int；影响 engine.max_turns
                turns_val: int | None
                if str(value) == "unlimited":
                    turns_val = None
                else:
                    turns_val = int(value)
                bundle.engine.set_max_turns(turns_val)
            elif key == "model":
                settings.model = str(value)
                _save_settings(settings)
                bundle.app_state.set(model=str(value))
                # 修复：同步更新 settings_overrides，避免 current_settings() 返回缓存的旧值
                bundle.settings_overrides["model"] = str(value)
                # 注：API 客户端重建（_rebuild_api_client）延迟到 emit 之后执行，
                # 避免重建耗时（如 copilot token 刷新）阻塞前端 UI 反馈
            else:
                # effort / context_window / ui_language
                # settings 字段名与 key 相同（ui_language / context_window / effort）
                setattr(settings, key, value)
                _save_settings(settings)
                # app_state 字段名与 key 相同
                bundle.app_state.set(**{key: value})
                # 修复：同步更新 settings_overrides，避免 current_settings() 返回缓存的旧值
                if key in ("effort", "model", "max_turns", "base_url", "api_key", "api_format"):
                    bundle.settings_overrides[key] = value
                # 修复：effort 需要同步到所有会话引擎，确保后续请求使用正确的 effort 级别
                if key == "effort":
                    from illusion.api.effort import EffortLevel
                    try:
                        effort_level = EffortLevel(str(value))
                    except ValueError:
                        effort_level = None
                        log.warning("无效的 effort 值: %s", value)
                    if effort_level is not None:
                        self._apply_engine_setting(lambda e: setattr(e, "effort", effort_level))
        except Exception as exc:
            log.exception("应用设置 %s 失败", key)
            return False, f"设置 {key} 失败: {exc}"
        return True, None

    async def handle_web_request_sessions(self, request: FrontendRequest) -> None:
        """拉取会话列表并推送 web_sessions 事件。

        Args:
            request: 前端请求（limit/offset 可选）
        """
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        await host._push_sessions()

    async def handle_web_refresh_status(self, request: FrontendRequest) -> None:
        """设置保存后的状态刷新脉冲（前端主动触发）。

        重新读取 settings.json，把 context_window/max_tokens/max_turns 热应用到
        本主机的会话引擎与 app_state，并推送全局状态快照——保证右栏上下文窗口
        与后续实际请求参数立即生效（与 REST /api/settings/model-params 的
        落盘热应用互备，双保险确保前端在保存后总能拿到最新状态）。

        Args:
            request: 前端请求（无额外载荷）
        """
        host = self._host
        if host._bundle is None:
            return
        host.apply_runtime_settings_sync()
        # apply_runtime_settings_sync 内部已推送状态快照（后台任务），无需重复推送

    async def handle_web_request_models(self, request: FrontendRequest) -> None:
        """拉取模型选项并发送 web_models 事件。

        Args:
            request: 前端请求（无额外载荷）
        """
        bundle = self._host._bundle
        if bundle is None:
            return
        await self._push_models(bundle)

    async def _push_models(self, bundle: RuntimeBundle) -> None:
        """推送模型选项列表（供多处复用）。

        复用 ws_host._model_select_options 生成选项（含 active 态）。

        Args:
            bundle: 运行时 bundle
        """
        settings = bundle.current_settings()
        current_model = settings.active_model_name
        options = self._host._model_select_options(current_model)
        await self._emit(BackendEvent(type="web_models", web_models=options))

    async def handle_web_request_resources(self, request: FrontendRequest) -> None:
        """拉取右侧栏资源快照并发送 web_resources 事件。

        多工作区：资源随目标会话/工作区切换（skills/mcp/plugins/rules
        为"用户全局 + 该目录项目级"的合并视图）。

        Args:
            request: 前端请求（session_id/cwd 可选：目标会话或工作区；
                缺省为活跃会话所在工作区）
        """
        host = self._host
        if host._bundle is None:
            return
        try:
            bundle = self._resolve_resource_bundle(request, require_match=True)
        except ValueError as exc:
            # 切换目录后旧的拉取请求可能迟到，不能向当前对话发送会话级 error。
            log.debug("忽略过期的资源列表请求: %s", exc)
            return
        await self._push_resources(bundle)

    def _resolve_resource_bundle(
        self, request: FrontendRequest, *, require_match: bool = False,
    ) -> RuntimeBundle:
        """资源列表及其写操作必须命中宿主持有的目标，过期选择不能回退。"""
        from illusion.ui.web.ws_host import _cwd_key

        host = self._host
        if host._bundle is None:
            raise ValueError("运行时未就绪")
        if request.session_id is not None:
            session = host._sessions.get(request.session_id)
            if session is not None:
                if (
                    require_match and request.cwd is not None
                    and _cwd_key(request.cwd) != _cwd_key(session.bundle.cwd)
                ):
                    raise ValueError("会话与资源列表的工作区不一致，请刷新资源列表")
                return session.bundle
            if require_match:
                raise ValueError("资源列表的会话已失效，请刷新资源列表")
        if request.cwd is not None:
            bundle = host._workspace_bundle_for(request.cwd)
            if require_match:
                # 默认 bundle 可独立于工作区索引存在，也须命中同一目录。
                bundle = bundle or host._bundle
                if _cwd_key(bundle.cwd) != _cwd_key(request.cwd):
                    raise ValueError("资源列表的工作区已失效，请刷新资源列表")
            if bundle is not None:
                return bundle
        return host._active_bundle() or host._bundle

    async def _push_resources(
        self, bundle: RuntimeBundle, *, snapshot_cache: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """推送该连接的快照。一次跨连接广播可按 cwd 复用磁盘资源，MCP 状态取自本连接。"""
        from illusion.ui.web.ws_host import _cwd_key

        key = _cwd_key(bundle.cwd)
        if snapshot_cache is not None and key in snapshot_cache:
            shared = snapshot_cache[key]
            # MCP 清单必须保持完整结构（含 scope/enabled）：状态随连接变化，
            # 不能复用其它连接的旧列表或降级为仅状态字段（否则前端开关
            # 回弹、作用域丢失后启停按错误层级路由）
            resources = {
                **shared,
                "slash_commands": slash_resource_entries(bundle, shared["skills"]),
                "mcp_servers": _collect_mcp_catalog(
                    bundle, bundle.current_settings(), bundle.current_plugins(),
                ),
            }
        else:
            # 技能/插件/钩子收集涉及磁盘扫描，放线程池避免阻塞事件循环
            resources = await asyncio.to_thread(_collect_resources, bundle)
            if snapshot_cache is not None:
                snapshot_cache[key] = resources
        await self._emit(BackendEvent(
            type="web_resources",
            web_resources=resources,
            cwd=bundle.cwd,
        ))

    # === 右栏扩展：文件树 / Git 状态 / 文件预览 ===

    async def handle_web_request_file_tree(self, request: FrontendRequest) -> None:
        """列出目标目录的一层可见条目并推送 web_file_tree 事件。

        前端树形导航按需逐层拉取（path 为工作区内相对路径，空串表示根）。
        过滤规则见 _tree_entry_visible（隐藏生成产物/缓存目录，点文件仅
        保留项目配置相关的少量目录）。单层超过 500 条时截断并标记。

        Args:
            request: 前端请求（path 可选：目标子目录；session_id/cwd 同资源解析）
        """
        host = self._host
        if host._bundle is None:
            return
        bundle = self._resolve_resource_bundle(request)
        rel = (request.path or "").strip().replace("\\", "/")
        base = _resolve_within_root(bundle.cwd, rel)
        if base is None or not base.is_dir():
            await self._emit(BackendEvent(type="error", message="目录路径无效或超出工作区范围"))
            return
        entries, truncated = await asyncio.to_thread(_list_dir_entries, base, bundle.cwd)
        await self._emit(BackendEvent(
            type="web_file_tree",
            cwd=bundle.cwd,
            web_file_tree={"path": rel, "entries": entries, "truncated": truncated},
        ))

    async def handle_web_request_git_status(self, request: FrontendRequest) -> None:
        """采集目标工作区的 Git 状态快照并推送 web_git_status 事件。

        快照包含分支/上游/领先落后计数与变更文件列表
        （porcelain -z -uall + numstat，行级增删统计；非 Git 目录返回
        is_repo=False，前端隐藏区块）。

        Args:
            request: 前端请求（session_id/cwd 同资源解析）
        """
        host = self._host
        if host._bundle is None:
            return
        bundle = self._resolve_resource_bundle(request)
        snapshot = await asyncio.to_thread(_git_status_snapshot, bundle.cwd)
        await self._emit(BackendEvent(
            type="web_git_status",
            cwd=bundle.cwd,
            web_git_status=snapshot,
        ))

    async def handle_web_read_file(self, request: FrontendRequest) -> None:
        """读取文本文件内容并推送 web_file_content 事件（预览）。

        路径两种形态：工作区内相对路径（拒绝 ../ 穿越，限定在工作区内），
        或任意绝对路径（可位于工作区之外，供预览列按路径打开外部文件）。
        二进制（前 8KB 含 NUL）不返回内容；超过 512KB / 4000 行截断并标记。

        Args:
            request: 前端请求（path 必填：工作区内相对路径或绝对路径）
        """
        host = self._host
        if host._bundle is None:
            return
        bundle = self._resolve_resource_bundle(request)
        # 请求原串用于回显：前端以「content|path」精确关联响应与请求，
        # path 须与发起时字符串一致，否则载荷被丢弃导致永久加载中
        requested = (request.path or "").strip()
        rel = requested.replace("\\", "/")
        # 绝对路径不限定工作区（任意位置可读）；相对路径仍须落在工作区内。
        # 错误下发结构化码（前端 i18n 本地化 + 删除态美化渲染）：
        # file_not_found = 文件已被删除/不存在；path_invalid = 相对路径穿越/越界
        target: Path | None
        if Path(rel).is_absolute():
            target = Path(rel)
        else:
            target = _resolve_within_root(bundle.cwd, rel)
        if target is None:
            await self._emit(BackendEvent(
                type="web_file_content", cwd=bundle.cwd,
                web_file_content={"path": requested, "error": "path_invalid"},
            ))
            return
        if not target.is_file():
            await self._emit(BackendEvent(
                type="web_file_content", cwd=bundle.cwd,
                web_file_content={"path": requested, "error": "file_not_found"},
            ))
            return
        payload = await asyncio.to_thread(_read_file_payload, target, rel)
        # 回显请求原串（内部 rel 仅作读取参数），保证前端 key 关联命中
        if isinstance(payload, dict):
            payload = {**payload, "path": requested}
        await self._emit(BackendEvent(
            type="web_file_content",
            cwd=bundle.cwd,
            web_file_content=payload,
        ))

    @staticmethod
    def _resolve_media_target(
        cwd: str | Path, raw_path: str, doc_dir: str,
    ) -> tuple[Path, list[Path]] | None:
        """解析媒体路径并返回 (目标, 允许根)；相对 doc_dir 以工作区为基准。"""
        workspace_root = Path(cwd).resolve()
        doc_root: Path | None = None
        if doc_dir:
            doc_root = (
                Path(doc_dir) if Path(doc_dir).is_absolute() else workspace_root / doc_dir
            ).resolve()
        target = (
            Path(raw_path) if Path(raw_path).is_absolute()
            else (doc_root or workspace_root) / raw_path
        ).resolve()
        return target, [workspace_root] + ([doc_root] if doc_root is not None else [])

    async def handle_web_read_media(self, request: FrontendRequest) -> None:
        """读取 Markdown 内嵌媒体资源，按 request_id 回推（不打开预览标签页）。

        仅接受可渲染的图片/音视频扩展名。相对路径以文档目录（相对路径按
        会话工作区解析）为基准，绝对路径直接使用；目标必须落在工作区或该
        文档目录内，并解析真实路径以阻断符号链接越界。

        doc_dir 由客户端提供，与 web_read_file 的任意绝对路径读取属于同一
        信任级别（来源已打开文档），不能视为额外的隔离边界；这里仅保证
        不超出“工作区 / 该文档目录”这两个根。
        """
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="web_media_content", request_id=request.request_id,
                                          web_media_content={"path": request.path, "error": "not_ready"}))
            return
        bundle = self._resolve_resource_bundle(request)
        raw_path = (request.path or "").strip().replace("\\", "/")
        doc_dir = (request.doc_dir or "").strip().replace("\\", "/")
        resolved = self._resolve_media_target(bundle.cwd, raw_path, doc_dir)
        if resolved is None:
            await self._emit(BackendEvent(type="web_media_content", request_id=request.request_id,
                                          web_media_content={"path": request.path, "error": "invalid"}))
            return
        target, roots = resolved
        suffix = target.suffix.lower()
        inside = any(target == root or root in target.parents for root in roots)
        if (
            not inside
            or suffix not in _IMAGE_EXTS | _VIDEO_EXTS | _AUDIO_EXTS
            or not target.is_file()
            or target.stat().st_size > _BINARY_PREVIEW_MAX_BYTES
        ):
            await self._emit(BackendEvent(type="web_media_content", request_id=request.request_id,
                                          web_media_content={"path": request.path, "error": "invalid"}))
            return
        payload = await asyncio.to_thread(_read_file_payload, target, raw_path)
        await self._emit(BackendEvent(type="web_media_content", request_id=request.request_id,
                                      web_media_content={**payload, "path": request.path}))

    async def handle_web_file_diff(self, request: FrontendRequest) -> None:
        """读取单个文件相对 HEAD 的 diff 并推送 web_file_content 事件。

        变更视图（kind=diff）：跟踪文件取 ``git diff HEAD -- <path>``
        （暂存 + 工作区合并差异）；未跟踪/新文件用 ``git diff --no-index``
        合成全新增 diff。已删除文件同样可取 diff（无需文件存在）。
        path 支持工作区内相对路径或绝对路径（绝对路径须位于工作区内，
        单轮变更条统一下发绝对路径）。

        Args:
            request: 前端请求（path 必填：工作区内相对路径或工作区内绝对路径）
        """
        host = self._host
        if host._bundle is None:
            return
        bundle = self._resolve_resource_bundle(request)
        # 请求原串用于回显：前端以「kind|path」精确关联响应与请求，
        # path 必须与发起时的字符串完全一致（含分隔符形式），否则
        # 载荷被丢弃导致预览面板永久加载中
        requested = (request.path or "").strip()
        raw = requested.replace("\\", "/")
        # 只做边界校验（不要求文件存在：已删除文件也有 diff）。
        # _resolve_within_root 对区内绝对路径同样放行（pathlib 的 root/abs
        # 语义即 abs 本身），出界/穿越返回 None，无需单独的绝对路径分支
        target = _resolve_within_root(bundle.cwd, raw)
        if target is None or not raw:
            await self._emit(BackendEvent(
                type="web_file_content", cwd=bundle.cwd,
                web_file_content={"path": requested, "kind": "diff", "error": "路径无效或超出工作区范围"},
            ))
            return
        rel_final = target.relative_to(Path(bundle.cwd).resolve()).as_posix()
        payload = await asyncio.to_thread(_git_file_diff, bundle.cwd, rel_final)
        # 回显请求原串（内部 rel 仅作 git 参数），保证前端 key 关联命中
        if isinstance(payload, dict):
            payload = {**payload, "path": requested}
        await self._emit(BackendEvent(
            type="web_file_content",
            cwd=bundle.cwd,
            web_file_content=payload,
        ))

    async def handle_web_request_agent_tasks(self, request: FrontendRequest) -> None:
        """收集会话内的智能体与后台任务并推送 web_agent_tasks 事件。

        复用 /agent 指令的双数据源（前台 agent 工具结果 + transcript 的
        task-notification），按会话隔离（切换会话时前端重新拉取）。
        行点击查看摘要同样复用 /agent（web_query command=agent args=<id>）。

        Args:
            request: 前端请求（session_id 可选：目标会话；缺省为活跃会话）
        """
        host = self._host
        if host._bundle is None:
            return
        session_id = request.session_id or host._active_session_id
        session = host._sessions.get(session_id) if session_id else None
        if session is None:
            await self._emit(BackendEvent(
                type="web_agent_tasks", session_id=session_id, web_agent_tasks=[]))
            return
        from illusion.tasks.manager import get_task_manager
        from illusion.tasks.types import task_status_text

        history = await asyncio.to_thread(_collect_agent_tasks, session.engine.messages)
        items = {
            str(item["id"]): {
                **item,
                "tool_use_id": item.get("tool_use_id"),
            }
            for item in reversed(history)
        }
        for task in get_task_manager().list_tasks():
            if task.metadata.get("owner_session_id") != session_id:
                continue
            for alias in (task.metadata.get("source_tool_use_id"), task.metadata.get("agent_id")):
                if alias:
                    items.pop(alias, None)
            items[task.id] = {
                "id": task.id, "title": task.metadata.get("name") or task.description or task.id,
                "type": "task" if task.type == "local_bash" else "agent", "status": task.status,
                "summary": task_status_text(task) if task.termination_reason else (task.result or task.description or "")[:160],
                "can_stop": task.status in ("running", "pending"),
                "execution": "background", "termination_reason": task.termination_reason,
                # 后台 agent 仍可通过启动工具调用 ID 打开右栏过程
                "tool_use_id": (
                    task.metadata.get("source_tool_use_id")
                    if task.type != "local_bash" else None
                ),
            }
        ordered = sorted(items.values(), key=lambda item: not item.get("can_stop", False))
        await self._emit(BackendEvent(
            type="web_agent_tasks", session_id=session_id, web_agent_tasks=ordered))

    async def handle_web_execution_events(self, request: FrontendRequest) -> None:
        """读取单个工具调用已保存的过程事件。

        右栏在打开、刷新或重开标签页时补齐历史过程；之后仍走
        tool_progress 实时增量。只允许访问当前宿主持有的会话。
        """
        from illusion.services.execution_events import read_events
        from illusion.services.session_storage import session_dir_for

        session_id = request.session_id or self._host._active_session_id
        tool_use_id = request.tool_use_id or ""
        session = self._host._sessions.get(session_id or "")
        if session is None:
            session_id = None
        # 读取前先落盘缓冲，避免漏掉最近不到一秒的过程事件
        await self._host.flush_execution_buffers()
        events = (
            await asyncio.to_thread(
                read_events,
                session.execution_dir or session_dir_for(
                    session.workspace_cwd or session.bundle.cwd, session.session_id,
                ),
                tool_use_id,
            )
            if session is not None and tool_use_id else []
        )
        await self._emit(BackendEvent(
            type="web_execution_events", session_id=session_id,
            tool_use_id=tool_use_id or None, execution_events=events,
        ))

    async def handle_web_task_output(self, request: FrontendRequest) -> None:
        """读取后台任务详情（状态 + 命令 + 输出尾部）。

        数据源与 /agent <id> 一致：优先内存任务管理器（当前进程、归属校验），
        否则回退到会话 transcript 的 task-notification 与任务 .log 尾部。
        只暴露当前宿主会话名下的任务；未知任务返回空载荷。
        """
        session_id = request.session_id or self._host._active_session_id
        task_id = request.task_id or ""
        session = self._host._sessions.get(session_id or "")
        payload = None
        if session is not None and task_id:
            try:
                payload = await asyncio.to_thread(_build_task_output_payload, session, task_id)
            except Exception:
                # 读取失败也必须回执空载荷，否则前端标签页会永久 loading
                log.exception("读取后台任务详情失败: task_id=%s", task_id)
        await self._emit(BackendEvent(
            type="web_task_output",
            session_id=session.session_id if session is not None else None,
            task_id=task_id or None,
            web_task_output=payload,
        ))

    async def handle_web_stop_task(self, request: FrontendRequest) -> None:
        from illusion.tasks.manager import get_task_manager

        session_id, task_id = request.session_id, request.task_id
        session = self._host._sessions.get(session_id or "")
        manager = get_task_manager()
        task = manager.get_task(task_id or "")
        error = None
        if session is None or task is None or task.metadata.get("owner_session_id") != session_id:
            error = "Task is not owned by this session"
        else:
            try:
                if task.status in ("running", "pending"):
                    await manager.stop_task(task.id, reason="user_stop")
            except (OSError, RuntimeError, ValueError) as exc:
                error = str(exc)
        await self._emit(BackendEvent(
            type="web_task_stopped", session_id=session_id, task_id=task_id,
            request_id=request.request_id, error=error, success=error is None,
        ))
        if session is not None:
            await self.handle_web_request_agent_tasks(request)
        await self._emit(BackendEvent.tasks_snapshot(manager.list_tasks()))

    async def handle_web_request_session_files(self, request: FrontendRequest) -> None:
        """收集会话内变更工具修改的文件并推送 web_session_files 事件。

        会话文件区块的数据源：从会话转录的 assistant 消息中提取
        edit_file/write_file 等直接修改文件的工具调用，收集其目标路径。
        该列表独立于 Git 与工作区边界：可包含未纳入 Git 追踪、项目目录
        之外、以及无 Git 环境下的文件（均可直接预览）。随会话隔离
        （切换会话 / 跨目录时前端清空并重新拉取）。

        Args:
            request: 前端请求（session_id 可选：目标会话；缺省为活跃会话）
        """
        host = self._host
        if host._bundle is None:
            return
        session_id = request.session_id or host._active_session_id
        session = host._sessions.get(session_id) if session_id else None
        if session is None:
            await self._emit(BackendEvent(
                type="web_session_files", session_id=session_id,
                cwd=host._bundle.cwd, web_session_files=[]))
            return
        files = await asyncio.to_thread(
            _collect_session_files, session.engine.messages, session.bundle.cwd)
        await self._emit(BackendEvent(
            type="web_session_files", session_id=session_id,
            cwd=session.bundle.cwd, web_session_files=files))

    async def handle_web_read_session_file(self, request: FrontendRequest) -> None:
        """读取会话内修改过的文件内容并推送 web_file_content 事件（预览）。

        会话文件可能位于工作区之外或不被 Git 追踪，不能复用限定在工作区内
        的 handle_web_read_file。安全模型：仅允许读取"当前会话确实修改过的
        文件"（由 _collect_session_files 界定），杜绝任意绝对路径读取与
        路径穿越。预览限制（二进制/大小/行数）与普通文件读取一致。

        Args:
            request: 前端请求（path 必填：会话内修改文件的路径；
                session_id 可选：目标会话）
        """
        host = self._host
        if host._bundle is None:
            return
        session_id = request.session_id or host._active_session_id
        session = host._sessions.get(session_id) if session_id else None
        if session is None:
            await self._emit(BackendEvent(
                type="web_file_content", session_id=session_id,
                cwd=host._bundle.cwd,
                # 错误码交由前端 i18n 本地化展示
                web_file_content={"path": request.path or "", "error": "session_not_found"}))
            return
        tracked = {
            f["path"].replace("\\", "/")
            for f in await asyncio.to_thread(
                _collect_session_files, session.engine.messages, session.bundle.cwd)
        }
        # 分隔符归一化（\ → /）：前端预览 tab 统一下发 / 分隔路径，
        # 与 _collect_session_files 在 Windows 上的原生 \ 分隔绝对路径按
        # 同一语义精确匹配（仅分隔符差异，不放宽其他字符）
        raw = (request.path or "").strip().replace("\\", "/")
        if not raw or raw not in tracked:
            # 错误码交由前端 i18n 本地化展示
            await self._emit(BackendEvent(
                type="web_file_content", session_id=session_id,
                cwd=session.bundle.cwd,
                web_file_content={"path": raw, "error": "not_in_session"}))
            return
        payload = await asyncio.to_thread(_read_session_file_payload, raw)
        await self._emit(BackendEvent(
            type="web_file_content", session_id=session_id,
            cwd=session.bundle.cwd, web_file_content=payload))

    async def handle_web_request_file_mentions(self, request: FrontendRequest) -> None:
        """收集 @ 提及补全候选并推送 web_file_mentions 事件。

        仅返回工作区内路径和会话候选（不读内容）。会话候选只查
        元数据（id/标题/摘要/轮次，磁盘快照 + 内存运行时合并，同工作区
        优先），排除发起请求的当前会话；选中后的会话提及为规范文本
        ``@[label](illusion-session:<id>)``，内容由引擎在提交边界以只读
        快照注入。文件候选安全边界与 web_request_file_tree 一致：BFS
        限定在目标工作区根内。

        Args:
            request: 前端请求（query 可选：@ 后的片段；
                session_id/cwd 同资源解析；request_id 原样回显供前端丢弃过期响应）
        """
        host = self._host
        if host._bundle is None:
            return
        bundle = self._resolve_resource_bundle(request)
        query = _normalize_mention_query(request.query)
        candidates, truncated = await asyncio.to_thread(_file_mention_candidates, bundle.cwd, query)

        # 会话候选：全部工作区磁盘快照 + 内存运行时合并（线程池扫描，
        # 同 _push_sessions 范式）；排除发起请求的会话（自引用无意义）
        lang_bundle = host._active_bundle() or bundle
        locale = str(lang_bundle.app_state.get().ui_language or lang_bundle.current_settings().ui_language)
        zh = locale.lower().startswith("zh")
        cwds = [state.cwd for state in host._workspaces.values()] or [bundle.cwd]
        in_memory = [
            {
                "id": sr.session_id,
                "title": sr.title,
                "summary": sr.summary,
                "cwd": sr.bundle.cwd,
                "turn_count": sr.turn_count,
                "message_count": sr.message_count,
                "updated_at": sr.created_at,
            }
            for sr in host._sessions.values()
        ]
        sessions = await asyncio.to_thread(
            _session_mention_candidates,
            workspaces=cwds,
            in_memory=in_memory,
            query=query,
            exclude_session_id=request.session_id,
            preferred_cwd=bundle.cwd,
            zh=zh,
        )
        await self._emit(BackendEvent(
            type="web_file_mentions",
            cwd=bundle.cwd,
            request_id=request.request_id,
            web_file_mentions={
                "query": query,
                "candidates": candidates,
                "sessions": sessions,
                "truncated": truncated,
            },
        ))

    # === 工作区（目录空间）管理 ===

    async def handle_web_request_workspaces(self, request: FrontendRequest) -> None:
        """拉取工作区列表并推送 web_workspaces 事件。"""
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        await host._push_workspaces()

    async def handle_web_add_workspace(self, request: FrontendRequest) -> None:
        """注册一个新的目录空间。

        校验与 working_directory 设置一致（expanduser、Windows 非法字符、
        缺失目录自动创建），注册成功后同步宿主工作区状态并推送
        web_workspaces + web_sessions（新目录的磁盘会话立即可见）。

        Args:
            request: 前端请求（path 必填：目录路径）
        """
        from illusion.services import workspace_registry

        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        raw = (request.path or "").strip()
        if not raw:
            await self._emit(BackendEvent(type="error", message="目录路径不能为空"))
            return

        def _register() -> tuple[Any, str | None]:
            from illusion.cli.workspace import validate_and_normalize

            resolved, err = validate_and_normalize(raw)
            if resolved is None:
                return None, err or "目录路径非法"
            return workspace_registry.register_workspace(str(resolved))

        entry, err = await asyncio.to_thread(_register)
        if entry is None or err:
            await self._emit(BackendEvent(type="error", message=err or "注册目录失败"))
            return
        host._sync_workspace_states_from_registry()
        await host._push_workspaces()
        await host._push_sessions()

    async def handle_web_remove_workspace(self, request: FrontendRequest) -> None:
        """移除一个已注册的目录空间（默认工作区不可移除，由设置管理）。

        移除即连带删除该目录的全部会话（磁盘快照 + 内存运行时 + 文件历史），
        会话列表随之清空——符合"移除目录"的语义。
        目录存在运行中的会话（busy）时拒绝移除，避免中断进行中的任务。

        Args:
            request: 前端请求（path 必填：目录路径）
        """
        from illusion.services import workspace_registry

        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        raw = (request.path or "").strip()
        if not raw:
            await self._emit(BackendEvent(type="error", message="目录路径不能为空"))
            return

        def _do_remove() -> tuple[bool, str | None]:
            from illusion.services.workspace_registry import normalize_workspace_path
            from illusion.ui.web.ws_host import _cwd_key as _ws_cwd_key

            target_cwd = normalize_workspace_path(raw)
            # 运行中的会话禁删：目录有 busy 会话时拒绝移除
            busy_sessions = [
                sr for sr in host._sessions.values()
                if _ws_cwd_key(sr.bundle.cwd) == _ws_cwd_key(target_cwd) and sr.busy
            ]
            if busy_sessions:
                return False, "目录存在运行中的会话，无法移除（请先停止任务）"
            removed = workspace_registry.unregister_workspace(raw)
            if not removed:
                return False, "该目录未注册（或为默认目录）"
            # 连带删除该目录的全部会话（磁盘 + 文件历史）
            sessions = _list_session_snapshots(target_cwd, limit=1000)
            for s in sessions:
                _delete_session_by_id(target_cwd, s["session_id"])
                _cleanup_file_history(s["session_id"])
            return True, None

        ok, err = await asyncio.to_thread(_do_remove)
        if not ok:
            await self._emit(BackendEvent(type="error", message=err or "移除目录失败"))
            return
        # 释放该目录的内存会话运行时（含活跃会话；目录已删除，会话随之清理）
        from illusion.ui.web.ws_host import _cwd_key as _ws_cwd_key

        target_key = _ws_cwd_key(await asyncio.to_thread(workspace_registry.normalize_workspace_path, raw))
        for sr in list(host._sessions.values()):
            if _ws_cwd_key(sr.bundle.cwd) == target_key:
                await host._dispose_session(sr.session_id)
        host._sync_workspace_states_from_registry()
        await host._push_workspaces()
        await host._push_sessions()

    # === Agent 管理（Web 设置表单 AgentsTab）===

    def _serialize_agent_entry(
        self,
        agent: Any,
        settings: Any,
        scope: str,
        workspace: str | None = None,
        *,
        enabled_prefs: tuple[dict[str, bool], dict[str, bool]] | None = None,
        storage_scope: str | None = None,
    ) -> dict[str, Any]:
        """将代理定义序列化为 AgentsTab 条目。

        条目携带生效模型（内置代理含 settings.agent_models 固化覆盖）与
        该模型的多模态声明（supports_images，供前端展示徽标）。

        Args:
            agent: 代理定义
            settings: 当前 Settings（用于模型引用解析与能力查询）
            scope: 作用域（builtin / user / project / plugin）
            workspace: 项目级代理所属工作区路径（其余作用域为 None）
            enabled_prefs: 预取的 (项目级, 用户级) enabled_agents 映射；
                缺省按 workspace/cwd 现取（批量序列化时应预先传入复用）
            storage_scope: 启停写入的存储作用域（插件代理按其安装作用域
                传入 user/project；缺省按 scope 推断）

        Returns:
            dict[str, Any]: 可直接 JSON 序列化的代理条目
        """
        from illusion.config.enabled import resolve
        from illusion.coordinator.agent_definitions import get_agent_enabled_preferences

        project_prefs, user_prefs = (
            enabled_prefs if enabled_prefs is not None
            else get_agent_enabled_preferences(workspace)
        )

        raw_model = str(agent.model or "").strip()
        override = ""
        if scope == "builtin":
            override = str(settings.agent_models.get(agent.name, "") or "").strip()
            if override.lower() == "inherit":
                override = ""

        model_ref: str | None = None
        model_resolved: str | None = None
        supports_images: bool | None = None
        candidate = override or raw_model
        if candidate and candidate.lower() != "inherit":
            env_key, model_name, ref = settings.resolve_agent_model_spec(candidate)
            if ref and env_key and model_name:
                model_ref = ref
                model_resolved = model_name
                supports_images = settings.get_model_capabilities(ref).supports_images

        return {
            "name": agent.name,
            "description": agent.description or "",
            "source": agent.source,
            "scope": scope,
            "workspace": workspace,
            "color": agent.color,
            # 启停回显（统一 enabled_agents 映射：项目级覆盖用户级）
            "enabled": resolve(agent.name, project_prefs, user_prefs),
            # 启停写入作用域：项目级资源/项目级插件 → project，其余 → user
            "storage_scope": storage_scope or ("project" if scope == "project" else "user"),
            # 生效模型引用（env_N.model_M）；None 表示继承当前会话模型
            "model": model_ref,
            "model_resolved": model_resolved,
            "supports_images": supports_images,
            "base_dir": agent.base_dir,
            "filename": agent.filename,
            "tools": agent.tools,
            "effort": str(agent.effort) if agent.effort is not None else None,
            "permission_mode": agent.permission_mode,
            "max_turns": agent.max_turns,
            "system_prompt": agent.system_prompt,
        }

    def _collect_agents_catalog(self, cwd: str | None = None) -> dict[str, Any]:
        """收集全部代理并按作用域分组（同步，供 to_thread 调用）。

        分组：
            - global：内置 + 用户级（~/.illusion/agents）+ 插件
            - projects：各注册工作区的项目级代理（{ws}/.illusion/agents）

        Returns:
            dict[str, Any]: web_agents 事件载荷
        """
        from illusion.config.paths import get_config_dir
        from illusion.config.settings import load_settings
        from illusion.coordinator.agent_definitions import (
            get_agent_enabled_preferences,
            get_builtin_agent_definitions,
            load_agents_dir,
        )
        from illusion.services import workspace_registry

        settings = load_settings()
        if cwd is None:
            host = getattr(self, "_host", None)
            active_bundle = host._active_bundle() if host is not None else None
            cwd = active_bundle.cwd if active_bundle is not None else None
        # 全局条目按当前工作区解析（项目级映射随目录生效），整批复用一次读取
        global_prefs = get_agent_enabled_preferences(cwd)
        global_entries: list[dict[str, Any]] = []

        for agent in get_builtin_agent_definitions():
            global_entries.append(
                self._serialize_agent_entry(agent, settings, "builtin", enabled_prefs=global_prefs))

        for agent in load_agents_dir(get_config_dir() / "agents"):
            global_entries.append(
                self._serialize_agent_entry(agent, settings, "user", enabled_prefs=global_prefs))

        try:
            import os as _os

            from illusion.config.settings import load_settings as _load_settings
            from illusion.coordinator.agent_definitions import AgentDefinition
            from illusion.plugins.loader import load_plugins as _load_plugins

            for plugin in _load_plugins(_load_settings(), cwd or _os.getcwd()):
                if not getattr(plugin, "enabled", True):
                    continue
                for agent_def in getattr(plugin, "agents", []) or []:
                    if isinstance(agent_def, AgentDefinition):
                        global_entries.append(
                            self._serialize_agent_entry(
                                agent_def, settings, "plugin", enabled_prefs=global_prefs,
                                storage_scope="project" if getattr(plugin, "scope", "user") == "project" else "user"))
        except Exception:
            log.exception("收集插件代理失败")

        projects: list[dict[str, Any]] = []
        for view in workspace_registry.resolve_workspace_views():
            agents_dir = Path(view["path"]) / ".illusion" / "agents"
            # 项目级条目按各自工作区解析（项目级映射按目录隔离）
            project_prefs = get_agent_enabled_preferences(view["path"])
            entries = [
                self._serialize_agent_entry(
                    agent, settings, "project", view["path"], enabled_prefs=project_prefs)
                for agent in load_agents_dir(agents_dir)
            ]
            projects.append({
                "workspace": view["path"],
                "name": view["name"],
                "is_default": view["is_default"],
                "available": view["available"],
                "agents": entries,
            })

        return {"global": global_entries, "projects": projects}

    async def _push_agents(self, cwd: str | None = None) -> None:
        """收集并推送 web_agents 事件（供多处复用）。"""
        catalog = await asyncio.to_thread(self._collect_agents_catalog, cwd)
        await self._emit(BackendEvent(type="web_agents", web_agents=catalog))

    async def handle_web_request_agents(self, request: FrontendRequest) -> None:
        """拉取代理列表（内置/全局/项目级分组）并推送 web_agents 事件。

        Args:
            request: 前端请求（无附加字段）
        """
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        target_bundle = await asyncio.to_thread(self._resolve_resource_bundle, request)
        await self._push_agents(target_bundle.cwd)

    def _allowed_agents_dirs(self) -> set[str]:
        """返回允许读写的 agents 目录集合（规范化）。

        用户级：``~/.illusion/agents``；项目级：各注册工作区的
        ``{workspace}/.illusion/agents``。base_dir 必须命中集合才允许
        更新/删除——防止 `"内置/插件不可删"` 只在前端隐藏按钮、服务端
        可传任意目录删除/改写任意 .md 文件的漏洞。

        Returns:
            set[str]: 经过 normcase 规范化的目录绝对路径集合
        """
        import os as _os

        from illusion.config.paths import get_config_dir
        from illusion.services import workspace_registry

        dirs: set[str] = {str((get_config_dir() / "agents").resolve())}
        # 默认工作区（settings.working_directory）未注册时也属于项目级候选
        try:
            for view in workspace_registry.resolve_workspace_views():
                dirs.add(str((Path(view["path"]) / ".illusion" / "agents").resolve()))
        except Exception:
            log.exception("读取工作区注册表失败，仅限用户级目录")
        return {_os.path.normcase(p) for p in dirs}

    def _validate_model_value(self, model: Any) -> tuple[bool, str]:
        """规范化模型更新值：inherit/空为继承；其余必须是合法 env 引用。

        Returns:
            tuple[bool, str]: (是否合法, 规范值或错误信息)
        """
        from illusion.config.settings import load_settings

        model_str = str(model if model is not None else "").strip()
        if model_str.lower() in ("", "inherit"):
            return True, "inherit"
        settings = load_settings()
        env_key, _mn, ref = settings.resolve_agent_model_spec(model_str)
        if not ref or not env_key:
            return False, (
                f"未知模型 '{model_str}'：请使用 env_N.model_M 引用或 'inherit'"
            )
        return True, ref

    def _is_allowed_agents_dir(self, base_dir: str) -> bool:
        """base_dir 是否命中允许的 agents 目录列表。"""
        import os as _os

        return _os.path.normcase(str(Path(base_dir))) in self._allowed_agents_dirs()

    def _update_agent_on_disk(
        self, fields: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """按字段定位并更新一个 .md 代理定义（同步，供 to_thread 调用）。

        安全约束：
            - base_dir 必须命中允许的 agents 目录（用户级/已注册工作区）
            - 模型值必须为合法的 env_N.model_M 引用或 inherit（与内置分支
              同一校验，避免裸模型名落盘后再 404）

        Args:
            fields: 请求载荷（name/base_dir 必填；model 及其余受管字段可选）

        Returns:
            tuple[bool, str | None]: (是否成功, 错误信息)
        """

        from illusion.coordinator.agent_definitions import load_agents_dir

        name = str(fields.get("name", "")).strip()
        base_dir = str(fields.get("base_dir", "")).strip()
        if not name or not base_dir:
            return False, "缺少代理名称或定义目录"
        if not self._is_allowed_agents_dir(base_dir):
            return False, f"目录 {base_dir} 不在允许的子智能体定义目录列表中"

        model_ok, model_value = self._validate_model_value(fields.get("model"))
        if not model_ok:
            return False, model_value

        target = next(
            (a for a in load_agents_dir(Path(base_dir)) if a.name == name), None)
        if target is None:
            return False, f"目录 {base_dir} 下未找到代理 '{name}'"

        from illusion.services.agent_creator import update_agent_definition_file

        updates: dict[str, Any] = {}
        for key in ("model", "description", "system_prompt", "tools",
                    "effort", "permission_mode", "max_turns"):
            if key in fields:
                updates[key] = fields[key]
        if "model" in updates:
            updates["model"] = model_value
        try:
            update_agent_definition_file(target, updates)
        except (ValueError, OSError) as exc:
            return False, str(exc)
        return True, None

    async def handle_web_update_agent(self, request: FrontendRequest) -> None:
        """更新代理配置并推送刷新后的 web_agents。

        内置代理（source=builtin）仅允许改模型：写 settings.agent_models
        固化到 settings.json（"inherit" 清除覆盖）；用户/项目级代理直接
        外科手术式改写其 .md frontmatter（模型值校验与内置分支一致）。

        Args:
            request: 前端请求（fields 携带 name/source/base_dir/model 等）
        """
        from illusion.config.settings import load_settings, save_settings

        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        fields = request.fields or {}
        name = str(fields.get("name", "")).strip()
        source = str(fields.get("source", "user")).strip()

        if source == "builtin":
            if not name:
                await self._emit(BackendEvent(
                    type="web_agent_op_result", web_agent_op="update",
                    success=False, error="缺少代理名称"))
                return
            from illusion.coordinator.agent_definitions import get_builtin_agent_definitions

            builtin_names = {a.name for a in get_builtin_agent_definitions()}
            if name not in builtin_names:
                await self._emit(BackendEvent(
                    type="web_agent_op_result", web_agent_op="update",
                    success=False, error=f"'{name}' 不是内置子智能体"))
                return
            model_ok, model_value = self._validate_model_value(fields.get("model"))
            if not model_ok:
                await self._emit(BackendEvent(
                    type="web_agent_op_result", web_agent_op="update",
                    success=False, error=model_value))
                return
            settings = load_settings()
            if model_value == "inherit":
                settings.agent_models.pop(name, None)
            else:
                settings.agent_models[name] = model_value
            save_settings(settings)
            await self._push_agents()
            await self._refresh_resources_after_agent_op()
            await self._emit(BackendEvent(
                type="web_agent_op_result", web_agent_op="update",
                success=True))
            return

        ok, err = await asyncio.to_thread(self._update_agent_on_disk, fields)
        await self._push_agents()
        if ok:
            await self._refresh_resources_after_agent_op()
        await self._emit(BackendEvent(
            type="web_agent_op_result", web_agent_op="update",
            success=ok, error=err))

    def _delete_agent_on_disk(
        self, fields: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """按字段定位并删除一个用户创建的 .md 代理定义（同步）。"""
        from illusion.coordinator.agent_definitions import load_agents_dir
        from illusion.services.agent_creator import delete_agent_definition_file

        name = str(fields.get("name", "")).strip()
        base_dir = str(fields.get("base_dir", "")).strip()
        if not name or not base_dir:
            return False, "缺少代理名称或定义目录"
        if not self._is_allowed_agents_dir(base_dir):
            return False, f"目录 {base_dir} 不在允许的子智能体定义目录列表中"
        target = next(
            (a for a in load_agents_dir(Path(base_dir)) if a.name == name), None)
        if target is None:
            return False, f"目录 {base_dir} 下未找到代理 '{name}'"
        try:
            delete_agent_definition_file(target)
        except (ValueError, OSError) as exc:
            return False, str(exc)
        return True, None

    async def handle_web_delete_agent(self, request: FrontendRequest) -> None:
        """删除用户创建的代理定义文件并推送刷新后的 web_agents。

        仅用户创建的代理可删除（内置/插件拒绝）。

        Args:
            request: 前端请求（fields 携带 name/base_dir）
        """
        host = self._host
        if host._bundle is None:
            await self._emit(BackendEvent(type="error", message="运行时未就绪"))
            return
        ok, err = await asyncio.to_thread(
            self._delete_agent_on_disk, request.fields or {})
        await self._push_agents()
        if ok:
            await self._refresh_resources_after_agent_op()
        await self._emit(BackendEvent(
            type="web_agent_op_result", web_agent_op="delete",
            success=ok, error=err))

    async def _refresh_resources_after_agent_op(self) -> None:
        """代理增删改后刷新右栏资源快照（agents 区块与派发描述同步）。"""
        host = self._host
        bundle = host._active_bundle() or host._bundle
        if bundle is not None:
            await self._push_resources(bundle)

    async def _emit_query_error(self, request: FrontendRequest, message: str) -> None:
        """失败也按查询请求回执，使它只结束自己的等待状态。"""
        await self._emit(BackendEvent(
            type="web_query_result", web_request_id=request.request_id or "",
            web_command=request.command or "", web_query_kind="text",
            web_query_payload=message, is_error=True,
        ), session_id=request.session_id)

    async def handle_web_queue_action(self, request: FrontendRequest) -> None:
        """待发送队列操作（移除 / 立即发送）。

        Args:
            request: 前端请求（queue_action + queue_item_id 必填）
        """
        await self._host._handle_queue_action(request)

    async def handle_web_query(self, request: FrontendRequest) -> None:
        """B 通道精细化指令处理。

        复用 CommandRegistry 的 handler 拿到 CommandResult，但渲染层映射到
        web_query_result（不产生 command_result 事件）。

        不经过 _process_line/handle_line，避免 transcript_item/hook reload 副作用。

        Args:
            request: 前端请求（command/args/request_id 必填）
        """
        host = self._host
        command = request.command or ""
        line = f"/{command} {request.args or ''}".strip()
        if is_plugin_toggle_command(line):
            await self.reject_legacy_plugin_toggle(request)
            return
        if host._bundle is None:
            await self._emit_query_error(request, "运行时未就绪")
            return
        session = host._resolve_session(request.session_id)
        if session is None:
            await self._emit_query_error(request, "会话尚未就绪")
            return
        bundle = session.bundle
        request_id = request.request_id or ""
        session_id = session.session_id

        # rename 目标会话可能已从内存淘汰或位于其他工作区：_resolve_session 会
        # 回退到活跃会话，导致 rename_handler 用错目录读 meta（报"会话不存在"）。
        # 按 sid 定位目标所属工作区并改用该 bundle 执行（read_meta 依赖 context.cwd）。
        if (
            command == "rename"
            and request.session_id
            and session.session_id != request.session_id
        ):
            located = host._locate_session_workspace(request.session_id)
            if located:
                try:
                    ws_bundle = host._workspace_bundle_for(located) or await host._get_or_build_bundle(located)
                except Exception:
                    log.exception("重命名定位工作区失败: cwd=%s", located)
                else:
                    bundle = ws_bundle
                    session_id = request.session_id

        # 执行型/查询型（compact/export/init 及无参查询）：复用 registry handler
        # （rename 跨工作区时 bundle 已切换为目标会话所属工作区）
        result = await _run_command_via_registry(line, bundle)
        if result is None:
            # 已通过 select_request 或其他机制处理
            return
        # 命令返回了 replay_messages（如 compact 压缩后的历史）：
        # 先发文本结果（toast 提示压缩前后数量），再发 transcript_replace
        # 让前端一次性替换转录，与后端引擎状态对齐
        if result.replay_messages:
            if result.message:
                await self._emit(BackendEvent(
                    type="web_query_result", web_request_id=request_id, web_command=command,
                    web_query_kind="text", web_query_payload=result.message,
                ), session_id=session_id)
            replay_items = build_replay_items(result.replay_messages)
            await self._emit(BackendEvent(
                type="web_query_result", web_request_id=request_id, web_command=command,
                web_query_kind="transcript_replace", web_query_payload=replay_items,
            ), session_id=session_id)
            return
        payload = result.message or ""
        await self._emit(BackendEvent(
            type="web_query_result", web_request_id=request_id, web_command=command,
            web_query_kind="text", web_query_payload=payload,
        ), session_id=session_id)
        # rename 后刷新会话列表（title 变化需更新侧边栏）
        if command == "rename":
            for sr in host._sessions.values():
                host._refresh_session_display(sr)
            await host._push_sessions()


    # === 内置浏览器（右栏可视化面板）===

    def _browser_manager(self, request: FrontendRequest) -> Any | None:
        """解析浏览器管理器（目标工作区 bundle 持有；未启用时 None）。"""
        try:
            bundle = self._resolve_resource_bundle(request, require_match=True)
        except ValueError:
            return None
        return bundle.browser_manager

    async def _push_browser_state(self, manager: Any, error: str | None = None) -> None:
        """把浏览器当前状态推给前端（面板打开/Tab 变化；error=最近一次导航失败）。"""
        try:
            if manager.is_open:
                backend = await manager.ensure_started()
                state = await backend.get_state()
                payload: dict[str, Any] = {
                    "open": True,
                    "mode": backend.mode,
                    "tabs": [t.to_dict() for t in state.tabs],
                    "viewport_width": state.viewport_width,
                    "viewport_height": state.viewport_height,
                }
                if error:
                    payload["error"] = error
                await self._emit(BackendEvent(type="browser_state", browser=payload))
            else:
                await self._emit(BackendEvent(type="browser_state", browser={
                    "open": False, "mode": manager.mode, "tabs": [],
                }))
        except Exception:
            log.exception("推送浏览器状态失败")

    async def handle_web_browser_open(self, request: FrontendRequest) -> None:
        """打开右栏浏览器面板（无浏览器时启动）。"""
        manager = self._browser_manager(request)
        if manager is None:
            await self._emit(BackendEvent(
                type="error",
                message="Browser is unavailable: enable the browser-use plugin first.",
            ))
            return
        from illusion.browser.base import BrowserCommandError
        try:
            await manager.panel_open()
        except BrowserCommandError as exc:
            await self._report_browser_error(exc)
            return
        await self._push_browser_state(manager)
        await self.handle_web_browser_capture(request)

    async def handle_web_browser_close(self, request: FrontendRequest) -> None:
        """关闭右栏浏览器面板（托管模式同时关闭浏览器进程）。"""
        manager = self._browser_manager(request)
        if manager is None:
            return
        await manager.panel_close()
        await self._push_browser_state(manager)

    async def _background_navigate(
        self, manager: Any, backend: Any, tab_id: str, url: str = "", *, action: str = "navigate",
    ) -> None:
        """导航、刷新及历史切换不占用 WS 分发循环；失败也补推真实画面。"""
        from illusion.browser.base import BrowserCommandError
        error = None
        try:
            if action == "navigate":
                await backend.navigate(tab_id, url)
            else:
                await getattr(backend, action)(tab_id)
        except BrowserCommandError as exc:
            # 导航期间用户关闭了标签页/浏览器：失败由关闭引起，静默丢弃——
            # 不弹 error toast，也不把错误写进 browser_state
            if manager.is_open:
                error = self._browser_error_message(exc)
                if error is not None:
                    await self._emit(BackendEvent(type="error", message=error))
        await self._push_browser_state(manager, error=error)
        if manager.is_open:
            try:
                await manager.panel_capture(tab_id)
            except BrowserCommandError:
                pass

    async def handle_web_browser_navigate(self, request: FrontendRequest) -> None:
        """面板 URL 栏导航（后台执行：立即回执，不等待页面加载）。"""
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None:
            await self._emit(BackendEvent(
                type="error",
                message="Browser is unavailable: enable the browser-use plugin first.",
            ))
            return
        if not manager.is_open:
            # 入口自开：右栏输入/+ 面板可能在 open 完成前就并发到达导航，
            # 各自补齐打开动作，避免竞态丢请求
            try:
                await manager.panel_open()
            except BrowserCommandError as exc:
                await self._report_browser_error(exc)
                return
        backend = await manager.ensure_started()
        url = request.url or "about:blank"
        tab_id = request.tab_id
        if not tab_id:
            # 零 tab：优先接管空白 tab，否则新建（都是瞬时操作）
            try:
                tabs = await backend.list_tabs()
            except BrowserCommandError:
                tabs = []
            blank = next((t for t in tabs if t.url == "about:blank"), None)
            if blank is not None:
                tab_id = blank.id
            elif not tabs:
                # 桌面：create-with-url 直建；托管：new_tab(None)+后台导航
                if backend.mode == "desktop":
                    try:
                        await backend.new_tab(url)
                    except BrowserCommandError as exc:
                        error = self._browser_error_message(exc)
                        if error is not None:
                            await self._emit(BackendEvent(type="error", message=error))
                        await self._push_browser_state(manager, error=error)
                        return
                    await self._push_browser_state(manager)
                    tab = await backend.get_active_tab()
                    manager.schedule_capture(tab.id)
                    return
                created = await backend.new_tab(None)
                await self._push_browser_state(manager)
                self._host._create_background_task(
                    self._background_navigate(manager, backend, created.id, url))
                return
            else:
                tab = await backend.get_active_tab()
                tab_id = tab.id
        # 导航后台化：立即返回（面板 busy 指示由前端自持），完成/失败后推状态
        self._host._create_background_task(
            self._background_navigate(manager, backend, tab_id, url))

    async def handle_web_browser_back(self, request: FrontendRequest) -> None:
        """面板后退（goBack）。"""
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        tab_id = request.tab_id
        if not tab_id:
            tab = await backend.get_active_tab()
            tab_id = tab.id
        self._host._create_background_task(
            self._background_navigate(manager, backend, tab_id, action="go_back"))

    async def handle_web_browser_forward(self, request: FrontendRequest) -> None:
        """面板前进（goForward）。"""
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        tab_id = request.tab_id
        if not tab_id:
            tab = await backend.get_active_tab()
            tab_id = tab.id
        self._host._create_background_task(
            self._background_navigate(manager, backend, tab_id, action="go_forward"))

    async def handle_web_browser_pick_start(self, request: FrontendRequest) -> None:
        """启动网页元素拾取：向激活 tab 注入选择器脚本，用户点击/Esc 时返回。

        脚本由前端下发（Promise 式：注入一次即启动选择态，用户操作完成后
        resolve）。结果经 browser_pick_result 事件广播。
        """
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        script = request.value or ""
        if not script:
            await self._emit(BackendEvent(
                type="browser_pick_result", pick={"error": "Element picking script missing."},
            ))
            return
        try:
            tab = await backend.get_active_tab()
        except BrowserCommandError as exc:
            # 无可用 tab（桌面端无 guest attach / 托管端零 tab）：无元素可拾取
            await self._emit(BackendEvent(
                type="browser_pick_result", pick={"error": str(exc)},
            ))
            return
        # 后台等待用户拾取（长任务）：不阻塞 WS 分发循环
        async def _run_pick() -> None:
            try:
                element = await backend.pick_script(tab.id, script)
                await self._emit(BackendEvent(type="browser_pick_result", pick=element))
            except BrowserCommandError as exc:
                await self._emit(BackendEvent(
                    type="browser_pick_result", pick={"error": str(exc)},
                ))
            except Exception:
                log.exception("网页元素拾取失败")
        self._host._create_background_task(_run_pick())

    async def handle_web_browser_pick_cancel(self, request: FrontendRequest) -> None:
        """取消进行中的网页元素拾取。"""
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        try:
            tab = await backend.get_active_tab()
            await backend.pick_cancel(tab.id)
        except BrowserCommandError:
            pass

    async def handle_web_browser_reload(self, request: FrontendRequest) -> None:
        """面板刷新（页面 reload，而非仅重拍截图）。"""
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        tab_id = request.tab_id
        if not tab_id:
            tab = await backend.get_active_tab()
            tab_id = tab.id
        self._host._create_background_task(
            self._background_navigate(manager, backend, tab_id, action="reload"))

    async def handle_web_browser_devtools(self, request: FrontendRequest) -> None:
        """打开调试工具 ⋯ 菜单项；仅桌面桥支持）。"""
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        tab_id = request.tab_id
        if not tab_id:
            tab = await backend.get_active_tab()
            tab_id = tab.id
        try:
            await backend.open_devtools(tab_id)
        except BrowserCommandError as exc:
            await self._report_browser_error(exc)

    async def handle_web_browser_capture(self, request: FrontendRequest) -> None:
        """面板打开/刷新时主动拉取一帧截图（同时推送状态，URL 栏同步）。

        抓帧走后台（schedule_capture）：桌面桥截图可能等待页面首帧/加载数秒，
        在串行分发循环里同步等待会阻塞后续请求（新 tab 状态迟到、用户切到
        其他标签页后又被抢回）。状态推送为轻量 getState，保持同步。
        """
        manager = self._browser_manager(request)
        await self._schedule_browser_capture(manager, request.tab_id)

    async def handle_web_browser_tabs(self, request: FrontendRequest) -> None:
        """面板 Tab 条操作（new/close/select）。

        new 带 URL 时（文件预览卡片 + 面板）：浏览器未打开则先自开再建 tab；
        建页瞬时完成、导航后台执行（等待加载会卡死串行分发循环——慢站点
        下"+ 输入网址"表现为整面板一分钟无响应）。close/select 均为瞬时操作。
        """
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None:
            await self._emit(BackendEvent(
                type="error",
                message="Browser is unavailable: enable the browser-use plugin first.",
            ))
            return
        action = (request.browser_action or "list").lower()
        if not manager.is_open:
            if action == "new":
                try:
                    await manager.panel_open()
                except BrowserCommandError as exc:
                    await self._report_browser_error(exc)
                    return
            else:
                return
        backend = await manager.ensure_started()
        if action == "new":
            # 桌面：create-with-url（渲染层 src 一次加载，瞬时回执）；
            # 托管：new_tab(None) + 后台导航（page.goto 等待加载会卡串行循环）
            if request.url and backend.mode == "desktop":
                try:
                    await backend.new_tab(request.url)
                except BrowserCommandError as exc:
                    error = self._browser_error_message(exc)
                    if error is not None:
                        await self._emit(BackendEvent(type="error", message=error))
                    await self._push_browser_state(manager, error=error)
                    return
                await self._push_browser_state(manager)
                await self.handle_web_browser_capture(request)
                return
            try:
                info = await backend.new_tab(None)
            except BrowserCommandError as exc:
                error = self._browser_error_message(exc)
                if error is not None:
                    await self._emit(BackendEvent(type="error", message=error))
                await self._push_browser_state(manager, error=error)
                return
            await self._push_browser_state(manager)
            if request.url:
                self._host._create_background_task(
                    self._background_navigate(manager, backend, info.id, request.url))
            else:
                manager.schedule_capture(info.id)
            return
        try:
            if action == "close" and request.tab_id:
                await backend.close_tab(request.tab_id)
            elif action == "select" and request.tab_id:
                await backend.select_tab(request.tab_id)
        except BrowserCommandError as exc:
            await self._report_browser_error(exc)
            return
        # close 后 request.tab_id 已失效（原 tab 不存在），select 后新 tab 即
        # active：统一传 None 让后台抓帧解析当前激活 tab，避免抓已关闭 tab
        await self._schedule_browser_capture(manager, None)

    async def handle_web_browser_resize(self, request: FrontendRequest) -> None:
        """面板视口调节。"""
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        backend = await manager.ensure_started()
        try:
            tab = await backend.get_active_tab()
            await backend.resize(tab.id, request.width or 1280, request.height or 720)
        except BrowserCommandError as exc:
            await self._report_browser_error(exc)
            return
        await self._push_browser_state(manager)

    async def handle_web_browser_interact(self, request: FrontendRequest) -> None:
        """Web 版截图流上的用户交互转发（点击/滚动/按键/输入）。"""
        from illusion.browser.base import BrowserCommandError
        manager = self._browser_manager(request)
        if manager is None or not manager.is_open:
            return
        kind = request.browser_action or "click"
        try:
            await manager.interact(
                kind,
                request.x or 0.0,
                request.y or 0.0,
                dx=request.dx or 0.0,
                dy=request.dy or 0.0,
                key=request.value or "",
                text=request.query or "",
            )
        except BrowserCommandError as exc:
            await self._report_browser_error(exc)

    # === 插件启用/禁用开关（右栏插件列表 + 设置页插件 Tab）===

    async def emit_plugin_toggle_error(self, message: str, cwd: str | None = None) -> None:
        """插件写入反馈独立于正在运行的会话。"""
        await self._emit(BackendEvent(type="web_plugin_toggle_error", message=message, cwd=cwd))

    async def reject_legacy_plugin_toggle(self, request: FrontendRequest) -> None:
        """Web 只在插件面板提供启停操作。"""
        await self.emit_plugin_toggle_error("请在插件面板中启用或禁用插件", request.cwd)

    async def handle_web_plugin_toggle(self, request: FrontendRequest) -> None:
        """另一标签页重新启用浏览器前，先完成上一次禁用的 purge 和推送。"""
        lock = _plugin_toggle_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        async with lock:
            await self._set_plugin_and_refresh(request)

    async def _set_plugin_and_refresh(self, request: FrontendRequest) -> None:
        """先在资源列表所属工作区持久化一次，再刷新各活跃宿主的有效运行时。"""
        from illusion.plugins.loader import set_plugin_enabled
        from illusion.ui.web.ws_host import _cwd_key, iter_active_hosts

        host = self._host
        name = (request.setting_key or "").strip()
        enabled = request.setting_value
        cwd = request.cwd
        try:
            target = self._resolve_resource_bundle(request, require_match=True)
            cwd = target.cwd
            if not name or not isinstance(enabled, bool):
                raise ValueError("切换插件需要插件名和布尔启用状态")
            scope = set_plugin_enabled(name, enabled, cwd, scope=request.plugin_scope)
        except ValueError as exc:
            await self.emit_plugin_toggle_error(str(exc), cwd)
            return

        target_key = _cwd_key(cwd)
        project_key = target_key if scope == "project" else None
        peers = [host, *(p for p in iter_active_hosts() if p is not host and p._bundle is not None and not p._ws_closed)]
        views: dict[str, tuple[HookRegistry, bool]] = {}
        failed: list[str] = []
        retired: list[tuple[str, BrowserManager]] = []
        for peer in peers:
            api = peer._web_api
            for key, group in api._plugin_workspace_groups(project_key).items():
                try:
                    manager = api._refresh_plugin_workspace(key, group, name, views)
                    # 插件可能携带 MCP 服务器：并行对账连接与工具挂载
                    await _sync_mcp_runtime(group)
                    # 插件启停会改变技能/命令/子智能体清单：重建系统提示词
                    _refresh_engine_prompts(group)
                    if manager is not None:
                        retired.append((group[0].cwd, manager))
                except Exception:
                    failed.append(group[0].cwd)
                    log.exception("热切换插件失败: cwd=%s", group[0].cwd)
        # 全部引擎先同步撤销工具。关闭浏览器可能让出事件循环，此时新会话
        # 必须从已更新的工作区引擎继承元数据。
        for retired_cwd, manager in retired:
            try:
                await manager.aclose(purge=True)
            except Exception:
                failed.append(retired_cwd)
                log.exception("关闭插件浏览器失败: cwd=%s", retired_cwd)

        # 每个连接只推当前可见的受影响目录，发起方另外刷新原列表所属目录。
        snapshots = []
        for peer in peers:
            active = peer._active_bundle()
            if active is None:
                continue
            active_key = _cwd_key(active.cwd)
            if project_key is not None and active_key != project_key:
                continue
            if peer is not host or active_key != target_key:
                snapshots.append((peer._web_api, active))
        snapshots.append((self, target))
        # 去重：同一连接同一 bundle 只推一份（peers 已含 host 时避免重复推送）
        deduped: list[tuple[Any, Any]] = []
        seen_snapshots: set[tuple[int, int]] = set()
        for api, bundle in snapshots:
            marker = (id(api), id(bundle))
            if marker in seen_snapshots:
                continue
            seen_snapshots.add(marker)
            deduped.append((api, bundle))
        snapshots = deduped
        snapshot_cache: dict[str, dict[str, Any]] = {}
        for api, bundle in snapshots:
            try:
                await api._push_resources(bundle, snapshot_cache=snapshot_cache)
            except Exception:
                failed.append(bundle.cwd)
                log.exception("推送插件资源快照失败: cwd=%s", bundle.cwd)
        if failed:
            await self.emit_plugin_toggle_error(f"插件设置已保存，刷新失败: {', '.join(dict.fromkeys(failed))}", cwd)
            return
        await self._emit(BackendEvent(
            type="web_setting_changed", cwd=cwd,
            setting_key="plugin_toggle", setting_value={"name": name, "enabled": enabled},
        ))

    # === 七大扩展模块启停开关（设置页模块 Tab）===

    async def emit_module_toggle_error(self, message: str, cwd: str | None = None) -> None:
        """模块启停失败反馈独立于正在运行的会话。"""
        await self._emit(BackendEvent(type="web_module_toggle_error", message=message, cwd=cwd))

    async def handle_web_module_toggle(self, request: FrontendRequest) -> None:
        """设置面板七大模块（skill/command/rule/hook/mcp/agent）启停开关。

        与插件开关共用每事件循环的互斥锁（均可能写 settings.json /
        permissions.json），写入后热刷新钩子注册表并向相关工作区推送
        资源快照（技能/代理在下次派发时自然读取新存储）。
        """
        lock = _plugin_toggle_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        async with lock:
            await self._set_module_and_refresh(request)

    async def _set_module_and_refresh(self, request: FrontendRequest) -> None:
        """持久化模块启停并刷新各活跃宿主的钩子注册表与资源快照。"""
        from illusion.services.module_toggle import set_module_enabled
        from illusion.ui.web.ws_host import _cwd_key, iter_active_hosts

        host = self._host
        module = (request.module or "").strip()
        name = (request.setting_key or "").strip()
        enabled = request.setting_value
        cwd = request.cwd
        try:
            target = self._resolve_resource_bundle(request, require_match=True)
            cwd = target.cwd
            # settings/permissions 的读改写是同步磁盘 I/O，放线程池执行，
            # 避免阻塞事件循环导致按钮点击到推送之间出现可感知延迟
            scope = await asyncio.to_thread(set_module_enabled, request)
        except (ValueError, OSError, TypeError) as exc:
            await self.emit_module_toggle_error(str(exc), cwd)
            return

        target_key = _cwd_key(cwd)
        # 用户级开关作用于全部工作区（settings.json 全局共享），项目级只影响
        # 目标目录；刷新与快照推送都按此范围执行，避免"其他目录状态不更新"
        user_scope = scope == "user"
        from illusion.hooks.loader import load_hook_registry

        peers = [host, *(p for p in iter_active_hosts() if p is not host and p._bundle is not None and not p._ws_closed)]
        failed: list[str] = []
        target_bundles: list[RuntimeBundle] = []
        prompt_bundles: list[RuntimeBundle] = []
        for peer in peers:
            for bundle in peer._workspace_bundles():
                if not user_scope and _cwd_key(bundle.cwd) != target_key:
                    continue
                target_bundles.append(bundle)
                try:
                    bundle.hook_executor.update_registry(
                        load_hook_registry(bundle.current_settings(), bundle.current_plugins(), bundle.cwd)
                    )
                except Exception:
                    failed.append(bundle.cwd)
                    log.exception("热刷新钩子注册表失败: cwd=%s", bundle.cwd)
            # 会话引擎持有独立系统提示词（与工作区引擎分开），一并收集
            for session in peer._sessions.values():
                if not user_scope and _cwd_key(session.bundle.cwd) != target_key:
                    continue
                prompt_bundles.append(session.bundle)
        prompt_bundles.extend(target_bundles)

        # MCP 启停：就地断开/挂载连接与工具，当前会话立即生效；
        # 用户级服务器存在于每个工作区运行时，逐工作区对账
        if module == "mcp":
            await _sync_mcp_runtime(target_bundles)

        # 系统提示词热刷新：技能/命令/规则/子智能体/插件清单随启停重建，
        # 否则模型仍被告知已禁用的资源可用（终端每轮重建，此处对齐）
        _refresh_engine_prompts(prompt_bundles)

        # 快照推送：用户级开关推给所有活跃会话（各自工作区视图），
        # 项目级开关仅推目标目录及其会话
        snapshots: list[tuple[Any, RuntimeBundle]] = []
        for peer in peers:
            if user_scope:
                for bundle in peer._workspace_bundles():
                    snapshots.append((peer._web_api, bundle))
                for session in peer._sessions.values():
                    snapshots.append((peer._web_api, session.bundle))
            else:
                active = peer._active_bundle()
                if active is None:
                    continue
                if peer is not host and _cwd_key(active.cwd) != target_key:
                    continue
                snapshots.append((peer._web_api, active))
        snapshots.append((self, target))
        # 同一连接同一目录只推一份（工作区 bundle 与会话 bundle 共享数据）
        deduped: list[tuple[Any, RuntimeBundle]] = []
        seen_snapshots: set[tuple[int, str]] = set()
        for api, bundle in snapshots:
            marker = (id(api), _cwd_key(bundle.cwd))
            if marker in seen_snapshots:
                continue
            seen_snapshots.add(marker)
            deduped.append((api, bundle))
        snapshot_cache: dict[str, dict[str, Any]] = {}
        for api, bundle in deduped:
            try:
                await api._push_resources(bundle, snapshot_cache=snapshot_cache)
            except Exception:
                failed.append(bundle.cwd)
                log.exception("推送模块资源快照失败: cwd=%s", bundle.cwd)
        if failed:
            await self.emit_module_toggle_error(
                f"设置已保存，刷新失败: {', '.join(dict.fromkeys(failed))}", cwd)
            return
        # 代理启停同时推送代理目录（AgentsTab 行内开关状态回填）
        if module == "agent":
            await self._push_agents(cwd)
        await self._emit(BackendEvent(
            type="web_setting_changed", cwd=cwd,
            setting_key="module_toggle",
            setting_value={"module": module, "name": name, "enabled": enabled, "scope": scope},
        ))

    def _plugin_workspace_groups(self, project_key: str | None) -> dict[str, list[RuntimeBundle]]:
        """工作区放在会话浅拷贝之前，使 manager 的生命周期归属本连接的工作区。"""
        from illusion.ui.web.ws_host import _cwd_key

        groups: dict[str, list[RuntimeBundle]] = {}
        live = {id(b): b for b in self._host._workspace_bundles()}
        live.update((id(s.bundle), s.bundle) for s in self._host._sessions.values())
        for bundle in live.values():
            key = _cwd_key(bundle.cwd)
            if project_key is None or key == project_key:
                groups.setdefault(key, []).append(bundle)
        return groups

    def _refresh_plugin_workspace(
        self, key: str, bundles: list[RuntimeBundle], name: str, views: dict[str, tuple[HookRegistry, bool]],
    ) -> BrowserManager | None:
        """同一 cwd 跨连接复用只读发现结果，各自绑定运行对象。MCP 在 build_runtime 时重建。"""
        from illusion.hooks.loader import load_hook_registry
        from illusion.plugins.loader import native_browser_enabled

        if key not in views:
            workspace = bundles[0]
            plugins = workspace.current_plugins()
            hooks = load_hook_registry(workspace.current_settings(), plugins, workspace.cwd)
            views[key] = hooks, native_browser_enabled(plugins)
        hooks, browser_enabled = views[key]
        # 原地更新，已进入查询循环的引擎仍持有此执行器和会话级 hook store。
        for bundle in bundles:
            bundle.hook_executor.update_registry(hooks)
        if name == "browser-use":
            return self._hot_toggle_browser_tools(bundles, browser_enabled)
        return None

    def _hot_toggle_browser_tools(self, bundles: list[RuntimeBundle], enabled: bool) -> BrowserManager | None:
        """浏览器管理器只在同一工作区共享，返回已解除绑定的管理器供异步关闭。"""
        from illusion.browser import BrowserConfig, BrowserManager
        from illusion.tools.browser_tools import apply_browser_toggle

        workspace = bundles[0]
        previous = workspace.browser_manager
        manager = previous if enabled else None
        if enabled:
            if manager is None:
                settings = workspace.current_settings()
                manager = BrowserManager(BrowserConfig(
                    kernel=settings.browser.kernel,
                    headless=settings.browser.headless,
                    viewport_width=settings.browser.viewport_width,
                    viewport_height=settings.browser.viewport_height,
                    proxy=settings.browser.proxy,
                ))
            manager.on_state_change = self._host._emit_browser_state
            manager.on_frame = self._host._emit_browser_frame
        for bundle in bundles:
            bundle.browser_manager = manager
            apply_browser_toggle(bundle.engine, bundle.tool_registry, manager, enabled)
        return None if enabled else previous


def _refresh_engine_prompts(bundles: list[RuntimeBundle]) -> None:
    """按当前配置重建各引擎系统提示词（技能/规则/子智能体/插件清单）。

    系统提示词在会话创建时固化；启停资源后必须重建，否则模型仍被告知
    被禁用的技能/子智能体可用（终端在每轮重建，Web 由本函数对齐）。
    """
    from illusion.hooks.utils import wrap_in_system_reminder
    from illusion.prompts import build_runtime_system_prompt

    seen_engines: set[int] = set()
    for bundle in bundles:
        engine = getattr(bundle, "engine", None)
        if engine is None or id(engine) in seen_engines:
            continue
        seen_engines.add(id(engine))
        try:
            latest = ""
            for message in reversed(engine.messages):
                if message.role == "user" and message.text.strip():
                    latest = message.text.strip()
                    break
            prompt = build_runtime_system_prompt(
                bundle.current_settings(),
                cwd=bundle.cwd,
                latest_user_prompt=latest or None,
                permission_mode=bundle.engine.permission_checker.effective_mode,
                plan_session_id=bundle.engine.session_id or None,
                channel_hint=getattr(bundle, "channel_hint", None),
            )
            for ctx in getattr(bundle, "hook_additional_contexts", None) or []:
                if ctx:
                    separator = chr(10) * 2
                    prompt = prompt + separator + wrap_in_system_reminder(ctx)
            engine.set_system_prompt(prompt)
        except Exception:
            log.exception("刷新系统提示词失败: cwd=%s", bundle.cwd)


async def _sync_mcp_runtime(bundles: list[RuntimeBundle]) -> None:
    """按当前配置对账 MCP 运行时（与终端 /plugin 共用实现）。"""
    from illusion.mcp.runtime_sync import sync_mcp_runtime

    await sync_mcp_runtime(bundles)


def _collect_resources(bundle: RuntimeBundle) -> dict[str, Any]:
    """收集右侧栏资源快照（skills/agents/plugins/rules/mcp_servers/hooks）。

    直接调用各注册表/管理器的结构化接口，废弃旧的命令文本正则解析
    （_parseSkillsResult / _parsePluginsResult / _parseRulesResult）。
    各条目携带 enabled 启停回显与来源，供设置页七大模块 Tab 完整展示
    （含禁用项），右栏按既有字段消费不受影响。技能/插件/规则与 MCP 条目
    另携带 ``path``（定义该条目的文件绝对路径），供右栏点击打开预览。

    Args:
        bundle: 运行时 bundle

    Returns:
        dict[str, Any]: {skills, agents, plugins, rules, mcp_servers, hooks} 结构化快照
    """
    settings = bundle.current_settings()
    plugins_list = []
    try:
        plugins_list = bundle.current_plugins()
    except Exception:
        log.exception("收集插件列表失败")

    # skills：全量发现（含禁用项，口径与 load_skill_registry 一致），
    # 同名按注册表语义去重——技能后者覆盖（项目/插件 > 用户 > 内置），
    # 命令首次命中（用户 > 项目 > 插件）；kind 区分真技能与插件斜杠命令
    skills: list[dict[str, Any]] = []
    slash_commands: list[dict[str, Any]] = []
    try:
        from illusion.config.enabled import resolve
        from illusion.skills.loader import get_skill_enabled_preferences, load_all_skill_definitions

        project_prefs, user_prefs = get_skill_enabled_preferences(bundle.cwd)
        # 插件按安装作用域归位：项目级插件资源写项目文件，用户级插件写用户配置
        plugin_scopes = {
            plugin.name: ("project" if plugin.scope == "project" else "user")
            for plugin in plugins_list
        }

        def storage_scope(definition: Any) -> str:
            if definition.source == "project":
                return "project"
            if definition.source == "plugin":
                owner = definition.name.split(":", 1)[0]
                return plugin_scopes.get(owner, "user")
            return "user"

        skill_rank: dict[str, dict[str, Any]] = {}
        command_first: dict[str, dict[str, Any]] = {}
        for definition in load_all_skill_definitions(bundle.cwd):
            entry = {
                "name": definition.name,
                "description": definition.description or "",
                "source": definition.source,
                "scope": storage_scope(definition),
                "kind": definition.kind,
                "enabled": resolve(definition.name, project_prefs, user_prefs),
                # 定义文件绝对路径（SKILL.md / 命令 md），供前端点击打开预览
                "path": (
                    str(definition.path).replace("\\", "/")
                    if definition.path else None
                ),
            }
            if definition.kind == "command":
                command_first.setdefault(definition.name.casefold(), entry)
            else:
                skill_rank[definition.name.casefold()] = entry
        # 顺序对齐注册表口径（按名称排序，kind 次序稳定）
        skills = sorted(
            [*command_first.values(), *skill_rank.values()],
            key=lambda entry: (entry["name"].casefold(), entry["kind"]),
        )
        slash_commands = slash_resource_entries(
            bundle, [entry for entry in skills if entry["enabled"]],
        )
    except Exception:
        log.exception("收集技能快照失败")

    # agents：内置 + 用户级 + 项目级（随 bundle.cwd）+ 插件的合并视图
    agents = []
    try:
        from illusion.config.enabled import resolve
        from illusion.coordinator.agent_definitions import (
            get_agent_enabled_preferences,
            get_all_agent_definitions,
        )
        project_prefs, user_prefs = get_agent_enabled_preferences(bundle.cwd)
        for agent in get_all_agent_definitions(cwd=bundle.cwd):
            agents.append({
                "name": agent.name,
                "description": agent.description or "",
                "source": agent.source,
                "color": agent.color,
                "model": agent.model,
                "enabled": resolve(agent.name, project_prefs, user_prefs),
            })
    except Exception:
        log.exception("收集代理快照失败")

    # plugins：从当前可见插件读取（复用 bundle.current_plugins）
    plugins = []
    try:
        for plugin in plugins_list:
            plugins.append({
                "name": plugin.name,
                "description": plugin.description,
                "scope": plugin.scope,
                "is_builtin_browser": plugin.is_builtin_browser,
                "enabled": plugin.enabled,
                "skill_count": len(plugin.skills),
                "command_count": len(plugin.commands),
                "agent_count": len(plugin.agents),
                "mcp_count": len(plugin.mcp_servers),
                # 插件清单绝对路径（plugin.json），供前端点击打开预览
                "path": (
                    str(plugin.manifest_path).replace("\\", "/")
                    if getattr(plugin, "manifest_path", None) else None
                ),
            })
    except Exception:
        log.exception("收集插件快照失败")

    # rules：项目规则目录全量读取，enabled 按统一 enabled_rules 映射回显（含禁用项）
    rules = []
    try:
        from illusion.config.enabled import resolve
        from illusion.permissions.loader import load_project_permissions
        from illusion.skills.loader import get_project_rules_dir
        project_permissions = load_project_permissions(bundle.cwd)
        rules_dir = get_project_rules_dir(bundle.cwd)
        if rules_dir.exists():
            for path in sorted(rules_dir.glob("*.md")):
                rules.append({
                    "name": path.stem,
                    "source": "project",
                    "enabled": resolve(path.stem, project_permissions.enabled_rules),
                    # 规则文件绝对路径，供前端点击打开预览
                    "path": str(path).replace("\\", "/"),
                })
    except Exception:
        log.exception("收集规则快照失败")

    return {
        "skills": skills,
        "slash_commands": slash_commands,
        "agents": agents,
        "plugins": plugins,
        "rules": rules,
        "mcp_servers": _collect_mcp_catalog(bundle, settings, plugins_list),
        "hooks": _collect_hook_catalog(bundle, settings, plugins_list),
    }


def _collect_mcp_catalog(
    bundle: RuntimeBundle, settings: Any, plugins_list: list[Any],
) -> list[dict[str, Any]]:
    """MCP 配置全量清单（含禁用项）并合并运行时连接状态。

    每项保留声明配置的来源文件 ``path``（settings.json / mcp.json / 插件
    清单），供前端点击在预览面板打开对应文件。
    """
    mcp_servers: list[dict[str, Any]] = []
    try:
        from illusion.mcp.config import collect_mcp_catalog

        statuses: dict[str, Any] = {}
        try:
            statuses = {
                server.name: server for server in bundle.mcp_manager.list_statuses()
            }
        except Exception:
            log.exception("收集 MCP 连接状态失败")
        for entry in collect_mcp_catalog(settings, plugins_list, bundle.cwd):
            status = statuses.get(entry["name"])
            enabled = entry["enabled"]
            # 配置禁用优先于实时连接状态：关闭后运行中的旧连接仍可能报
            # connected，快照必须按配置回显 disabled（右栏/设置页同步一致）
            state = "disabled" if not enabled else (status.state if status else "pending")
            mcp_servers.append({
                "name": entry["name"],
                "scope": entry["scope"],
                "type": entry["type"],
                "detail": entry["detail"],
                "enabled": enabled,
                "state": state,
                # 声明该服务器的配置文件绝对路径（统一 / 分隔）
                "path": (
                    str(entry.get("path")).replace("\\", "/")
                    if entry.get("path") else None
                ),
                "tool_count": (
                    len(status.tools)
                    if enabled and status and hasattr(status, "tools") and status.tools
                    else 0
                ),
            })
    except Exception:
        log.exception("收集 MCP 配置清单失败")
    return mcp_servers


def _collect_hook_catalog(
    bundle: RuntimeBundle, settings: Any, plugins_list: list[Any],
) -> list[dict[str, Any]]:
    """钩子声明全量清单（含内联/事件级禁用项），供设置页钩子 Tab 展示。"""
    try:
        from illusion.hooks.loader import collect_hook_catalog

        return collect_hook_catalog(settings, plugins_list, bundle.cwd)
    except Exception:
        log.exception("收集钩子清单失败")
        return []


# ---------------------------------------------------------------------------
# 右栏扩展纯函数辅助：文件树过滤 / Git 解析 / 文件预览
# （独立于 dispatcher，便于单元测试）
# ---------------------------------------------------------------------------

# 单层目录条目上限（超出截断，前端显示省略行）
_TREE_MAX_ENTRIES = 500
# 文件预览限制：文本 2MB / 8000 行（超限截断并标记，前端展示截断提示）
_PREVIEW_MAX_BYTES = 2 * 1024 * 1024
_PREVIEW_MAX_LINES = 8000
# 富文本二进制预览上限（图片/音视频/pdf/docx/pptx 的 base64 载荷字节数上限；
# 64MB——base64 后约 85MB，WS JSON 单帧可承载，前端解码耗时约 1~2 秒）
_BINARY_PREVIEW_MAX_BYTES = 64 * 1024 * 1024
# git 子进程超时（秒）
_GIT_TIMEOUT = 5.0

# 可渲染二进制类型的扩展名分类（kind 决定前端渲染器路由）
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".apng"}
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".mkv", ".ogv"}
_AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".weba"}
_PDF_EXTS = {".pdf"}
_DOCX_EXTS = {".docx"}
_PPTX_EXTS = {".pptx"}

# 图片扩展名 → MIME（其他二进制类型 mime 固定）
_IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".ico": "image/x-icon", ".avif": "image/avif", ".apng": "image/apng",
}
_VIDEO_MIME = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".m4v": "video/x-m4v", ".mkv": "video/x-matroska", ".ogv": "video/ogg",
}
_AUDIO_MIME = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".ogg": "audio/ogg", ".opus": "audio/opus", ".flac": "audio/flac",
    ".aac": "audio/aac", ".weba": "audio/webm",
}


def _classify_preview_kind(ext: str) -> tuple[str, str] | None:
    """按扩展名分类可渲染二进制预览类型

    Args:
        ext: 小写扩展名（含点）

    Returns:
        tuple[str, str] | None: (kind, mime)；不可渲染返回 None
    """
    if ext in _IMAGE_EXTS:
        return "image", _IMAGE_MIME.get(ext, "application/octet-stream")
    if ext in _VIDEO_EXTS:
        return "video", _VIDEO_MIME.get(ext, "video/mp4")
    if ext in _AUDIO_EXTS:
        return "audio", _AUDIO_MIME.get(ext, "audio/mpeg")
    if ext in _PDF_EXTS:
        return "pdf", "application/pdf"
    if ext in _DOCX_EXTS:
        return "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if ext in _PPTX_EXTS:
        return "pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    return None


def _resolve_within_root(root: str, rel: str) -> Path | None:
    """将相对路径解析到 root 内的绝对路径，越界/穿越返回 None。

    Args:
        root: 工作区根目录（绝对路径）
        rel: 工作区内相对路径（空串表示根；支持 / 或 \\ 分隔）

    Returns:
        Path | None: 解析后的绝对路径；超出 root 或解析失败返回 None
    """
    try:
        root_path = Path(root).resolve()
        target = (root_path / rel).resolve() if rel else root_path
        target.relative_to(root_path)
    except (OSError, ValueError):
        return None
    return target


def _list_dir_entries(directory: Path, root: str) -> tuple[list[dict[str, Any]], bool]:
    """列出目录一层的可见条目（目录优先，名称不区分大小写排序）。

    Args:
        directory: 目标目录（绝对路径）
        root: 工作区根目录（条目 path 字段以根为基准的相对路径，/ 分隔）

    Returns:
        tuple[list[dict[str, Any]], bool]: (条目列表, 是否因超过上限截断)；
        条目为 {name, path, kind: dir|file, size: 文件字节数}
    """
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        with os.scandir(directory) as it:
            for e in it:
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if not _tree_entry_visible(e.name, is_dir):
                    continue
                if len(entries) >= _TREE_MAX_ENTRIES:
                    truncated = True
                    break
                try:
                    rel = os.path.relpath(e.path, root).replace("\\", "/")
                except ValueError:
                    continue
                entry: dict[str, Any] = {"name": e.name, "path": rel, "kind": "dir" if is_dir else "file"}
                if not is_dir:
                    try:
                        entry["size"] = e.stat(follow_symlinks=False).st_size
                    except OSError:
                        entry["size"] = 0
                entries.append(entry)
    except OSError:
        return [], False
    entries.sort(key=lambda x: (x["kind"] != "dir", x["name"].lower()))
    return entries, truncated


def _run_git(cwd: str, *args: str, ok_codes: tuple[int, ...] = (0,)) -> str | None:
    """在工作区目录执行 git 子命令，成功返回 stdout，失败/超时返回 None。

    Args:
        cwd: 工作区目录
        *args: git 子命令参数
        ok_codes: 视为成功的退出码集合（如 --no-index 有差异时退出码为 1）

    Returns:
        str | None: stdout 原文（含换行）；退出码不在 ok_codes、git 缺失或超时返回 None
    """
    try:
        # 非零退出码（如无上游/空仓库）由调用方按返回值降级，无需抛异常
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode in ok_codes else None


# porcelain 状态字母 → 展示状态
_GIT_STATUS_MAP = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "R": "renamed",
    "C": "modified",
    "T": "modified",
    "U": "unmerged",
    "?": "untracked",
}


def _parse_git_porcelain(raw: str) -> list[dict[str, Any]]:
    """解析 ``git status --porcelain=v1 -z -uall`` 输出。

    -z 模式条目以 NUL 分隔（路径内空格/引号不转义）；R/C 条目
    后跟一条原始路径记录。XY 双字母：X=暂存区，Y=工作区。

    Args:
        raw: porcelain -z 原始输出

    Returns:
        list[dict[str, Any]]: [{path, status, staged, orig_path?, insertions, deletions}]
    """
    files: list[dict[str, Any]] = []
    fields = [f for f in raw.split("\0") if f]
    i = 0
    while i < len(fields):
        field = fields[i]
        i += 1
        if len(field) < 4:
            continue
        xy, path = field[:2], field[3:]
        orig: str | None = None
        if xy[0] in ("R", "C") and i < len(fields):
            orig = fields[i]
            i += 1
        x, y = xy[0], xy[1]
        letter = x if x not in (" ", "?", "!") else y
        files.append({
            "path": path,
            "status": _GIT_STATUS_MAP.get(letter, "modified"),
            "staged": x not in (" ", "?", "!"),
            "orig_path": orig,
            "insertions": None,
            "deletions": None,
        })
    return files


def _parse_git_numstat(raw: str) -> dict[str, tuple[int | None, int | None]]:
    """解析 ``git diff --numstat -z`` 输出为 路径 → (增行, 删行) 映射。

    二进制文件的增删为 "-"（映射为 None）；重命名条目附带的原始路径
    记录无制表符分隔结构，自然跳过。

    Args:
        raw: numstat -z 原始输出

    Returns:
        dict[str, tuple[int | None, int | None]]: 路径 → (insertions, deletions)
    """
    result: dict[str, tuple[int | None, int | None]] = {}
    for field in raw.split("\0"):
        if not field:
            continue
        parts = field.split("\t")
        if len(parts) != 3:
            continue
        added_s, deleted_s, path = parts
        result[path] = (
            int(added_s) if added_s.isdigit() else None,
            int(deleted_s) if deleted_s.isdigit() else None,
        )
    return result


def _git_status_snapshot(cwd: str) -> dict[str, Any]:
    """采集工作区 Git 状态快照（分支/上游/领先落后/变更文件）。

    所有 git 调用失败安全降级：非仓库返回 {"is_repo": False}；
    无上游/空仓库/分离 HEAD 等缺省字段为 None。

    Args:
        cwd: 工作区目录

    Returns:
        dict[str, Any]: {is_repo, branch?, upstream?, ahead?, behind?, files?}
    """
    inside = _run_git(cwd, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.strip() != "true":
        return {"is_repo": False}

    branch = (_run_git(cwd, "branch", "--show-current") or "").strip()
    if not branch:
        head = _run_git(cwd, "rev-parse", "--short", "HEAD")
        if head:
            branch = f"({head.strip()})"  # 分离 HEAD，展示短提交号

    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None
    up = _run_git(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if up and up.strip():
        upstream = up.strip()
        counts = _run_git(cwd, "rev-list", "--left-right", "--count", f"{upstream}...HEAD")
        if counts:
            parts = counts.split()
            if len(parts) == 2:
                try:
                    behind, ahead = int(parts[0]), int(parts[1])
                except ValueError:
                    pass

    files = _parse_git_porcelain(_run_git(cwd, "status", "--porcelain=v1", "-z", "-uall") or "")
    stats = _parse_git_numstat(_run_git(cwd, "diff", "--numstat", "-z", "--relative", "HEAD") or "")
    for f in files:
        stat = stats.get(f["path"])
        if stat is not None:
            f["insertions"], f["deletions"] = stat
    files.sort(key=lambda f: f["path"].lower())

    return {
        "is_repo": True,
        "branch": branch or None,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "files": files,
    }


def _collect_agent_tasks(messages: list[Any]) -> list[dict[str, Any]]:
    """从会话 transcript 收集智能体与后台任务。

    agent 工具调用返回启动回执后立即生成运行中条目；task-notification
    到达后按 task-id 更新状态与摘要。task-id 前缀是类型权威（a/r/t 为
    智能体，b 为后台命令任务）。

    Args:
        messages: 会话引擎消息列表（engine.messages）

    Returns:
        list[dict[str, Any]]: 任务条目，最近的在最前
    """
    from illusion.engine.messages import TextBlock, ToolResultBlock, ToolUseBlock
    from illusion.swarm.agent_executor import agent_type_display
    from illusion.tasks.types import TASK_NOTIFICATION_RE

    def _is_agent_id(task_id: str, task_name: str) -> bool:
        prefix = task_id[:1].lower()
        if prefix in ("a", "r", "t"):
            return True
        if prefix == "b":
            return False
        return "agent" in task_name.lower()

    results_by_tool: dict[str, ToolResultBlock] = {}
    for msg in messages:
        if msg.role != "user":
            continue
        for block in msg.content:
            if isinstance(block, ToolResultBlock):
                results_by_tool[block.tool_use_id] = block

    items_by_id: dict[str, dict[str, Any]] = {}
    launch_by_agent: dict[str, str] = {}
    order = 0

    for msg in messages:
        if msg.role != "assistant":
            continue
        for block in msg.content:
            if not isinstance(block, ToolUseBlock) or block.name != "agent":
                continue
            inputs = block.input if isinstance(block.input, dict) else {}
            title = str(
                inputs.get("description") or inputs.get("name") or inputs.get("subagent_type") or "agent"
            )
            result = results_by_tool.get(block.id)
            text = result.text_content if result else ""
            match = re.search(r"(?:agent_id|task_id)=([A-Za-z0-9_-]+)", text)
            order += 1
            if match:
                agent_id = match.group(1)
                launch_by_agent[agent_id] = block.id
                items_by_id[agent_id] = {
                    "id": agent_id,
                    "tool_use_id": block.id,
                    "title": title,
                    "type": "agent",
                    "status": "running",
                    "summary": " ".join(text.split())[:160],
                    "execution": "background",
                    "termination_reason": None,
                    "_order": order,
                }
            elif result is not None:
                interrupted = text.strip() in {"Tool agent interrupted", "Agent was interrupted"}
                items_by_id[block.id] = {
                    "id": block.id,
                    "tool_use_id": block.id,
                    "title": title,
                    "type": "agent",
                    "status": "interrupted" if interrupted else ("failed" if result.is_error else "completed"),
                    "summary": " ".join(text.split())[:160],
                    "execution": "background",
                    "termination_reason": "cancelled" if interrupted else None,
                    "_order": order,
                }

    for msg in messages:
        if msg.role != "user":
            continue
        for block in msg.content:
            if not isinstance(block, TextBlock):
                continue
            for match in TASK_NOTIFICATION_RE.finditer(block.text):
                task_id = match.group("task_id").strip()
                task_name = (match.group("task_name") or "").strip()
                if " · " in task_name:
                    name_part, _, type_part = task_name.rpartition(" · ")
                    task_name = f"{name_part} · {agent_type_display(type_part)}"
                is_agent = _is_agent_id(task_id, task_name)
                item = items_by_id.get(task_id) if is_agent else None
                if item is None:
                    order += 1
                    item = {
                        "id": task_id,
                        "title": task_name or task_id,
                        "type": "agent" if is_agent else "task",
                        "_order": order,
                    }
                    items_by_id[task_id] = item
                elif task_name:
                    item["title"] = task_name
                item.update({
                    "status": match.group("status").strip(),
                    "summary": " ".join((match.group("result") or match.group("summary") or "").split())[:160],
                    "execution": "background",
                    "termination_reason": match.group("termination_reason"),
                })
                if is_agent:
                    item["tool_use_id"] = item.get("tool_use_id") or launch_by_agent.get(task_id)
                else:
                    item["type"] = "task"

    ordered = sorted(items_by_id.values(), key=lambda entry: entry["_order"], reverse=True)
    for entry in ordered:
        entry.pop("_order", None)
    return ordered


# 任务输出尾部截断上限（与任务管理器 task_output_report 默认值一致，按字节）
_TASK_OUTPUT_MAX_BYTES = 12000
# 任务完成通知里 <result> 的截断上限（runtime._on_task_complete 按字符截断）
_TASK_NOTIFICATION_MAX_CHARS = 12000


def _read_task_log_tail(task_id: str) -> tuple[str, bool]:
    """读取任务日志尾部（只 seek 尾部，不整文件加载）。

    Args:
        task_id: 任务 ID（非法格式拒绝拼接路径）

    Returns:
        tuple[str, bool]: (日志尾部文本, 是否被截断)
    """
    from illusion.config.paths import get_tasks_dir
    from illusion.tasks.types import is_valid_task_id

    if not is_valid_task_id(task_id):
        return "", False
    tasks_dir = get_tasks_dir().resolve()
    log_file = tasks_dir / f"{task_id}.log"
    try:
        # 双重保险：解析后仍须落在 tasks 目录内（防御符号链接/异常文件名）
        if log_file.resolve().parent != tasks_dir:
            return "", False
        size = log_file.stat().st_size
        with log_file.open("rb") as handle:
            handle.seek(max(0, size - _TASK_OUTPUT_MAX_BYTES))
            data = handle.read(_TASK_OUTPUT_MAX_BYTES).decode("utf-8", errors="ignore")
        return data, size > _TASK_OUTPUT_MAX_BYTES
    except OSError:
        return "", False


def _collect_background_shell_commands(messages: list[Any]) -> dict[str, str]:
    """后台 shell 任务 ID → 启动命令（历史任务无内存记录时回填命令展示）。

    bash/powershell 的后台启动回执文本带 ``task_id=bXXXXXX``：先把工具调用 ID
    与 command 参数配对，再在对应 tool_result 中解析任务 ID。只收录
    ``run_in_background`` 且回执明确为后台启动的调用，避免把前台命令输出里
    偶然出现的 ``task_id=`` 文本误当启动命令。数据全部来自当前会话 transcript。

    Args:
        messages: 会话引擎消息列表（engine.messages）

    Returns:
        dict[str, str]: task_id → 启动命令
    """
    from illusion.engine.messages import ToolResultBlock

    pending: dict[str, str] = {}
    commands: dict[str, str] = {}
    for msg in messages:
        role = getattr(msg, "role", None)
        if role == "assistant":
            for block in getattr(msg, "tool_uses", []) or []:
                if block.name not in ("bash", "powershell"):
                    continue
                inputs = block.input or {}
                if inputs.get("run_in_background") is not True:
                    continue
                command = inputs.get("command")
                if isinstance(command, str) and command.strip():
                    pending[block.id] = command
        elif role == "user":
            for block in getattr(msg, "content", []) or []:
                if not isinstance(block, ToolResultBlock):
                    continue
                command = pending.pop(block.tool_use_id, None)
                if not command:
                    continue
                text = block.text_content or ""
                if "launched in background" not in text.lower():
                    continue
                match = re.search(r"task_id=([A-Za-z0-9_]+)", text)
                if match:
                    commands[match.group(1)] = command
    return commands


def _find_task_notification(messages: list[Any], task_id: str) -> Any | None:
    """从 transcript 取指定任务最近一条 task-notification 的匹配结果。"""
    from illusion.engine.messages import TextBlock
    from illusion.tasks.types import TASK_NOTIFICATION_RE

    for msg in reversed(messages):
        if getattr(msg, "role", None) != "user":
            continue
        for block in getattr(msg, "content", []) or []:
            if not isinstance(block, TextBlock):
                continue
            matches = [
                match for match in TASK_NOTIFICATION_RE.finditer(block.text)
                if match.group("task_id").strip() == task_id
            ]
            if matches:
                return matches[-1]
    return None


def _build_task_output_payload(session: Any, task_id: str) -> dict[str, Any] | None:
    """组装右栏任务详情载荷（内存任务优先，历史任务回退 transcript/日志）。

    Args:
        session: 目标会话运行时（仅允许读取其名下任务）
        task_id: 任务 ID（b=后台 shell；a/r/t=后台智能体）

    Returns:
        dict[str, Any] | None: 任务详情载荷；任务不属于该会话或不存在时 None
    """
    from illusion.tasks.manager import get_task_manager

    manager = get_task_manager()
    task = manager.get_task(task_id)
    if task is not None:
        # 任务存在但不属于当前会话：直接视为不存在，绝不回退 transcript/日志
        # （否则伪造通知 + 空 <result> 可跨会话读取任务日志）
        if task.metadata.get("owner_session_id") != session.session_id:
            return None
        report = manager.task_output_report(task_id)
        return {
            "task_id": task.id,
            "title": task.metadata.get("name") or task.description or task.id,
            "task_type": task.type,
            "status": task.status,
            "running": report["running"],
            "command": report["command"],
            "exit_code": report["exit_code"],
            "termination_reason": report["termination_reason"],
            "termination_detail": report["termination_detail"],
            "output": report["output"],
            "truncated": report["truncated"],
            "source": "live",
        }

    items = {str(item["id"]): item for item in _collect_agent_tasks(session.engine.messages)}
    item = items.get(task_id)
    if item is None:
        return None
    notification = _find_task_notification(session.engine.messages, task_id)
    status = str(item.get("status") or "")
    termination_reason = item.get("termination_reason")
    output = ""
    if notification is not None:
        status = notification.group("status").strip() or status
        termination_reason = (notification.group("termination_reason") or "").strip() or termination_reason
        output = (notification.group("result") or "").strip()

    # 截断判定：shell 通知 <result> 在 runtime 侧已按字符截断，日志文件按字节
    # 截断；任一来源表明"只拿到尾部"即如实标记。agent 结果未经过截断，不套用。
    is_shell = task_id[:1] == "b"
    log_tail, log_truncated = _read_task_log_tail(task_id)
    truncated = log_truncated or (is_shell and len(output) >= _TASK_NOTIFICATION_MAX_CHARS)
    if not output:
        output = log_tail
    return {
        "task_id": task_id,
        "title": str(item.get("title") or task_id),
        "task_type": "local_bash" if is_shell else "agent",
        "status": status,
        "running": False,
        "command": _collect_background_shell_commands(session.engine.messages).get(task_id),
        "exit_code": None,
        "termination_reason": termination_reason,
        "termination_detail": None,
        # 空输出交给前端 i18n 渲染「暂无输出」，不在协议里塞英文占位
        "output": output,
        "truncated": truncated,
        "source": "history",
    }


# 会话内直接修改文件的工具（输入含 file_path/path 字段，路径可界定）
_SESSION_FILE_TOOLS = ("edit_file", "write_file")


def _collect_session_files(
    messages: list[Any], cwd: str
) -> list[dict[str, Any]]:
    """从会话转录收集变更工具修改过的文件列表（会话文件区块数据源）。

    遍历 assistant 消息中的 edit_file/write_file 工具调用，提取目标路径
    并解析为绝对路径（相对 cwd 或绝对均可），按首次出现顺序去重。
    只会收录"调用成功"的文件：对应该次调用的 ToolResultBlock 若标记
    失败（is_error=True）则跳过，避免把报错路径误当已修改文件。
    该列表独立于 Git 与工作区边界：可包含工作区之外、不被 Git 追踪、
    无 Git 环境下的文件（均可直接预览）。

    Args:
        messages: 会话引擎消息列表（engine.messages）
        cwd: 工作区目录（相对路径解析基准）

    Returns:
        list[dict[str, Any]]: [{path, display, tool}]
        path 与 display 均为绝对路径（/ 分隔；读取与安全校验键，
        展示统一绝对路径样式）
    """
    from illusion.config.paths import resolve_relative_path
    from illusion.engine.messages import ToolResultBlock, ToolUseBlock

    # 失败的工具调用 id 集：user 消息里对应调用返回 is_error=True
    failed_use_ids: set[str] = set()
    for msg in messages:
        if getattr(msg, "role", None) != "user":
            continue
        for block in getattr(msg, "content", []):
            if isinstance(block, ToolResultBlock) and block.is_error and block.tool_use_id:
                failed_use_ids.add(block.tool_use_id)

    seen: set[str] = set()
    root = Path(cwd).resolve()
    result: list[dict[str, Any]] = []
    for msg in messages:
        if getattr(msg, "role", None) != "assistant":
            continue
        for block in getattr(msg, "content", []):
            if not isinstance(block, ToolUseBlock) or block.name not in _SESSION_FILE_TOOLS:
                continue
            if block.id in failed_use_ids:
                continue
            inputs = block.input if isinstance(block.input, dict) else {}
            raw = inputs.get("file_path") or inputs.get("path")
            if not raw or not isinstance(raw, str) or not raw.strip():
                continue
            try:
                abs_path = str(resolve_relative_path(root, raw.strip()))
            except (ValueError, OSError):
                continue
            if abs_path in seen:
                continue
            seen.add(abs_path)
            # 展示统一绝对路径（/ 分隔），与单轮变更条样式一致
            result.append({
                "path": abs_path,
                "display": Path(abs_path).as_posix(),
                "tool": block.name,
            })
    return result


def _read_session_file_payload(path: str) -> dict[str, Any]:
    """读取会话内修改文件生成预览载荷（复用 _read_file_payload 限制）。

    文件不存在（被用户手动删除或工具在会话中删除）时返回结构化错误码
    ``file_deleted``，交由前端 i18n 本地化展示，避免裸 OSError 英文串；
    其余读取失败沿用 _read_file_payload 的错误载荷。

    Args:
        path: 文件绝对路径（已经过会话修改记录校验）

    Returns:
        dict[str, Any]: 与 _read_file_payload 相同的预览载荷结构
    """
    target = Path(path)
    if not target.exists():
        return {"path": path, "error": "file_deleted"}
    return _read_file_payload(target, path)


def _cap_preview_text(text: str) -> tuple[str, bool]:
    """按预览上限截断文本（字节 + 行数），返回 (文本, 是否截断)。"""
    truncated = False
    data = text.encode("utf-8", errors="replace")
    if len(data) > _PREVIEW_MAX_BYTES:
        text = data[:_PREVIEW_MAX_BYTES].decode("utf-8", errors="replace")
        truncated = True
    lines = text.split("\n")
    if len(lines) > _PREVIEW_MAX_LINES:
        text = "\n".join(lines[:_PREVIEW_MAX_LINES])
        truncated = True
    return text, truncated


def _git_file_diff(cwd: str, rel: str) -> dict[str, Any]:
    """获取单个文件相对 HEAD 的局部 diff（少量上下文的 hunk 结构）。

    -U3 让每个 hunk 只带极少量上下文，前端据此只展示局部增减，并在
    hunk 头标注新旧文件起点行号，删除行/新增行各自对应正确的行号；未跟踪/
    新文件用 --no-index 合成全新增 diff。
    判定顺序：
    1. ``git diff HEAD -- <path>`` 非空 → 直接返回（暂存 + 工作区合并差异）；
    2. diff HEAD 成功但为空：文件被跟踪（ls-files 可匹配）且无变更 → 空 diff；
       未被跟踪则继续（diff HEAD 不含 untracked 文件）；
    3. 未跟踪/新文件/空仓库（无 HEAD，diff 失败）→ ``--no-index`` 合成全新增 diff。

    Args:
        cwd: 工作区目录
        rel: 工作区内相对路径（/ 分隔；文件可能已被删除）

    Returns:
        dict[str, Any]: {path, kind: diff, content, truncated} 或 {path, kind, error}
    """
    # git 不可用 / 非仓库：--no-index 无需仓库也能成功，需前置判定
    inside = _run_git(cwd, "rev-parse", "--is-inside-work-tree")
    if inside is None or inside.strip() != "true":
        return {"path": rel, "kind": "diff", "error": "无法获取 diff（非 Git 仓库或 git 不可用）"}
    tracked = _run_git(cwd, "diff", "-U3", "HEAD", "--", rel)
    if tracked is not None and tracked.strip():
        content, truncated = _cap_preview_text(tracked)
        return {"path": rel, "kind": "diff", "content": content, "truncated": truncated}
    if tracked is not None:
        # diff HEAD 为空：被跟踪且无变更（untracked 不会出现在 diff HEAD 中，需判别）
        matched = _run_git(cwd, "ls-files", "--error-unmatch", "--", rel)
        if matched is not None:
            return {"path": rel, "kind": "diff", "content": "", "truncated": False}
    # 未跟踪 / 新文件 / 空仓库：--no-index 与空设备比较合成全新增 diff
    synth = _run_git(cwd, "diff", "--no-index", "-U3", "--", os.devnull, rel, ok_codes=(0, 1))
    if synth is not None and synth.strip():
        # 头部的 a/<devnull> 规整为 a/dev/null，b/ 侧保持相对路径
        devnull_side = f"a/{os.devnull}"
        if devnull_side in synth:
            synth = synth.replace(devnull_side, "a/dev/null")
        content, truncated = _cap_preview_text(synth)
        return {"path": rel, "kind": "diff", "content": content, "truncated": truncated}
    if synth is not None:
        return {"path": rel, "kind": "diff", "content": "", "truncated": False}
    return {"path": rel, "kind": "diff", "error": "无法获取 diff"}


def _read_file_payload(target: Path, rel: str) -> dict[str, Any]:
    """读取文件生成预览载荷（类型分类 + 二进制嗅探 + 大小/行数截断）。

    三类载荷：
    - 可渲染二进制（图片/音视频/pdf/docx/pptx）：{path, kind, binary, size,
      truncated, data_b64, mime}——前端按 kind 路由到对应富文本渲染器；
      超出 _BINARY_PREVIEW_MAX_BYTES 时不读内容，仅返回 kind + size（前端
      提示"文件过大"）
    - 文本：{path, binary: False, size, truncated, content}（超 512KB /
      4000 行截断）；markdown/svg 额外携带 kind 供前端做渲染/源码双视图
    - 不可渲染二进制：{path, binary: True, size, content: ""}（前端仅提示）

    Args:
        target: 文件绝对路径（已经过工作区边界校验）
        rel: 工作区内相对路径（回显给前端）

    Returns:
        dict[str, Any]: 见上述三类载荷说明，读取失败返回 {path, error}
    """
    ext = target.suffix.lower()
    # 扩展名分类优先于 NUL 嗅探：PDF/OOXML 等格式的头部可能是纯 ASCII
    # （如最小 PDF 无 NUL 字节），按扩展名即可确定渲染类型，直接走
    # base64 载荷路径；未分类类型再靠 NUL 嗅探判二进制
    classified = _classify_preview_kind(ext)
    try:
        size = target.stat().st_size
        with open(target, "rb") as fh:
            if classified is None and b"\0" in fh.read(8192):
                # 不可渲染二进制：仅提示
                return {"path": rel, "binary": True, "size": size, "truncated": False, "content": ""}
            fh.seek(0)
            if classified is not None:
                kind, mime = classified
                if size > _BINARY_PREVIEW_MAX_BYTES:
                    return {
                        "path": rel, "kind": kind, "binary": True, "size": size,
                        "truncated": False, "content": "",
                        "error": "preview_too_large",
                    }
                data = fh.read()
                return {
                    "path": rel, "kind": kind, "binary": True, "size": size,
                    "truncated": False, "content": "",
                    "data_b64": base64.b64encode(data).decode("ascii"),
                    "mime": mime,
                }
            data = fh.read(_PREVIEW_MAX_BYTES + 1)
    except OSError as exc:
        return {"path": rel, "error": str(exc)}
    truncated = len(data) > _PREVIEW_MAX_BYTES
    if truncated:
        data = data[:_PREVIEW_MAX_BYTES]
    text = data.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if len(lines) > _PREVIEW_MAX_LINES:
        lines = lines[:_PREVIEW_MAX_LINES]
        truncated = True
    payload: dict[str, Any] = {
        "path": rel,
        "binary": False,
        "size": size,
        "truncated": truncated,
        "content": "\n".join(lines),
    }
    # markdown / svg 支持渲染/源码双视图：标记 kind 供前端切换默认视图
    if ext in (".md", ".mdx"):
        payload["kind"] = "markdown"
    elif ext == ".svg":
        payload["kind"] = "svg"
    return payload


async def _run_command_via_registry(line: str, bundle: RuntimeBundle) -> CommandResult | None:
    """通过 CommandRegistry 执行命令并返回结果（不经过 handle_line）。

    B 通道（web_query）的执行型/查询型指令复用此函数，避免触发
    transcript_item/hook reload 等 terminal 副作用。

    Args:
        line: 完整命令行（如 "/compact"）
        bundle: 运行时 bundle

    Returns:
        CommandResult | None: 命令结果，None 表示命令未识别或已通过其他机制处理
    """
    registry = create_default_command_registry()
    parsed = registry.lookup(line)
    if parsed is None:
        return None
    command, args = parsed
    context = CommandContext(
        engine=bundle.engine,
        hooks_summary=bundle.hook_summary(),
        mcp_summary=bundle.mcp_summary(),
        plugin_summary=bundle.plugin_summary(),
        cwd=bundle.cwd,
        tool_registry=bundle.tool_registry,
        app_state=bundle.app_state,
        session_id=bundle.session_id,
    )
    return await command.handler(args, context)


__all__ = ["WebApiDispatcher"]
