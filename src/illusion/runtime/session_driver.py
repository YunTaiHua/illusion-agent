"""
会话空闲驱动器
================

统一调度会话空闲后的自动工作，优先级：
    1. 后台任务完成通知（<task-notification> 回合）
    2. active goal 续跑（含完成验证）
用户手动输入由宿主在调度前优先处理。

主要组件：
    - SessionWork: 一次自动工作项
    - SessionDriver: 按会话状态准备下一项自动工作
    - drive_until_idle: headless 路径的自动循环
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from illusion.engine.stream_events import GoalStatusEvent


@dataclass
class SessionWork:
    """一次空闲自动工作项。

    Attributes:
        kind: background | goal
        prompt: goal 续跑消息（kind=goal 且需要运行新回合时存在）
        goal_event: goal 状态事件（续跑/完成/暂停/预算耗尽）
    """

    kind: Literal["background", "goal"]
    prompt: str | None = None
    goal_event: GoalStatusEvent | None = None


class SessionDriver:
    """按会话状态准备下一项自动工作。"""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def _tracker(self) -> Any | None:
        return getattr(self._engine, "_background_tracker", None)

    def has_background_completions(self) -> bool:
        tracker = self._tracker()
        return bool(tracker is not None and tracker.has_completions())

    def pending_kind(self) -> Literal["background", "goal"] | None:
        """同步预判下一次自动工作的类型（不触发 goal 验证）。

        后台完成通知优先；否则由引擎判定是否具备 goal 续跑条件。
        宿主在可能耗时的工作准备（如 goal 完成验证）前据此先行宣告
        运行态，避免长等待期间界面显示空闲。
        """
        if self.has_background_completions():
            return "background"
        can_prepare = getattr(self._engine, "can_prepare_goal_continuation", None)
        if callable(can_prepare) and can_prepare():
            return "goal"
        return None

    async def next_work(self) -> SessionWork | None:
        """返回下一项自动工作；无工作时返回 None。"""
        if self.has_background_completions():
            return SessionWork(kind="background")
        prepare = getattr(self._engine, "prepare_goal_continuation", None)
        if not callable(prepare):
            return None
        decision = await cast(Awaitable[Any], prepare())
        if decision is None:
            return None
        if decision.prompt or decision.event is not None:
            return SessionWork(kind="goal", prompt=decision.prompt, goal_event=decision.event)
        return None


async def drive_until_idle(
    engine: Any,
    run_work: Callable[[SessionWork], Awaitable[None]],
) -> None:
    """headless 路径：反复执行自动工作直到没有待处理项。

    后台任务仍在运行时等待其完成通知，避免 headless 进程提前退出导致
    子代理/后台命令结果丢失。
    """
    driver = SessionDriver(engine)
    while True:
        work = await driver.next_work()
        if work is not None:
            await run_work(work)
            continue
        tracker = driver._tracker()
        if tracker is not None and tracker.has_pending():
            await tracker.wait_for_wake(timeout=0.5)
            continue
        return
