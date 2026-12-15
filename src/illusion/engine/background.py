"""
后台工作完成通知队列
=====================

管理会话内后台任务（子代理、后台命令等）的注册、完成通知入队、
延迟通知与唤醒等待。主查询循环在工具执行前后以及空闲恢复时从中
取出通知，注入为模型可见的 user 消息。

主要组件：
    - BackgroundCompletion: 单条完成通知
    - BackgroundWorkTracker: 后台任务与通知队列
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass


@dataclass
class BackgroundCompletion:
    """一条后台任务完成通知。

    Attributes:
        task_id: 任务或代理 ID
        notification_xml: 格式化后的 task-notification XML
    """

    task_id: str
    notification_xml: str


class BackgroundWorkTracker:
    """追踪会话内后台工作的完成通知并驱动主循环唤醒。

    主代理派发后台工作后不需要轮询；后台工作完成时把通知入队并通过
    asyncio.Event 唤醒等待中的主循环。

    使用示例：
        >>> tracker = BackgroundWorkTracker()
        >>> tracker.register("agent_abc123")
        >>> tracker.notify_completed("agent_abc123", "<task-notification>...</task-notification>")
        >>> completed = await tracker.wait_for_completion()
    """

    def __init__(self) -> None:
        self._wake_event: asyncio.Event = asyncio.Event()
        self._completions: list[BackgroundCompletion] = []
        self._pending: set[str] = set()
        self._settled: set[str] = set()
        self._deferred_notifications: dict[str, BackgroundCompletion] = {}
        self._shutdown: bool = False
        # 强引用持有后台 task，防止 GC 在 task 完成前回收
        self._bg_tasks: set[asyncio.Task[None]] = set()
        # 最近一次活动时间戳（monotonic）。后台任务通过 notify_activity 刷新，
        # wait_for_completion 据此判断是否因长时间无活动而退出等待。
        self._last_activity: float = time.monotonic()

    @property
    def _pending_count(self) -> int:
        return len(self._pending)

    def register(self, task_id: str) -> None:
        """登记一个待处理的后台任务。"""
        self._settled.discard(task_id)
        self._pending.add(task_id)
        # 登记即视为一次活动，避免刚启动就被 idle 超时误判
        self._last_activity = time.monotonic()

    def register_bg_task(self, task: asyncio.Task[None]) -> None:
        """登记后台 task 的强引用，shutdown 时统一取消。"""
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def notify_activity(self, task_id: str, message: str = "") -> None:
        """刷新后台任务的活动时间戳。

        仅刷新时间戳而不设置唤醒事件，避免流式文本产生大量空唤醒。
        """
        del task_id, message
        if self._shutdown:
            return
        self._last_activity = time.monotonic()

    def notify_completed(self, task_id: str, notification_xml: str) -> None:
        """标记后台任务完成并入队通知。

        shutdown 后为 no-op；同一任务重复通知幂等。每次调用都唤醒
        wait_for_completion，语义是「等待任意一个后台任务完成」。
        """
        if self._shutdown or task_id in self._settled:
            return
        self._settled.add(task_id)
        self._pending.discard(task_id)
        self._completions.append(
            BackgroundCompletion(task_id=task_id, notification_xml=notification_xml)
        )
        self._last_activity = time.monotonic()
        self._wake_event.set()

    def defer_notification(self, task_id: str, notification_xml: str) -> None:
        """保存手动终止结果但不自动唤醒；下一次主动查询时再投递。"""
        if self._shutdown:
            return
        self.discard(task_id)
        self._deferred_notifications[task_id] = BackgroundCompletion(
            task_id=task_id, notification_xml=notification_xml
        )

    def drain_deferred(self) -> list[BackgroundCompletion]:
        """取出所有延迟通知。"""
        notifications = list(self._deferred_notifications.values())
        self._deferred_notifications.clear()
        return notifications

    def discard(self, task_id: str) -> None:
        """从注册表移除目标任务的通知、settled 与 pending 状态。"""
        if self._shutdown:
            return
        self._pending.discard(task_id)
        self._settled.add(task_id)
        self._completions = [item for item in self._completions if item.task_id != task_id]
        self._last_activity = time.monotonic()

    def has_pending(self) -> bool:
        """是否有待处理或已完成但未消费的后台任务。"""
        return self._pending_count > 0 or bool(self._completions)

    def has_completions(self) -> bool:
        """是否有已完成但未消费的后台任务通知。"""
        return bool(self._completions)

    def _drain_completions(self) -> list[BackgroundCompletion]:
        completions = list(self._completions)
        self._completions.clear()
        self._wake_event.clear()
        return completions

    def drain_now(self) -> list[BackgroundCompletion]:
        """非阻塞地取出所有已完成的通知。"""
        return self._drain_completions()

    def clear(self) -> None:
        """清除所有完成通知与 pending 计数。"""
        self._settled.update(self._pending)
        self._pending.clear()
        self._completions.clear()
        self._deferred_notifications.clear()
        self._wake_event.clear()

    def shutdown(self) -> None:
        """关闭追踪器：取消所有 pending 后台 task 并唤醒等待者。"""
        self._shutdown = True
        self._pending.clear()
        self._completions.clear()
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()
        self._wake_event.set()

    async def wait_for_wake(self, timeout: float | None = None) -> None:
        """等待通知入队或超时；不消费通知。

        Args:
            timeout: 超时秒数（None 表示无限等待）
        """
        if self._shutdown:
            return
        try:
            if timeout is None:
                await self._wake_event.wait()
            else:
                await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
        except TimeoutError:
            return

    async def wait_for_completion(
        self,
        timeout: float | None = None,
        idle_timeout: float | None = None,
    ) -> list[BackgroundCompletion]:
        """等待任意后台任务完成，返回所有已完成的通知。

        两种超时模式：
            - timeout: 固定总超时；超时返回当前 completions（不 drain）
            - idle_timeout: 无活动超时；有活动则持续等待

        已 shutdown 时立即返回当前 completions（不 drain）；无 pending 时
        返回空列表。
        """
        if self._shutdown:
            return list(self._completions)
        if self._completions:
            return self._drain_completions()
        if self._pending_count <= 0:
            return []

        if idle_timeout is not None:
            while not self._shutdown and self._pending_count > 0:
                if self._completions:
                    return self._drain_completions()
                remaining = idle_timeout - (time.monotonic() - self._last_activity)
                if remaining <= 0:
                    return list(self._completions)
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=remaining)
                except TimeoutError:
                    if self._completions:
                        return self._drain_completions()
                    continue
            if self._shutdown:
                return list(self._completions)
            return self._drain_completions() if self._completions else []

        try:
            if timeout is not None:
                await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
            else:
                await self._wake_event.wait()
        except TimeoutError:
            return list(self._completions)
        if self._shutdown:
            return list(self._completions)
        return self._drain_completions()
