"""QueryEngine goal 续跑准备逻辑测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from illusion.api.client import ApiMessageCompleteEvent
from illusion.api.usage import UsageSnapshot
from illusion.engine.background import BackgroundWorkTracker
from illusion.engine.cost_tracker import CostTracker
from illusion.engine.messages import ConversationMessage, TextBlock
from illusion.engine.query_engine import QueryEngine
from illusion.engine.stream_events import GoalStatusEvent
from illusion.goal.model import GoalSettings, GoalVerification
from illusion.goal.service import GoalService
from illusion.permissions.modes import PermissionMode
from illusion.services.compact.usage import DEFAULT_ESTIMATE_RATIO


class _StubApiClient:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.requests: list[object] = []

    async def stream_message(self, request):
        self.requests.append(request)
        text = self.responses.pop(0) if self.responses else '{"passed": true, "reason": "ok"}'
        message = ConversationMessage(role="assistant", content=[TextBlock(text=text)])
        yield ApiMessageCompleteEvent(
            message=message,
            usage=UsageSnapshot(
                input_tokens=1,
                output_tokens=1,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


def _make_engine(service: GoalService, responses: list[str]) -> QueryEngine:
    engine = object.__new__(QueryEngine)
    engine._goal_service = service
    engine._messages = [ConversationMessage.from_user_text("/goal ship it")]
    engine._background_tracker = BackgroundWorkTracker()
    engine._permission_checker = SimpleNamespace(effective_mode=PermissionMode.DEFAULT)
    engine._api_client = _StubApiClient(responses)
    engine._model = "fake-model"
    engine._checkpoint_store = None
    engine._cost_tracker = CostTracker()
    engine._last_api_usage = None
    engine._last_api_usage_message_count = 0
    # 用量校准所需字段：与 __init__ 保持一致
    engine._estimate_ratio = DEFAULT_ESTIMATE_RATIO
    engine._tools_tokens_cache = None
    engine._system_prompt = ""
    engine._cwd = Path(".")
    return engine


@pytest.mark.asyncio
async def test_verification_fail_then_continue_then_complete() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _make_engine(
        service,
        [
            '{"passed": false, "reason": "missing tests", "nextAction": "write tests"}',
            '{"passed": true, "reason": "tests pass"}',
        ],
    )

    # 新建目标首轮直接工作，不先验证
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.prompt is not None
    assert "<goal_continuation>" in decision.prompt
    assert "write tests" not in decision.prompt
    assert decision.event is not None and decision.event.kind == "continued"
    assert decision.event.iteration == 1
    assert len(engine.api_client.requests) == 0
    assert service.record is not None and service.record.continuations == 1

    # 首轮工作完成后才验证：失败 + nextAction → 第二轮续跑
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.prompt is not None
    assert "write tests" in decision.prompt
    assert decision.event is not None and decision.event.iteration == 2
    assert len(engine.api_client.requests) == 1

    # 第二轮工作完成后验证通过
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.prompt is None
    assert decision.event is not None and decision.event.kind == "completed"
    assert service.record is not None and service.record.status == "complete"


@pytest.mark.asyncio
async def test_failed_verification_without_next_action_pauses() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    service.admit_continuation()
    engine = _make_engine(
        service, ['{"passed": false, "reason": "impossible", "nextAction": ""}']
    )
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.prompt is None
    assert decision.event is not None and decision.event.kind == "paused"
    assert service.record is not None
    assert service.record.status == "paused"
    assert service.record.pause_reason == "verification_failed"


@pytest.mark.asyncio
async def test_background_pending_defers_goal() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _make_engine(service, [])
    engine._background_tracker.register("a123")
    assert await engine.prepare_goal_continuation() is None
    assert len(engine.api_client.requests) == 0


@pytest.mark.asyncio
async def test_plan_mode_skips_goal() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _make_engine(service, [])
    engine._permission_checker.effective_mode = PermissionMode.PLAN
    assert await engine.prepare_goal_continuation() is None
    assert len(engine.api_client.requests) == 0


@pytest.mark.asyncio
async def test_max_continuations_pauses() -> None:
    service = GoalService(GoalSettings(max_continuations=1))
    service.create("ship it")
    service.admit_continuation()
    engine = _make_engine(service, [])
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.event is not None and decision.event.kind == "paused"
    assert decision.event.reason == "round_limit"
    assert service.record is not None and service.record.status == "paused"


@pytest.mark.asyncio
async def test_token_budget_exhausted_stops_continuation() -> None:
    service = GoalService(GoalSettings(default_token_budget=10))
    service.create("ship it")
    service.record_turn_usage(tokens=10, duration_seconds=0)
    assert service.record is not None and service.record.status == "budget_limited"
    engine = _make_engine(service, [])
    assert await engine.prepare_goal_continuation() is None
    assert len(engine.api_client.requests) == 0

@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["clear", "pause", "replace", "edit"])
async def test_goal_change_during_verification_is_discarded(action, monkeypatch) -> None:
    """验证请求期间用户变更目标时，旧裁决不得作用于新状态。"""
    service = GoalService(GoalSettings())
    service.create("ship it")
    service.admit_continuation()
    engine = _make_engine(service, [])
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_verify(engine_arg, record):
        del engine_arg, record
        started.set()
        await release.wait()
        return GoalVerification(passed=True, reason="ok"), None

    monkeypatch.setattr(
        "illusion.engine.query_engine.verify_goal_completion", slow_verify
    )
    task = asyncio.create_task(engine.prepare_goal_continuation())
    await started.wait()
    old_id = service.record.id
    if action == "clear":
        service.clear()
    elif action == "pause":
        service.pause()
    elif action == "replace":
        service.replace("new objective")
    else:
        service.edit("edited objective")
    release.set()
    assert await task is None
    if action == "clear":
        assert service.record is None
    elif action == "pause":
        assert service.record is not None and service.record.status == "paused"
    elif action == "replace":
        assert service.record is not None
        assert service.record.id != old_id
        assert service.record.status == "active"
        assert service.record.last_verification is None
    else:
        assert service.record is not None
        assert service.record.status == "active"
        assert service.record.objective == "edited objective"
        assert service.record.last_verification is None

@pytest.mark.asyncio
async def test_usage_accounting_reports_budget_transition() -> None:
    service = GoalService(GoalSettings(default_token_budget=2))
    service.create("ship it")
    engine = _make_engine(service, [])
    limited = await engine._record_goal_turn_usage(2, 0.2)
    assert limited is True
    assert service.record is not None
    assert service.record.status == "budget_limited"

@pytest.mark.asyncio
async def test_continuation_emits_budget_limited_event(monkeypatch) -> None:
    service = GoalService(GoalSettings(default_token_budget=2))
    service.create("ship it")
    engine = _make_engine(service, [])
    engine._ensure_file_history = lambda: None  # type: ignore[method-assign]
    engine._file_history = None
    engine._build_query_context = lambda *args, **kwargs: SimpleNamespace(cwd=Path("."))  # type: ignore[method-assign]

    async def fake_persist(context, messages_before):  # noqa: ANN001, ARG001
        return None

    async def fake_run_query(context, messages, **kwargs):  # noqa: ANN001, ARG001
        del context, messages, kwargs
        yield object(), UsageSnapshot(input_tokens=1, output_tokens=1)

    engine._persist_checkpoint_after_run = fake_persist  # type: ignore[method-assign]
    monkeypatch.setattr("illusion.engine.query_engine.run_query", fake_run_query)
    events = [event async for event in engine.continue_goal_turn("<goal_continuation>go")]

    assert service.record is not None and service.record.status == "budget_limited"
    assert any(
        isinstance(event, GoalStatusEvent) and event.kind == "budget_limited"
        for event in events
    )

@pytest.mark.asyncio
async def test_fresh_goal_skips_initial_verification() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _make_engine(service, ['{"passed": true, "reason": "unused"}'])
    decision = await engine.prepare_goal_continuation()
    assert decision is not None
    assert decision.prompt is not None
    assert decision.event is not None and decision.event.iteration == 1
    assert len(engine.api_client.requests) == 0
    assert service.record is not None
    assert service.record.last_verification is None
    assert service.record.continuations == 1


def test_can_prepare_goal_continuation_mirrors_prepare_preconditions() -> None:
    service = GoalService(GoalSettings())
    service.create("ship it")
    engine = _make_engine(service, [])
    assert engine.can_prepare_goal_continuation() is True

    engine._permission_checker.effective_mode = PermissionMode.PLAN
    assert engine.can_prepare_goal_continuation() is False
    engine._permission_checker.effective_mode = PermissionMode.DEFAULT

    engine._background_tracker.register("a1")
    assert engine.can_prepare_goal_continuation() is False
    engine._background_tracker.notify_completed("a1", "<task-notification/>")
    assert engine.can_prepare_goal_continuation() is False

    engine._background_tracker = BackgroundWorkTracker()
    assert engine.can_prepare_goal_continuation() is True
    service.pause("user")
    assert engine.can_prepare_goal_continuation() is False

    engine._goal_service = GoalService(GoalSettings())
    assert engine.can_prepare_goal_continuation() is False
    engine._goal_service = None
    assert engine.can_prepare_goal_continuation() is False
