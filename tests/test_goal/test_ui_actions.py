"""Goal UI 操作与热切换测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from illusion.goal.model import GoalSettings
from illusion.goal.service import GoalService
from illusion.permissions.modes import PermissionMode
from illusion.ui.runtime import apply_goal_ui_action


class _FakeEngine:
    def __init__(self, service: GoalService | None) -> None:
        self._goal_service = service
        self._permission_checker = SimpleNamespace(effective_mode=PermissionMode.DEFAULT)
        self.flushed = 0

    @property
    def goal_service(self) -> GoalService | None:
        return self._goal_service

    def _is_plan_mode(self) -> bool:
        return self._permission_checker.effective_mode == PermissionMode.PLAN

    async def flush_goal_state(self) -> None:
        self.flushed += 1


@pytest.mark.asyncio
async def test_goal_ui_actions() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _FakeEngine(service)

    ok, error = await apply_goal_ui_action(engine, "pause")
    assert ok and error == ""
    assert service.record is not None and service.record.status == "paused"

    ok, _ = await apply_goal_ui_action(engine, "resume")
    assert ok and service.record is not None and service.record.status == "active"

    ok, _ = await apply_goal_ui_action(engine, "edit", "ship it now")
    assert ok and service.record is not None and service.record.objective == "ship it now"

    ok, _ = await apply_goal_ui_action(engine, "clear")
    assert ok and service.record is None
    assert engine.flushed == 4


@pytest.mark.asyncio
async def test_goal_ui_action_disabled() -> None:
    engine = _FakeEngine(None)
    ok, error = await apply_goal_ui_action(engine, "pause")
    assert not ok
    assert "disabled" in error


@pytest.mark.asyncio
async def test_goal_ui_action_rejected_in_plan_mode() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _FakeEngine(service)
    engine._permission_checker.effective_mode = PermissionMode.PLAN
    ok, error = await apply_goal_ui_action(engine, "pause")
    assert not ok
    assert "Plan mode" in error
    assert service.record is not None and service.record.status == "active"
