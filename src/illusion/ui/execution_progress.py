"""会话引擎级执行进度接收器。

后台 Agent 在父轮次结束后仍会继续运行，此时查询进度队列已清空。
本模块把进度直接写入会话过程侧车，并允许宿主注册实时监听器，
从而避免只有 WebSocket 宿主绑定 sink 时才能保存后台过程。

设计约束：
    - 侧车写入按工具聚合缓冲、短延迟批量落盘；
    - 网络推送失败不影响持久化；
    - 事件与会话同生命周期，不进入模型上下文。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

from illusion.services.execution_events import record_events

# 会话目录 → 实时监听器。后台 Agent 可能由与 Web 宿主不同的引擎执行，
# 监听器必须按会话共享，而不是挂在单个 QueryEngine 上。
_BROADCASTERS: dict[str, list[Any]] = {}


class ExecutionProgressWriter:
    """按工具缓冲并按批写入会话过程文件的异步写入器。"""

    def __init__(self, session_dir: str | Path) -> None:
        self._session_dir = str(session_dir)
        self._buffers: dict[str, list[dict[str, Any]]] = {}
        self._flush_task: asyncio.Task[None] | None = None
        self._needs_flush = False
        self._lock = asyncio.Lock()

    def add(self, tool_use_id: str, event: dict[str, Any]) -> None:
        """加入缓冲；首次加入时安排一次短延迟批量落盘。"""
        self._buffers.setdefault(tool_use_id, []).append(event)
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._delayed_flush())
        else:
            # 当前批次正在写盘：结束后必须再跑一轮，避免新事件滞留
            self._needs_flush = True

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(0.1)
        await self.flush()
        self._flush_task = None
        if self._needs_flush:
            self._needs_flush = False
            self._flush_task = asyncio.create_task(self._delayed_flush())

    async def flush(self) -> None:
        """立即落盘所有缓冲；写盘期间到达的事件会在循环中继续写入。"""
        while True:
            async with self._lock:
                pending = self._buffers
                self._buffers = {}
            if not pending:
                return
            for tool_use_id, events in pending.items():
                if events:
                    await asyncio.to_thread(
                        record_events, self._session_dir, tool_use_id, events,
                    )

    async def aclose(self) -> None:
        """关闭写入器：取消定时任务并落盘剩余事件。"""
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
        self._flush_task = None
        await self.flush()


def attach_execution_progress(engine: Any, session_dir: str | Path) -> None:
    """为查询引擎绑定持久化 sink 与实时监听器容器。

    Args:
        engine: 目标 QueryEngine
        session_dir: 会话目录
    """
    writer = ExecutionProgressWriter(session_dir)
    session_key = str(Path(session_dir))
    listeners = _BROADCASTERS.setdefault(session_key, [])

    async def _sink(tool_use_id: str, message: str, progress_type: str) -> None:
        if not tool_use_id:
            return
        if progress_type == "agent_final":
            try:
                payload = json.loads(message)
            except (TypeError, ValueError):
                payload = {"output": message, "is_error": False}
            writer.add(tool_use_id, {
                "type": "result",
                "output": str(payload.get("output") or ""),
                "is_error": bool(payload.get("is_error")),
            })
        elif progress_type not in {"file_content", "file_diff"}:
            # 文件预览快照只服务主聊天，不写入 Agent 过程侧车
            writer.add(tool_use_id, {
                "type": "progress",
                "message": message,
                "progress_type": progress_type,
            })
        # 实时监听器（Web 宿主）失败不影响持久化
        for listener in listeners:
            with contextlib.suppress(Exception):
                await listener(tool_use_id, message, progress_type)

    engine.progress_sink = _sink
    engine.execution_progress_writer = writer


def add_execution_progress_listener(session_dir: str | Path, listener: Any) -> None:
    """按会话注册宿主实时监听器，跨引擎共享。"""
    _BROADCASTERS.setdefault(str(Path(session_dir)), []).append(listener)


def remove_execution_progress_listener(session_dir: str | Path, listener: Any) -> None:
    """移除会话的宿主实时监听器。"""
    key = str(Path(session_dir))
    listeners = _BROADCASTERS.get(key)
    if listeners and listener in listeners:
        listeners.remove(listener)
    if listeners is not None and not listeners:
        _BROADCASTERS.pop(key, None)


async def flush_execution_progress(engine: Any) -> None:
    """立即落盘该引擎的全部执行进度缓冲。"""
    writer = getattr(engine, "execution_progress_writer", None)
    if writer is not None:
        await writer.flush()


async def close_execution_progress(engine: Any) -> None:
    """关闭引擎进度写入器：取消定时任务并落盘剩余事件。"""
    writer = getattr(engine, "execution_progress_writer", None)
    if writer is not None:
        await writer.aclose()
