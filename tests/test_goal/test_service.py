"""GoalService 状态机与持久化测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from illusion.engine.messages import ConversationMessage
from illusion.goal.model import GoalError, GoalSettings, GoalVerification
from illusion.goal.service import GoalService
from illusion.services.checkpoint_store import CheckpointStore


def test_create_edit_pause_resume_clear() -> None:
    service = GoalService(GoalSettings())
    assert service.record is None
    assert service.to_payload() is None

    record = service.create("build the thing")
    assert record.status == "active"
    assert service.to_payload() is not None
    assert service.should_continue()

    with pytest.raises(GoalError):
        service.create("another goal")

    service.edit("build another thing")
    assert service.record is not None and service.record.objective == "build another thing"

    service.pause()
    assert service.record is not None and service.record.status == "paused"
    assert service.record.pause_reason == "user"
    assert not service.should_continue()

    service.resume()
    assert service.record is not None and service.record.status == "active"
    assert service.record.pause_reason is None

    assert service.clear() is True
    assert service.record is None
    assert service.dirty is True


def test_resume_resets_continuations() -> None:
    service = GoalService(GoalSettings(max_continuations=3))
    service.create("goal")
    for _ in range(3):
        service.admit_continuation()
    assert not service.should_continue()
    service.pause("round_limit")
    service.resume()
    assert service.record is not None
    assert service.record.continuations == 0
    assert service.should_continue()


def test_usage_accounting_and_budget_limit() -> None:
    service = GoalService(GoalSettings(default_token_budget=100))
    service.create("goal")
    service.record_turn_usage(tokens=40, duration_seconds=1.2)
    assert service.record is not None
    assert service.record.tokens_used == 40
    assert service.record.time_used_seconds == 2
    assert service.record.status == "active"

    service.record_turn_usage(tokens=60, duration_seconds=0)
    assert service.record.status == "budget_limited"
    assert service.record.pause_reason == "budget"
    assert not service.should_continue()


def test_verification_recorded() -> None:
    service = GoalService()
    service.create("goal")
    service.set_verification(GoalVerification(passed=False, reason="missing", next_action="do x", at=1.0))
    assert service.record is not None
    assert service.record.last_verification is not None
    assert service.record.last_verification.next_action == "do x"

    service.complete()
    assert service.record.status == "complete"
    assert service.dirty is True


def test_replace_creates_new_id() -> None:
    service = GoalService()
    first = service.create("first")
    second = service.replace("second")
    assert second.id != first.id
    assert service.record is not None and service.record.objective == "second"


def test_replace_validation_keeps_existing_goal() -> None:
    service = GoalService()
    service.create("first")
    with pytest.raises(GoalError):
        service.replace("")
    assert service.record is not None
    assert service.record.objective == "first"


def test_restore_roundtrip_and_old_payload_ignored() -> None:
    service = GoalService()
    service.create("goal")
    service.admit_continuation()
    payload = service.persisted_state()
    assert payload is not None

    restored = GoalService()
    restored.restore_from(payload)
    assert restored.record is not None
    assert restored.record.objective == "goal"
    assert restored.record.continuations == 1

    legacy = GoalService()
    legacy.restore_from({"snapshot": {"objective": "old"}, "rounds_started": 3})
    assert legacy.record is None

    malformed = GoalService()
    malformed.restore_from("not-a-dict")  # type: ignore[arg-type]
    assert malformed.record is None


def test_goal_row_persistence_and_rewind(tmp_path: Path) -> None:
    async def run() -> None:
        store = CheckpointStore(tmp_path / "session", "test-session")
        service = GoalService()
        service.create("objective")
        await store.append_checkpoint()
        await store.append_message(ConversationMessage.from_user_text("hello"))
        await store.append_checkpoint()
        await store.append_message(ConversationMessage.from_user_text("world"))
        service.pause()
        await store.append_goal(service.persisted_state())

        rewound = await store.rewind_to(1)
        assert rewound.goal_state is None
        assert len(rewound.messages) == 1

    asyncio.run(run())


def test_clear_writes_none() -> None:
    service = GoalService()
    service.create("goal")
    service.clear()
    assert service.persisted_state() is None
