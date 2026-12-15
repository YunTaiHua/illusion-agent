"""SessionDriver 空闲调度测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from illusion.engine.background import BackgroundWorkTracker
from illusion.goal.model import GoalSettings
from illusion.goal.service import GoalService
from illusion.runtime.session_driver import SessionDriver, SessionWork, drive_until_idle
from illusion.ui.runtime import stop_session_work


class _FakeEngine:
    def __init__(self, decision) -> None:
        self._background_tracker = BackgroundWorkTracker()
        self._decision = decision
        self.prepare_calls = 0

    async def prepare_goal_continuation(self):
        self.prepare_calls += 1
        decision = self._decision
        self._decision = None
        return decision


@pytest.mark.asyncio
async def test_background_completion_has_priority_over_goal() -> None:
    engine = _FakeEngine(SimpleNamespace(prompt="goal prompt", event=None))
    engine._background_tracker.register("a1")
    engine._background_tracker.notify_completed("a1", "<task-notification/>")
    driver = SessionDriver(engine)
    work = await driver.next_work()
    assert work is not None and work.kind == "background"
    assert engine.prepare_calls == 0


@pytest.mark.asyncio
async def test_goal_work_is_returned_when_no_background_work() -> None:
    event = SimpleNamespace(kind="continued", iteration=1)
    engine = _FakeEngine(SimpleNamespace(prompt="goal prompt", event=event))
    driver = SessionDriver(engine)
    work = await driver.next_work()
    assert work == SessionWork(kind="goal", prompt="goal prompt", goal_event=event)


@pytest.mark.asyncio
async def test_no_work_returns_none() -> None:
    engine = _FakeEngine(None)
    assert await SessionDriver(engine).next_work() is None


@pytest.mark.asyncio
async def test_drive_until_idle_loops_until_none() -> None:
    engine = _FakeEngine(None)
    engine._background_tracker.register("a1")
    engine._background_tracker.notify_completed("a1", "<task-notification/>")

    seen: list[SessionWork] = []

    async def run_work(work: SessionWork) -> None:
        seen.append(work)
        engine._background_tracker.drain_now()

    await drive_until_idle(engine, run_work)
    assert [work.kind for work in seen] == ["background"]

@pytest.mark.asyncio
async def test_drive_until_idle_waits_for_pending_background() -> None:
    import asyncio

    engine = _FakeEngine(None)
    engine._background_tracker.register("a1")

    async def complete_later() -> None:
        await asyncio.sleep(0.05)
        engine._background_tracker.notify_completed("a1", "<task-notification/>")

    seen: list[SessionWork] = []

    async def run_work(work: SessionWork) -> None:
        seen.append(work)
        engine._background_tracker.drain_now()

    asyncio.create_task(complete_later())
    await drive_until_idle(engine, run_work)
    assert [work.kind for work in seen] == ["background"]

@pytest.mark.asyncio
async def test_stop_session_work_pauses_active_goal_without_tasks(monkeypatch) -> None:
    class _Engine:
        def __init__(self, service: GoalService) -> None:
            self.goal_service = service
            self.flushed = 0

        async def flush_goal_state(self) -> None:
            self.flushed += 1

    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _Engine(service)
    bundle = SimpleNamespace(engine=engine)
    monkeypatch.setattr(
        "illusion.tasks.manager.get_task_manager",
        lambda: SimpleNamespace(list_tasks=lambda: []),
    )

    assert await stop_session_work(engine, bundle, None) is True
    assert service.record is not None
    assert service.record.status == "paused"
    assert engine.flushed == 1
