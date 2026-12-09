"""
父运行时内的子代理会话管理
==========================

本模块为进程内子代理提供独立于单轮执行体的会话层：稳定任务 ID、
名称、对话历史、待处理追问队列与隔离工作树状态均挂在父引擎上，
agent 执行结束后仍可经 send_message 恢复历史续聊。

设计要点：
    - 历史即执行器的 conversation 列表：压缩后由 final_messages 原子
      写回，续聊自动携带压缩后的真实上下文，无需摘要重放
    - 单个 agent 任意时刻至多一个执行代次；追问先入队，完成边界由
      finish_generation 同步衔接下一代，停止操作不会催生新执行
    - 执行代次以 execution 任务对象自校验，旧代次的 done 回调无法
      影响新一轮（配合 manager 的 generation 计数双保险）
    - 工作树每轮结束照常回收/保留；续聊时保留产出经所有权校验重新
      占用，干净回收则按原基准 commit 重建
    - 会话仅存于父运行时内存，engine.aclose 统一取消并等待资源收尾

主要组件：
    - AgentSession: 单个子代理的会话记录
    - AgentSessionManager: 父引擎持有的会话管理器
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from illusion.engine.messages import ConversationMessage
from illusion.swarm.agent_executor import (
    AgentExecutionContext,
    AgentResult,
    AgentSpawnConfig,
    TaskNotification,
    agent_type_display,
    format_task_notification,
)
from illusion.swarm.worktree import WorktreeInfo, WorktreeManager
from illusion.tasks.manager import BackgroundTaskManager, get_task_manager
from illusion.tasks.types import TaskRecord, TaskTerminationReason, task_status_text
from illusion.tools.base import ProgressCallback
from illusion.utils.file_state_cache import FileStateCache

if TYPE_CHECKING:
    from illusion.engine.query_engine import QueryEngine

logger = logging.getLogger(__name__)


@dataclass
class AgentSession:
    """单个子代理的会话记录：历史、追问与隔离资源归属。

    Attributes:
        record: 任务管理器中的任务记录（稳定 ID 与展示状态）
        config: 原派发配置；工作树重建时 cwd/worktree 会随轮次更新
        owner: 父会话 ID，消息路由与续聊不得跨会话
        manager: 任务管理器引用，用于落定终态与完成通知
        messages: 对话历史；与执行器的 conversation 参数为同一对象
        pending: 运行中收到的待处理追问，按到达顺序串行执行
        execution: 当前执行代次的 asyncio 任务；None 表示空闲
        settlement: 等待资源收尾回调的结算任务；仅 finalizer 未完成时存在
        worktree: 隔离工作树元数据；None 表示未使用隔离
        worktree_acquired: 本轮是否已重新获取工作树占用
        cleanup: 本轮工作树收尾任务；每轮至多启动一次
    """

    record: TaskRecord
    config: AgentSpawnConfig
    owner: str
    manager: BackgroundTaskManager
    messages: list[ConversationMessage] = field(default_factory=list)
    pending: deque[str] = field(default_factory=deque)
    execution: asyncio.Task[None] | None = None
    settlement: asyncio.Task[None] | None = None
    worktree: WorktreeInfo | None = None
    worktree_acquired: bool = False
    cleanup: asyncio.Task[str] | None = None

    async def prepare(self) -> None:
        """为本轮执行准备隔离目录。

        工作树目录或所有权记录仍在时校验并重新占用；两者均已回收则按
        保存的原基准 commit 重建（主仓库 HEAD 可能已前进，不能沿用）。
        非隔离场景仅校验工作目录存在。

        Raises:
            ValueError: 工作树身份校验失败或工作目录不存在。
        """
        info = self.worktree
        if info is not None and not self.worktree_acquired:
            manager = WorktreeManager(info.path.parent)
            record_path = info.path.parent / f"{info.path.name}.json"
            if not info.path.exists() and record_path.exists():
                # 目录已消失仅剩陈旧记录（清理中途失败）：删除后按原基准重建，
                # 不让 verify 对缺失目录的失败阻断整轮续聊。
                await asyncio.to_thread(record_path.unlink)
            if info.path.exists() or record_path.exists():
                await manager.restore_worktree(info)
            else:
                info = await manager.create_worktree(
                    info.original_path, info.slug, branch=info.branch, agent_id=info.agent_id,
                    owner_id=info.owner_id, base_commit=info.base_commit,
                )
                self.worktree = info
            self.worktree_acquired = True
            self.config = replace(self.config, cwd=str(info.path), worktree=info.to_dict())
        if not Path(self.config.cwd).is_dir():
            raise ValueError(f"Agent working directory not found: {self.config.cwd}")

    async def finish_worktree(self) -> str:
        """收尾本轮工作树，返回保留说明（无则空串）。

        干净且无新增提交时直接回收；有产出则保留。每轮仅启动一次收尾，
        等待者被取消不打断实际清理。

        Returns:
            str: 工作树保留说明；回收成功为空串。
        """
        if self.worktree is None or not self.worktree_acquired:
            return ""
        if self.cleanup is None:
            self.cleanup = asyncio.create_task(WorktreeManager(self.worktree.path.parent).finish_worktree(self.worktree))
        note = await asyncio.shield(self.cleanup)
        self.worktree_acquired = False
        return note


class AgentSessionManager:
    """父引擎持有的子代理会话管理器。

    会话经 engine.agent_sessions 惰性创建，engine.aclose 时统一取消执行体、
    等待资源收尾并释放全部历史。所有派发与续聊路由均限定在父会话内，
    父会话切换后拒绝新派发与续聊，防止历史被非归属会话读写。
    """

    def __init__(self, engine: QueryEngine) -> None:
        """绑定父引擎；会话按需注册到全局任务管理器。

        Args:
            engine: 父查询引擎，提供 tracker 与当前权限/工具池快照。
        """
        self._engine = engine
        self._sessions: dict[str, AgentSession] = {}
        self._closed = False

    def matching(self, owner: str, target: str) -> list[AgentSession]:
        """在指定父会话内按精确 ID、派发名称或通知展示名匹配会话。

        Args:
            owner: 父会话 ID。
            target: 稳定任务 ID、派发时指定的名称，或完成通知展示的
                description 名（metadata.name）。

        Returns:
            list[AgentSession]: 全部匹配会话；多于一个时调用方应要求改用 ID。
        """
        return [session for session in self._sessions.values()
                if session.owner == owner and target in (
                    session.record.id, session.config.name, session.record.metadata.get("name"))]

    def create(self, config: AgentSpawnConfig, description: str, owner: str,
               worktree: WorktreeInfo | None, source_tool_id: str | None) -> AgentSession:
        """登记新会话并取得稳定 ID。

        先建立可寻址身份再调度执行，消除"启动回执已返回但名称尚不可
        寻址"的窗口。

        Args:
            config: 派发配置（模型覆盖已在工具层校验）。
            description: 任务描述，同时作为默认展示名。
            owner: 父会话 ID；父会话不活跃时拒绝派发。
            worktree: 已创建的隔离工作树；None 表示未隔离。
            source_tool_id: 发起本次派发的工具调用 ID。

        Returns:
            AgentSession: 新建会话。

        Raises:
            ValueError: 管理器已关闭或父会话不活跃。
        """
        if self._closed:
            raise ValueError("The parent agent runtime is closed")
        if self._engine.session_id and self._engine.session_id != owner:
            raise ValueError("The owning session is not active; switch back before spawning this agent")
        manager = get_task_manager()
        record = manager.register_in_process_agent_task(description=description, cwd=config.cwd, prompt=config.prompt)
        record.metadata.update(
            name=description or config.name, agent_name=config.name,
            subagent_type=config.agent_definition.name if config.agent_definition is not None else "general-purpose",
            owner_session_id=owner,
        )
        if source_tool_id:
            record.metadata["source_tool_use_id"] = source_tool_id
        session = AgentSession(record, config, owner, manager, worktree=worktree, worktree_acquired=worktree is not None)
        self._sessions[record.id] = session
        return session

    def send(self, session: AgentSession, message: str) -> None:
        """投递追问：运行中入队，空闲则恢复历史后台执行。

        Args:
            session: 目标会话。
            message: 追问文本。

        Raises:
            ValueError: 管理器已关闭、父会话不活跃，或 agent 已 failed/killed
                不允许静默复活。
        """
        if self._closed:
            raise ValueError("The parent agent runtime is closed")
        if self._engine.session_id and self._engine.session_id != session.owner:
            raise ValueError("The owning session is not active; switch back before resuming this agent")
        if session.record.status in {"failed", "killed"}:
            raise ValueError(f"Agent {session.record.id} cannot resume after {session.record.status}. Start a new agent.")
        if session.execution is not None:
            session.pending.append(message)
        else:
            self.start(session, message, background=True)

    def start(self, session: AgentSession, prompt: str, *, background: bool,
              on_progress: ProgressCallback | None = None) -> tuple[asyncio.Task[None], asyncio.Future[AgentResult]]:
        """启动一轮执行，重新登记状态、完成通知与工作树收尾。

        每轮重取父引擎当前的权限策略与工具池（会话级放行不迁移，显式
        deny 延续），不复用旧检查器；执行器经 conversation 参数就地维护
        会话历史，压缩后的 final_messages 即下一轮的起点。

        续轮（send_message 恢复的历史对话）同样上报过程：右栏执行详情以
        发起派发的工具调用 ID 归档过程，续轮开始时先写入一条 user_message
        事件（追问作为独立可见轮次），后续思考/工具/回复归属该轮。

        Args:
            session: 目标会话。
            prompt: 本轮提示词（首次为原派发 prompt，续聊为追问）。
            background: 后台模式注册 tracker 通知并刷新活动；前台由调用方等待。
            on_progress: 前台进度回调，透传给执行器。

        Returns:
            tuple: (执行任务, 结果 Future)。前台调用方等待两者；后台仅由
                内部完成回调消费。

        Raises:
            ValueError: 管理器已关闭或该会话已有执行代次在运行。
        """
        if self._closed:
            raise ValueError("The parent agent runtime is closed")
        if session.execution is not None:
            raise ValueError(f"Agent {session.record.id} is already running")
        record = session.record
        record.status = "running"
        record.started_at = time.time()
        record.prompt = prompt
        record.ended_at = None
        record.return_code = None
        record.termination_reason = None
        record.termination_detail = None
        record.completion_notified = False
        record.completion_handled_by_callback = False
        record.result = None
        session.cleanup = None
        # 续轮判定：首轮会话历史为空，之后每一轮都是追问续轮
        is_followup = bool(session.messages)
        source_tool_id = str(record.metadata.get("source_tool_use_id") or "")
        sink = getattr(self._engine, "progress_sink", None)

        async def report_progress(message: str, progress_type: str = "status") -> None:
            """上报本轮过程：优先调用方回调，其次引擎级 sink（侧车 + 宿主实时推送）。

            续轮没有前台回调：过程统一走 sink，与发起派发的工具调用共用同一份
            执行过程侧车，右栏因此能持续看到追问后的思考与工具。
            """
            if on_progress is not None:
                await on_progress(message, progress_type)
            elif sink is not None and source_tool_id:
                await sink(source_tool_id, message, progress_type)

        tracker = self._engine._bg_agent_tracker
        if background:
            tracker.register(record.id)
        outcome: asyncio.Future[AgentResult] = asyncio.get_running_loop().create_future()

        def on_complete(task: TaskRecord) -> None:
            """后台完成回调：把本轮结果包装为 task-notification 注入 tracker。

            killed 走延迟通知（停止时由 drain_deferred 投递），其余直接
            唤醒主循环消费；usage 取自本轮 outcome（尚未落定时省略）。
            """
            if not background:
                return
            result = outcome.result() if outcome.done() and not outcome.cancelled() else None
            text = task.result or ""
            if task.status != "completed":
                text = f"{task_status_text(task)}\n\n{text}".rstrip()
            task_name = f"{record.metadata['name']} · {agent_type_display(record.metadata['subagent_type'])}"
            notification = format_task_notification(TaskNotification(
                task_id=task.id, status=task.status, summary=task_name, task_name=task_name,
                result=text, termination_reason=task.termination_reason,
                usage={"total_tokens": result.total_tokens, "tool_uses": result.tool_use_count,
                       "duration_ms": result.duration_ms} if result is not None else None,
            ))
            if task.status == "killed":
                tracker.defer_notification(task.id, notification)
            else:
                tracker.notify_completed(task.id, notification)

        async def run() -> None:
            """单轮执行体：准备隔离目录 → 取当前策略快照 → 运行 → 落定终态。

            取消路径同样先收尾工作树再落定 failed/cancelled；全部出口都
            保证 outcome 与任务记录有确定终态。
            """
            from illusion.swarm.agent_executor import (
                _register_agent,
                _unregister_agent,
                run_agent_in_process,
            )
            ctx = AgentExecutionContext(
                agent_id=record.id, agent_name=session.config.name,
                agent_definition=session.config.agent_definition, cwd=Path(session.config.cwd),
                parent_session_id=session.owner, task_id=record.id, prompt=prompt,
                model=session.config.model, permission_mode=session.config.permission_mode,
            )
            _register_agent(ctx)
            try:
                await session.prepare()
                ctx.cwd = Path(session.config.cwd)
                # 每轮重新取当前策略与工具池，绝不复用旧权限检查器。
                query = replace(self._engine._build_query_context(), file_state_cache=FileStateCache())
                if self._engine.session_id and self._engine.session_id != session.owner:
                    raise ValueError("The owning session is not active; switch back before resuming this agent")
                config = replace(session.config, prompt=prompt)
                if is_followup:
                    # 追问在续轮真正开始时写入过程侧车（排队中的追问不能提前
                    # 出现在上一轮结束之前）；后续过程的实时推送与持久化同源。
                    with contextlib.suppress(Exception):
                        await report_progress(prompt, "user_message")
                result = await run_agent_in_process(
                    config, query, query.tool_registry, is_async=background, existing_context=ctx,
                    conversation=session.messages, on_progress=report_progress,
                    on_activity=on_activity if background else None,
                )
                note = await session.finish_worktree()
                if note:
                    result = replace(result, result_text="\n\n".join(part for part in (result.result_text, note) if part),
                                     error=f"{result.error}\n\n{note}" if result.error else None)
                reason: TaskTerminationReason | None = None
                if not result.success:
                    reason = "timeout" if result.error and "timed out" in result.error.lower() else "error"
                elif result.notification and result.notification.status == "killed":
                    reason = "cancelled"
                    result = replace(result, success=False, error="Agent execution was cancelled")
                outcome.set_result(result)
                if session.manager.get_task(record.id) is not None:
                    session.manager.complete_in_process_agent(
                        record.id, success=result.success and reason is None,
                        result=result.result_text, reason=reason, detail=result.error,
                    )
            except asyncio.CancelledError:
                note = await session.finish_worktree()
                # 记录可能已被删除（绑定失败兜底路径）：跳过终态落定。
                if session.manager.get_task(record.id) is not None:
                    session.manager.finish_task(record.id, status="failed", reason="cancelled", result=note or None)
                raise
            except Exception as exc:
                logger.exception("Agent %s execution failed", record.id)
                note = await session.finish_worktree()
                result = AgentResult(agent_id=record.id, success=False, error=str(exc))
                if not outcome.done():
                    outcome.set_result(result)
                if session.manager.get_task(record.id) is not None:
                    session.manager.complete_in_process_agent(
                        record.id, success=False, reason="error", detail=str(exc), result=note or None,
                    )
            finally:
                _unregister_agent(record.id)
                if record.completion_notified:
                    finish_generation(execution)

        async def on_activity(event_type: str) -> None:
            tracker.notify_activity(record.id, event_type)

        def finish_generation(finished: asyncio.Task[None]) -> None:
            """落定当前执行代次：清理引用并衔接排队的下一代。

            finished 自校验保证旧代次的回调不会误清新一轮的执行引用；
            停止/失败状态直接丢弃排队的追问（停止后不催生新执行）。
            """
            if session.execution is not finished:
                return
            if not outcome.done():
                outcome.set_result(AgentResult(agent_id=record.id, success=False, error=task_status_text(record)))
            session.execution = None
            session.settlement = None
            if not self._closed and record.status == "completed" and session.pending:
                self.start(session, session.pending.popleft(), background=True)
            elif record.status != "completed":
                session.pending.clear()

        async def settle(waiter: asyncio.Task[None], finished: asyncio.Task[None]) -> None:
            """等待 manager 的资源 finalizer 完成后再落定，避免与停止清理竞争。"""
            await asyncio.shield(waiter)
            finish_generation(finished)

        def advance(finished: asyncio.Task[None]) -> None:
            """执行代次完成回调：finalizer 未完成时转 settle 异步等待，否则同步落定。"""
            if session.execution is not finished:
                return
            waiter = session.manager._waiters.get(record.id)
            if waiter is not None and not waiter.done():
                session.settlement = asyncio.create_task(settle(waiter, finished))
            else:
                finish_generation(finished)

        execution = asyncio.create_task(run(), name=f"agent-{record.id}")
        session.execution = execution
        try:
            # 绑定失败（记录已被删除等）：取消执行体、落定终态并注销会话，
            # 不留下无法停止的孤儿执行。
            session.manager.bind_agent_task(record.id, execution, on_complete, finalize=session.finish_worktree)
        except BaseException:
            execution.cancel()
            session.execution = None
            # 记录可能已被删除（finish_task 会因找不到记录再抛）：
            # 跳过终态落定但不漏掉 tracker/会话清理。
            if session.manager.get_task(record.id) is not None:
                session.manager.finish_task(record.id, status="failed", reason="error", detail="Agent task binding failed")
            tracker.discard(record.id)
            self._sessions.pop(record.id, None)
            raise
        execution.add_done_callback(advance)
        tracker.register_bg_task(execution)
        return execution, outcome

    async def aclose(self) -> None:
        """关闭管理器：取消执行体、等待资源收尾并释放全部历史。

        以 session_closed 原因停止运行中的 agent，清空未执行的追问
        （停止后不催生新执行），随后等待 settlement 全部落定。
        """
        self._closed = True
        for session in self._sessions.values():
            session.pending.clear()
        running = [session for session in self._sessions.values() if session.execution is not None]
        for session in running:
            execution = session.execution
            try:
                await session.manager.stop_task(session.record.id, reason="session_closed")
            except (ValueError, KeyError, OSError, RuntimeError):
                # 停止通道不可用（记录已删等）：直接取消执行体，
                # 保证关闭流程不被单个会话挂起。
                logger.exception("Failed to stop agent %s during engine close", session.record.id)
                if execution is not None:
                    execution.cancel()
        tasks = [session.execution for session in running if session.execution is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        settlements = [session.settlement for session in self._sessions.values() if session.settlement is not None]
        if settlements:
            await asyncio.gather(*settlements, return_exceptions=True)
        self._sessions.clear()
