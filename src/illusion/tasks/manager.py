"""
后台任务管理器模块
=================

本模块管理后台 shell 和 agent 子进程任务。

主要功能：
    - 创建待处理任务
    - 创建 Shell 任务
    - 创建 Agent 任务
    - 更新任务
    - 停止任务
    - 读写任务输出

类说明：
    - BackgroundTaskManager: 后台任务管理器类
    - create_pending_task: 创建待处理任务
    - create_shell_task: 创建 Shell 任务
    - create_agent_task: 创建 Agent 任务
    - update_task: 更新任务
    - stop_task: 停止任务

使用示例：
    >>> from illusion.tasks.manager import BackgroundTaskManager, get_task_manager
    >>> # 获取任务管理器
    >>> manager = get_task_manager()
    >>> # 创建 Shell 任务
    >>> record = await manager.create_shell_task(command="ls -la", description="列出文件", cwd=".")
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from uuid import uuid4

from illusion.config.paths import get_tasks_dir
from illusion.tasks.types import (
    TaskRecord,
    TaskStatus,
    TaskTerminationReason,
    TaskType,
    task_status_text,
    to_task_internal_status,
)
from illusion.utils.log_cleanup import cleanup_old_files
from illusion.utils.shell import (
    create_argv_subprocess,
    create_shell_subprocess,
    terminate_process_tree,
)

logger = logging.getLogger(__name__)

_TASK_LOG_TTL_DAYS = 7  # task log 保留天数

# === 任务归属会话上下文 ===
#
# Web 多会话模式下，每个会话的行处理任务在独立 asyncio.Task 中运行。
# 后台任务（agent / bash / powershell 等）由行任务内的工具调用创建，
# asyncio 的 contextvars 会随 create_task / 协程调用自动传播，
# 因此在任务创建处 stamp 归属会话 ID 到 metadata["owner_session_id"]，
# 供后台任务完成通知按归属路由到对应会话引擎的 background_tracker
# （避免全局单回调把完成通知投递到错误的会话）。
# terminal 端不设置此上下文，stamp 值为空字符串，不影响现有逻辑。
session_owner_ctx: ContextVar[str | None] = ContextVar(
    "illusion_task_session_owner", default=None
)


def current_task_session_owner() -> str | None:
    """返回当前异步上下文归属的会话 ID。

    Returns:
        str | None: 会话 ID；None 表示无归属（如 terminal 端 / 后台任务）
    """
    return session_owner_ctx.get()


class BackgroundTaskManager:
    """管理 shell 和 agent 子进程任务。"""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskRecord] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._waiters: dict[str, asyncio.Task[None]] = {}
        self._output_locks: dict[str, asyncio.Lock] = {}
        self._input_locks: dict[str, asyncio.Lock] = {}
        self._generations: dict[str, int] = {}
        self._completion_callbacks: dict[str, Callable[[TaskRecord], None]] = {}
        # 仅在内存保存可信调用方的进程环境覆盖，续聊重启时继续继承。
        self._environments: dict[str, dict[str, str]] = {}
        self._worktree_finalizers: dict[str, asyncio.Task[None]] = {}
        # 原生代理通过 argv 启动、JSONL stdin 传参，不经过 shell 或全局 CLI 设置。
        self._agent_payloads: dict[str, dict[str, Any]] = {}
        self._agent_argv: dict[str, list[str]] = {}
        # 子进程退出时回调，用于通知 background_tracker（由 runtime.py 注册）
        self.on_task_complete: Callable[[str, TaskRecord], None] | None = None
        # agent 任务续聊重启后重新登记 tracker（否则 _settled 会吞掉新完成通知）
        self.on_task_restart: Callable[[str, TaskRecord], None] | None = None
        # 清理超过 TTL 的旧 task log
        self._cleanup_old_task_logs()

    def _cleanup_old_task_logs(self) -> None:
        """清理超过 TTL 的 task log 文件（统一走 log_cleanup 工具）。"""
        cleanup_old_files(get_tasks_dir(), "*.log", max_age_days=_TASK_LOG_TTL_DAYS)

    def create_pending_task(
        self,
        *,
        subject: str,
        description: str,
        active_form: str | None = None,
    ) -> TaskRecord:
        """创建用于跟踪的待处理任务（非后台进程）。"""
        task_id = _task_id("in_process_teammate")
        output_path = get_tasks_dir() / f"{task_id}.log"
        record = TaskRecord(
            id=task_id,
            type="in_process_teammate",
            status="pending",
            description=description,
            subject=subject,
            active_form=active_form,
            cwd=str(Path.cwd().resolve()),
            output_file=output_path,
            created_at=time.time(),
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("", encoding="utf-8")
        self._stamp_owner_session(record)
        self._tasks[task_id] = record
        return record

    async def create_shell_task(
        self,
        *,
        command: str,
        description: str,
        cwd: str | Path,
        task_type: TaskType = "local_bash",
        worktree: dict[str, Any] | None = None,
        environment: dict[str, str] | None = None,
        agent_payload: dict[str, Any] | None = None,
    ) -> TaskRecord:
        """启动后台 shell 命令或显式 argv 的原生代理。

        Args:
            command: 要执行的命令。
            description: 任务描述。
            cwd: 执行目录。
            task_type: 任务类型（决定 ID 前缀与恢复策略）。
            worktree: 子代理工作树所有权记录；任务结束时据此回收或保留，
                不传表示该任务不持有工作树。
            environment: 可信调用方的临时环境覆盖，在过滤后的环境上应用，
                不写入用户设置或任务命令行。
            agent_payload: 原生代理启动配置；存在时不用 shell 解释 command，
                使用当前 Python 的隔离工作进程及 JSONL 标准输入协议。
        """
        task_id = _task_id(task_type)
        output_path = get_tasks_dir() / f"{task_id}.log"
        record = TaskRecord(
            id=task_id,
            type=task_type,
            status="running",
            description=description,
            cwd=str(Path(cwd).resolve()),
            output_file=output_path,
            command=command,
            created_at=time.time(),
            started_at=time.time(),
        )
        output_path.write_text("", encoding="utf-8")
        self._stamp_owner_session(record)
        self._tasks[task_id] = record
        self._output_locks[task_id] = asyncio.Lock()
        self._input_locks[task_id] = asyncio.Lock()
        if worktree is not None:
            record.metadata["worktree"] = json.dumps(worktree)
        if environment:
            self._environments[task_id] = dict(environment)
        if agent_payload is not None:
            self._agent_payloads[task_id] = {**agent_payload, "session_dir": str(output_path.with_suffix(".session"))}
            self._agent_argv[task_id] = [sys.executable, "-m", "illusion.swarm.worker"]
        try:
            await self._start_process(task_id)
        except BaseException:
            self._tasks.pop(task_id, None)
            self._output_locks.pop(task_id, None)
            self._input_locks.pop(task_id, None)
            self._generations.pop(task_id, None)
            self._environments.pop(task_id, None)
            self._agent_payloads.pop(task_id, None)
            self._agent_argv.pop(task_id, None)
            raise
        return record

    async def create_agent_task(
        self,
        *,
        prompt: str,
        description: str,
        cwd: str | Path,
        task_type: TaskType = "local_agent",
        model: str | None = None,
        api_key: str | None = None,
        command: str | None = None,
        worktree: dict[str, Any] | None = None,
        environment: dict[str, str] | None = None,
        agent_options: dict[str, Any] | None = None,
    ) -> TaskRecord:
        """启动原生代理工作进程；显式 command 仍使用调用方自定义 stdin 协议。"""
        payload = None
        if command is None:
            from illusion.config.paths import get_config_dir
            from illusion.config.settings import load_settings
            from illusion.permissions.checker import AgentPermissionPolicy
            from illusion.permissions.modes import PermissionMode

            mode = (environment or {}).get("ILLUSION_PERMISSION_MODE")
            options = dict(agent_options or {})
            payload = {
                "name": "agent", "cwd": str(Path(cwd).resolve()), "model": model,
                "permission_mode": PermissionMode(mode).value if mode is not None else None,
                **options,
            }
            # 从父配置快照派生策略；父会话的显式 deny 和只读模式不能丢失。
            payload.setdefault("permissions", AgentPermissionPolicy(settings=load_settings().permission).model_dump(mode="json"))
            command = shlex.join([sys.executable, "-m", "illusion.swarm.worker"])
            environment = {**(environment or {}), "ILLUSION_CONFIG_DIR": str(get_config_dir()), "PYTHONIOENCODING": "utf-8"}

        record = await self.create_shell_task(
            command=command,
            description=description,
            cwd=cwd,
            task_type=task_type,
            worktree=worktree,
            environment=environment,
            agent_payload=payload,
        )
        if task_type != "local_agent":
            record.metadata["agent_mode"] = task_type
        try:
            await self.write_to_task(record.id, prompt)
        except BaseException:
            await self.stop_task(record.id, reason="error")
            raise
        record.prompt = prompt
        return record

    def register_in_process_agent_task(
        self,
        *,
        description: str,
        cwd: str | Path,
        prompt: str | None = None,
        async_task: asyncio.Task[None] | None = None,
    ) -> TaskRecord:
        """注册进程内后台 agent 任务。

        与 create_shell_task 不同，本方法不启动子进程，而是绑定一个已有的
        asyncio.Task（由调用方创建并传入）。task_stop 通过 task.cancel() 终止，
        task_output 读取 output_file（调用方通过 write_to_task_output 累积）。
        采用 LocalAgentTaskState + abortController 模式。
        """
        task_id = _task_id("in_process_agent")
        output_path = get_tasks_dir() / f"{task_id}.log"
        record = TaskRecord(
            id=task_id,
            type="in_process_agent",
            status="running",
            description=description,
            cwd=str(Path(cwd).resolve()),
            output_file=output_path,
            prompt=prompt,
            created_at=time.time(),
            started_at=time.time(),
            async_task=async_task,
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("", encoding="utf-8")
        self._stamp_owner_session(record)
        self._tasks[task_id] = record
        self._output_locks[task_id] = asyncio.Lock()
        return record

    def _stamp_owner_session(self, record: TaskRecord) -> None:
        """stamp 任务归属会话 ID 到 metadata。

        从当前异步上下文读取归属会话（Web 多会话模式下由行任务设置），
        terminal 端上下文为空时跳过，保持原行为。

        Args:
            record: 任务记录
        """
        owner = session_owner_ctx.get()
        if owner:
            record.metadata["owner_session_id"] = owner

    async def write_to_task_output(self, task_id: str, data: str) -> None:
        """向任务输出文件追加数据（用于进程内 agent 输出累积）。

        与 write_to_task 不同，本方法不写入 stdin，而是把 data 追加到
        output_file，供 task_output 读取。
        """
        task = self._require_task(task_id)
        async with self._output_locks[task_id]:
            with task.output_file.open("ab") as handle:
                handle.write(data.encode("utf-8"))

    def set_task_result(self, task_id: str, result: str) -> None:
        """设置进程内 agent 的最终结果文本。

        任务完成后调用，task_output 会优先返回 result。
        local_agent 优先读取内存 result.content 的行为）。
        """
        task = self._require_task(task_id)
        task.result = result

    def finish_task(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        result: str | None = None,
        reason: TaskTerminationReason | None = None,
        detail: str | None = None,
        return_code: int | None = None,
    ) -> TaskRecord:
        """落定任务终态，同一执行代次只发布一次完成通知。"""
        task = self._require_task(task_id)
        if task.completion_notified:
            return task
        if task.termination_reason not in {"user_stop", "agent_stop", "session_closed"}:
            task.status = status
            task.termination_reason = reason
            task.termination_detail = detail
        task.ended_at = task.ended_at or time.time()
        task.return_code = return_code if return_code is not None else task.return_code
        if result is not None:
            task.result = result
        task.async_task = None
        task.completion_notified = True
        callback = self._completion_callbacks.pop(task_id, None)
        task.completion_handled_by_callback = callback is not None
        if callback is not None:
            try:
                callback(task)
            except Exception:
                logger.exception("Task %s completion handler failed", task_id)
        if self.on_task_complete is not None:
            try:
                self.on_task_complete(task_id, task)
            except Exception:
                logger.exception("[manager] on_task_complete callback failed for %s", task_id)
        return task

    def complete_in_process_agent(
        self,
        task_id: str,
        *,
        success: bool,
        result: str | None = None,
        reason: TaskTerminationReason | None = None,
        detail: str | None = None,
    ) -> TaskRecord:
        """进程内 agent 完成的兼容入口（统一转发 finish_task）。"""
        return self.finish_task(
            task_id, status="completed" if success else "failed", result=result,
            reason=reason or (None if success else "error"), detail=detail,
        )

    def bind_agent_task(
        self, task_id: str, execution: asyncio.Task[None],
        on_complete: Callable[[TaskRecord], None],
        *, finalize: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        """绑定执行体并递增执行代次；首次调度前被取消仍先收尾资源。

        同代次的 settle/done 回调在新代次绑定后失效（generation 校验），
        防止旧回调把新一轮误判为失败终态。

        Args:
            task_id: 进程内 agent 任务 ID。
            execution: 本轮执行协程任务。
            on_complete: 终态落定后的完成回调（通知注入等）。
            finalize: 资源收尾协程（工作树等）；返回说明拼入任务结果。
        """
        self._require_task(task_id).async_task = execution
        self._completion_callbacks[task_id] = on_complete
        # 执行代次计数：每绑定一次新执行体递增，旧代次的兜底回调据此失效。
        generation = self._generations.get(task_id, 0) + 1
        self._generations[task_id] = generation

        async def settle(future: asyncio.Task[None]) -> None:
            """补充执行体未能自行完成的资源清理和单次完成通知。"""
            task = self._tasks.get(task_id)
            # 代次已推进：本轮终态由新一轮自行落定，本回调直接退出。
            if task is None or task.completion_notified or self._generations.get(task_id) != generation:
                return
            note = None
            try:
                note = await finalize() if finalize is not None else None
            except Exception as exc:
                logger.exception("Agent %s resource finalizer failed", task_id)
                note = f"Unable to finalize agent resources; preserving work: {exc}"
            if self._generations.get(task_id) != generation:
                return
            error = None if future.cancelled() else future.exception()
            self.finish_task(
                task_id, status="failed", reason="cancelled" if future.cancelled() else "error",
                result=note or None,
                detail=str(error) if error else None,
            )

        def done(future: asyncio.Task[None]) -> None:
            """保持收尾任务强引用，供 stop_task 等待完成。"""
            task = self._tasks.get(task_id)
            if task is None or task.completion_notified or self._generations.get(task_id) != generation:
                return
            if finalize is not None:
                self._waiters[task_id] = asyncio.create_task(settle(future))
            else:
                error = None if future.cancelled() else future.exception()
                self.finish_task(task_id, status="failed", reason="cancelled" if future.cancelled() else "error",
                                 detail=str(error) if error else "Agent execution ended without a final result.")

        execution.add_done_callback(done)

    def get_task(self, task_id: str) -> TaskRecord | None:
        """返回一个任务记录。"""
        return self._tasks.get(task_id)

    def list_tasks(self, *, status: TaskStatus | None = None) -> list[TaskRecord]:
        """返回所有任务，可选按状态过滤。"""
        tasks = list(self._tasks.values())
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        return sorted(tasks, key=lambda item: item.created_at, reverse=True)

    def update_task(
        self,
        task_id: str,
        *,
        subject: str | None = None,
        description: str | None = None,
        active_form: str | None = None,
        status: str | None = None,
        owner: str | None = None,
        progress: int | None = None,
        status_note: str | None = None,
        metadata: dict[str, Any] | None = None,
        add_blocks: list[str] | None = None,
        add_blocked_by: list[str] | None = None,
        comments: str | None = None,
    ) -> TaskRecord:
        """更新用于协调和 UI 显示的可变任务元数据。"""
        task = self._require_task(task_id)

        # 处理删除：同时回收进程/等待者/回调，避免运行中的任务被删记录后泄漏
        if status == "deleted":
            self._completion_callbacks.pop(task_id, None)
            process = self._processes.pop(task_id, None)
            waiter = self._waiters.pop(task_id, None)
            if process is not None and process.returncode is None:
                asyncio.create_task(terminate_process_tree(process))
            if waiter is not None and not waiter.done():
                waiter.cancel()
            self._output_locks.pop(task_id, None)
            self._input_locks.pop(task_id, None)
            self._generations.pop(task_id, None)
            self._tasks.pop(task_id, None)
            return task

        if subject is not None:
            task.subject = subject
        if description is not None and description.strip():
            task.description = description.strip()
        if active_form is not None:
            task.active_form = active_form
        if status is not None:
            task.status = to_task_internal_status(status)
        if owner is not None:
            task.owner = owner
        if progress is not None:
            task.metadata["progress"] = str(progress)
        if status_note is not None:
            note = status_note.strip()
            if note:
                task.metadata["status_note"] = note
            else:
                task.metadata.pop("status_note", None)
        if metadata is not None:
            for key, value in metadata.items():
                if value is None:
                    task.metadata.pop(key, None)
                else:
                    task.metadata[key] = str(value)
        if add_blocks is not None:
            for block_id in add_blocks:
                if block_id not in task.blocks:
                    task.blocks.append(block_id)
        if add_blocked_by is not None:
            for blocker_id in add_blocked_by:
                if blocker_id not in task.blocked_by:
                    task.blocked_by.append(blocker_id)
        if comments is not None:
            task.comments.append(comments)
        return task

    async def stop_task(
        self, task_id: str, *, reason: TaskTerminationReason = "user_stop",
    ) -> TaskRecord:
        """终止一个任务，先记录取消来源，防止退出回调误判成执行失败。"""
        task = self._require_task(task_id)
        if task.status in {"completed", "failed", "killed"}:
            return task
        process = self._processes.get(task_id)
        if process is not None and process.returncode is not None:
            return_code = process.returncode
            waiter = self._waiters.get(task_id)
            if waiter is not None:
                await asyncio.shield(waiter)
            if "worktree" in task.metadata:
                await self._finish_worktree(task_id)
            return self.finish_task(
                task_id, status="completed" if return_code == 0 else "failed",
                reason=("signal" if return_code < 0 else "nonzero_exit") if return_code else None,
                return_code=return_code,
            )
        task.status = "killed"
        task.termination_reason = reason
        task.ended_at = time.time()
        if task.type == "in_process_agent":
            execution = task.async_task
        else:
            if process is not None:
                await terminate_process_tree(process)
            execution = self._waiters.get(task_id)
        if execution is not None and not execution.done():
            execution.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(execution, timeout=3)
        if "worktree" in task.metadata:
            await self._finish_worktree(task_id)
        finalizer = self._waiters.get(task_id)
        if task.type == "in_process_agent" and finalizer is not None and not finalizer.done():
            await asyncio.shield(finalizer)
        self._processes.pop(task_id, None)
        self._waiters.pop(task_id, None)
        return self.finish_task(task_id, status="killed", reason=reason)

    async def write_to_task(
        self, task_id: str, data: str, *, agent_options: dict[str, Any] | None = None,
    ) -> None:
        """向任务 stdin 写入一行，需要时自动恢复本地 agent。

        Args:
            task_id: 目标任务 ID。
            data: 写入内容；原生 agent 任务作为本轮提示词。
            agent_options: 可信父会话续聊时刷新的启动参数（权限快照/
                派生模式）；仅对带 agent_payload 的任务生效。
        """
        task = self._require_task(task_id)
        async with self._input_locks[task_id]:
            payload = self._agent_payloads.get(task_id)
            if payload is not None and agent_options is not None:
                payload.update(agent_options)
            process = await self._ensure_writable_process(task)
            assert process.stdin is not None
            line = json.dumps({**payload, "prompt": data}, ensure_ascii=False) if payload is not None else data.rstrip("\n")
            process.stdin.write((line + "\n").encode("utf-8"))
            try:
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                if task.type not in {"local_agent", "remote_agent", "in_process_teammate"}:
                    raise ValueError(f"Task {task_id} does not accept input") from None
                process = await self._restart_agent_task(task)
                assert process.stdin is not None
                process.stdin.write((line + "\n").encode("utf-8"))
                await process.stdin.drain()
            task.prompt = data if payload is not None else task.prompt

    def read_task_output(self, task_id: str, *, max_bytes: int = 12000) -> str:
        """返回任务输出。

        获取任务输出数据：
        - 进程内 agent（in_process_agent）：优先返回内存 result，无 result 时回退到 output_file
        - 子进程任务（local_bash / local_agent / remote_agent）：返回 output_file 尾部
        """
        task = self._require_task(task_id)

        if task.type == "in_process_agent" and task.result:
            return task.result.encode("utf-8")[-max_bytes:].decode("utf-8", errors="ignore")
        try:
            with task.output_file.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - max_bytes))
                return handle.read(max_bytes).decode("utf-8", errors="ignore")
        except FileNotFoundError:
            return ""

    async def _finish_worktree(self, task_id: str) -> None:
        """收尾只启动一次，调用方取消不打断实际清理或丢失所有权记录。"""
        if "worktree" not in self._require_task(task_id).metadata:
            return
        task = self._worktree_finalizers.get(task_id)
        if task is None:
            task = asyncio.create_task(self._finalize_worktree(task_id))
            self._worktree_finalizers[task_id] = task
        await asyncio.shield(task)

    async def _finalize_worktree(self, task_id: str) -> None:
        """任务结束时收尾其持有的工作树。

        干净且 HEAD 未变则回收；否则保留目录并把原因追加到输出日志与任务
        结果，供完成通知带回调用方。记录缺失或校验失败时同样保留并说明，
        不把“无法确认安全”当成“可以删除”。
        """
        task = self._require_task(task_id)
        raw = task.metadata.get("worktree")
        if raw is None:
            return
        from illusion.swarm.worktree import WorktreeInfo, WorktreeManager

        try:
            info = WorktreeInfo.from_dict(json.loads(raw))
            note = await WorktreeManager(info.path.parent).finish_worktree(info)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            note = f"Worktree preserved at {task.cwd}: unable to verify cleanup ({exc})"
        task.metadata.pop("worktree", None)
        # 无论回收还是保留都登记所有权记录：续聊据此重新占用或按原
        # 基准 commit 重建（干净目录被回收后记录也已删除，需重建路径）。
        task.metadata["retained_worktree"] = raw
        if note:
            task.result = "\n\n".join(part for part in (task.result, note) if part)
            try:
                await asyncio.to_thread(self._append_output, task.output_file, f"\n\n{note}\n".encode())
            except OSError:
                logger.exception("Cannot append worktree retention note for %s", task_id)

    async def _watch_process(
        self, task_id: str, process: asyncio.subprocess.Process, generation: int,
    ) -> None:
        """并发消费输出管道，所有退出路径统一落定状态和通知。"""
        readers = [asyncio.create_task(self._copy_output(task_id, stream))
                   for stream in (process.stdout, process.stderr) if stream is not None]
        def owns_task() -> bool:
            return task_id in self._tasks and self._generations.get(task_id) == generation

        try:
            await asyncio.gather(*readers)
            return_code = await process.wait()
            if owns_task():
                reason: TaskTerminationReason | None = None
                if return_code:
                    reason = "signal" if return_code < 0 else "nonzero_exit"
                await self._finish_worktree(task_id)
                self.finish_task(
                    task_id, status="completed" if return_code == 0 else "failed",
                    reason=reason, return_code=return_code,
                )
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await terminate_process_tree(process)
            if owns_task():
                await self._finish_worktree(task_id)
                self.finish_task(task_id, status="failed", reason="cancelled")
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            await terminate_process_tree(process)
            if owns_task():
                await self._finish_worktree(task_id)
                self.finish_task(task_id, status="failed", reason="error", detail=str(exc))
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            if owns_task():
                self._processes.pop(task_id, None)
                self._waiters.pop(task_id, None)
            transport = getattr(process, "_transport", None)
            if transport is not None:
                transport.close()

    async def _copy_output(self, task_id: str, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            task = self._tasks.get(task_id)
            lock = self._output_locks.get(task_id)
            if task is None or lock is None:
                return
            async with lock:
                await asyncio.to_thread(self._append_output, task.output_file, chunk)

    @staticmethod
    def _append_output(path: Path, chunk: bytes) -> None:
        with path.open("ab") as handle:
            handle.write(chunk)

    async def register_shell_process(
        self, process: asyncio.subprocess.Process, *, command: str,
        description: str, cwd: str | Path,
    ) -> TaskRecord:
        """接管已启动的后台 shell 进程：建记录、stamp 归属、并发消费输出。"""
        task_id = _task_id("local_bash")
        output_path = get_tasks_dir() / f"{task_id}.log"
        try:
            await asyncio.to_thread(output_path.write_bytes, b"")
        except BaseException:
            await terminate_process_tree(process)
            raise
        record = TaskRecord(
            id=task_id, type="local_bash", status="running", description=description,
            cwd=str(Path(cwd).resolve()), output_file=output_path, command=command,
            created_at=time.time(), started_at=time.time(),
        )
        self._stamp_owner_session(record)
        self._tasks[task_id] = record
        self._output_locks[task_id] = asyncio.Lock()
        self._input_locks[task_id] = asyncio.Lock()
        self._processes[task_id] = process
        self._generations[task_id] = 1
        record.async_task = asyncio.create_task(self._watch_process(task_id, process, 1))
        self._waiters[task_id] = record.async_task
        return record

    def task_output_report(self, task_id: str, *, max_bytes: int = 12000) -> dict[str, Any]:
        """状态与已捕获内容始终同时返回；读取失败不吞掉任务状态。

        ``truncated`` 标记输出是否被截断（只保留尾部 max_bytes），供右栏
        任务详情如实提示"仅显示末尾部分"，避免把尾部当成完整日志。
        """
        task = self._require_task(task_id)
        truncated = False
        try:
            output = self.read_task_output(task_id, max_bytes=max_bytes)
            if task.type == "in_process_agent" and task.result:
                truncated = len(task.result.encode("utf-8")) > max_bytes
            else:
                try:
                    truncated = task.output_file.stat().st_size > max_bytes
                except OSError:
                    truncated = False
        except OSError as exc:
            output = f"Unable to read captured output: {exc}"
        if not output:
            if task.status == "running":
                output = "Task is still running. No output has been captured yet."
            elif task.status == "pending":
                output = "Task has not started yet."
            else:
                output = "No output was captured."
        return {
            "task_id": task.id, "task_type": task.type, "status": task.status,
            "running": task.status == "running", "exit_code": task.return_code,
            "termination_reason": task.termination_reason,
            "termination_detail": task.termination_detail,
            "command": task.command, "truncated": truncated,
            "output": output, "status_text": task_status_text(task),
        }

    def _require_task(self, task_id: str) -> TaskRecord:
        """返回任务记录，不存在则抛出异常。"""
        task = self._tasks.get(task_id)
        if task is None:
            raise ValueError(f"No task found with ID: {task_id}")
        return task

    async def _start_process(self, task_id: str) -> asyncio.subprocess.Process:
        """启动任务进程。"""
        task = self._require_task(task_id)
        if task.command is None:
            raise ValueError(f"Task {task_id} does not have a command to run")

        generation = self._generations.get(task_id, 0) + 1
        self._generations[task_id] = generation
        overrides = self._environments.get(task_id)
        environment = None
        if overrides:
            from illusion.utils.shell import _build_filtered_env
            environment = {**_build_filtered_env(), **overrides}
        argv = self._agent_argv.get(task_id)
        if argv is not None:
            process = await create_argv_subprocess(
                argv, cwd=task.cwd, env=environment, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, new_process_group=True,
            )
        else:
            process = await create_shell_subprocess(
                task.command, cwd=task.cwd, env=environment, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, new_process_group=True,
            )
        self._processes[task_id] = process
        self._waiters[task_id] = asyncio.create_task(
            self._watch_process(task_id, process, generation)
        )
        return process

    async def _ensure_writable_process(
        self,
        task: TaskRecord,
    ) -> asyncio.subprocess.Process:
        """确保任务可写入，必要时重启。"""
        process = self._processes.get(task.id)
        if process is not None and process.stdin is not None and process.returncode is None:
            if task.id in self._agent_payloads and task.prompt is not None:
                # 原生进程每次消费一个请求。续聊先等本轮落盘，再启动下一轮，
                # 避免向即将退出的 stdin 写入已无人消费的消息。
                waiter = self._waiters.get(task.id)
                if waiter is not None:
                    await asyncio.shield(waiter)
                return await self._restart_agent_task(task)
            return process
        if task.type not in {"local_agent", "remote_agent", "in_process_teammate"}:
            raise ValueError(f"Task {task.id} does not accept input")
        return await self._restart_agent_task(task)

    async def _restart_agent_task(self, task: TaskRecord) -> asyncio.subprocess.Process:
        """重启 agent 任务（续聊）。

        拒绝 failed/killed 的静默复活；等待上一轮落盘、恢复隔离目录与
        启动新进程前后均复核停止状态，被停止的任务不会催生新进程。

        Raises:
            ValueError: 任务被停止、无可执行命令或新进程启动失败。
        """
        if task.command is None:
            raise ValueError(f"Task {task.id} does not have a restart command")

        waiter = self._waiters.get(task.id)
        if waiter is not None and not waiter.done():
            await waiter

        if task.status in {"failed", "killed"}:
            raise ValueError(f"Agent {task.id} cannot resume after {task.status}. Start a new agent.")
        restart_count = int(task.metadata.get("restart_count", "0")) + 1
        task.metadata["restart_count"] = str(restart_count)
        task.status = "running"
        task.started_at = time.time()
        task.ended_at = None
        task.return_code = None
        task.termination_reason = None
        task.termination_detail = None
        task.completion_notified = False
        task.completion_handled_by_callback = False
        task.result = None
        try:
            retained = task.metadata.get("retained_worktree")
            if retained is not None:
                from illusion.swarm.worktree import WorktreeInfo, WorktreeManager
                info = WorktreeInfo.from_dict(json.loads(retained))
                # 恢复期间也保持 running，停止操作不会把待启动的追问当作已完成。
                manager = WorktreeManager(info.path.parent)
                if info.path.exists() or (info.path.parent / f"{info.path.name}.json").exists():
                    await manager.restore_worktree(info)
                else:
                    info = await manager.create_worktree(
                        info.original_path, info.slug, branch=info.branch, agent_id=info.agent_id,
                        owner_id=info.owner_id, base_commit=info.base_commit,
                    )
                task.metadata["worktree"] = json.dumps(info.to_dict())
                task.metadata.pop("retained_worktree")
                self._worktree_finalizers.pop(task.id, None)
            if self._require_task(task.id).status == "killed":
                raise ValueError(f"Agent {task.id} was stopped before its follow-up could start")
            process = await self._start_process(task.id)
            if self._require_task(task.id).status == "killed":
                await terminate_process_tree(process)
                waiter = self._waiters.get(task.id)
                if waiter is not None:
                    await asyncio.shield(waiter)
                raise ValueError(f"Agent {task.id} was stopped while starting its follow-up")
        except BaseException:
            await self._finish_worktree(task.id)
            self.finish_task(task.id, status="failed", reason="error", detail="Agent restart failed")
            raise
        if self.on_task_restart is not None:
            try:
                self.on_task_restart(task.id, task)
            except Exception:
                logger.exception("[manager] on_task_restart callback failed for %s", task.id)
        return process


# 按任务目录隔离的任务管理器缓存
_MANAGERS_BY_KEY: dict[str, BackgroundTaskManager] = {}


def get_task_manager() -> BackgroundTaskManager:
    """返回单例任务管理器。"""
    current_key = str(get_tasks_dir().resolve())
    manager = _MANAGERS_BY_KEY.get(current_key)
    if manager is None:
        manager = BackgroundTaskManager()
        _MANAGERS_BY_KEY[current_key] = manager
    return manager


def _task_id(task_type: TaskType) -> str:
    """生成任务 ID 前缀。
    - local_bash -> b{8 hex}   (如 b3k9x2qf)
    - local_agent / in_process_agent -> a{8 hex}  (如 ar7m1z0p)
    - remote_agent -> r{8 hex}
    - in_process_teammate -> t{8 hex}
    """
    prefixes = {
        "local_bash": "b",
        "local_agent": "a",
        "remote_agent": "r",
        "in_process_teammate": "t",
        "in_process_agent": "a", 
    }
    return f"{prefixes[task_type]}{uuid4().hex[:8]}"
