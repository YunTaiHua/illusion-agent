"""Goal 斜杠命令测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from illusion.commands.goal import goal_handler
from illusion.commands.types import CommandContext
from illusion.goal.model import GoalSettings
from illusion.goal.service import GoalService


class _FakeEngine:
    def __init__(self, service: GoalService | None) -> None:
        self._goal_service = service
        self.messages = []
        self.permission_checker = SimpleNamespace(effective_mode=None)

    async def record_goal_command(self, text: str) -> None:
        self.messages.append(text)

    async def flush_goal_state(self) -> None:
        return None


def _context(service: GoalService | None) -> CommandContext:
    return CommandContext(engine=_FakeEngine(service))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_goal_command_lifecycle() -> None:
    service = GoalService(GoalSettings())
    ctx = _context(service)

    result = await goal_handler("build the thing", ctx)
    assert "Goal set" in result.message
    assert service.record is not None and service.record.objective == "build the thing"
    assert ctx.engine.messages == ["/goal build the thing"]

    result = await goal_handler("", ctx)
    assert "Objective: build the thing" in result.message

    result = await goal_handler("pause", ctx)
    assert service.record.status == "paused"

    result = await goal_handler("resume", ctx)
    assert service.record.status == "active"

    result = await goal_handler("edit new objective", ctx)
    assert service.record.objective == "new objective"

    result = await goal_handler("clear", ctx)
    assert service.record is None
    assert "cleared" in result.message.lower()


@pytest.mark.asyncio
async def test_goal_command_replace() -> None:
    service = GoalService(GoalSettings())
    ctx = _context(service)
    await goal_handler("first", ctx)
    first_id = service.record.id
    await goal_handler("replace second", ctx)
    assert service.record is not None
    assert service.record.objective == "second"
    assert service.record.id != first_id


@pytest.mark.asyncio
async def test_goal_command_disabled() -> None:
    ctx = _context(None)
    result = await goal_handler("build", ctx)
    assert "disabled" in result.message.lower()


@pytest.mark.asyncio
async def test_goal_command_rejected_in_plan_mode() -> None:
    service = GoalService(GoalSettings())
    engine = _FakeEngine(service)
    from illusion.permissions.modes import PermissionMode

    engine.permission_checker.effective_mode = PermissionMode.PLAN
    ctx = CommandContext(engine=engine)  # type: ignore[arg-type]
    result = await goal_handler("build the thing", ctx)
    assert "Plan mode" in result.message
    assert service.record is None
