"""Goal 完成验证器与提示词测试。"""

from __future__ import annotations

import pytest

from illusion.api.client import ApiMessageCompleteEvent
from illusion.api.usage import UsageSnapshot
from illusion.engine.messages import ConversationMessage, TextBlock
from illusion.goal.model import GoalRecord
from illusion.goal.prompts import (
    is_goal_system_message,
    render_goal_continuation_prompt,
    render_goal_verification_prompt,
)
from illusion.goal.verifier import parse_goal_verification, verify_goal_completion


def _record() -> GoalRecord:
    return GoalRecord(id="goal-1", objective="ship the feature", status="active")


def test_parse_valid_json() -> None:
    verification = parse_goal_verification('{"passed": true, "reason": "done", "nextAction": ""}')
    assert verification.passed is True
    assert verification.reason == "done"
    assert verification.next_action is None


def test_parse_fenced_json() -> None:
    text = '```json\n{"passed": false, "reason": "missing", "nextAction": "run tests"}\n```'
    verification = parse_goal_verification(text)
    assert verification.passed is False
    assert verification.next_action == "run tests"


def test_parse_invalid_json_fails_open() -> None:
    verification = parse_goal_verification("not json")
    assert verification.passed is True
    assert "valid JSON" in verification.reason


def test_parse_non_boolean_passed_fails_open() -> None:
    verification = parse_goal_verification('{"passed": "true", "reason": "quoted"}')
    assert verification.passed is True
    assert "invalid passed" in verification.reason


def test_continuation_prompt_contains_goal_and_instructions() -> None:
    record = _record()
    record.continuations = 2
    prompt = render_goal_continuation_prompt(
        record,
        verification=None,
    )
    assert "<goal_continuation>" in prompt
    assert "ship the feature" in prompt
    assert "Do not mark the goal complete yourself" in prompt
    assert is_goal_system_message(prompt)
    assert not is_goal_system_message("<goal_round>old</goal_round>")


def test_verification_prompt_escapes_goal() -> None:
    record = GoalRecord(id="goal-1", objective="x < y & z", status="active")
    prompt = render_goal_verification_prompt(record)
    assert "x &lt; y &amp; z" in prompt
    assert "passed" in prompt


class _FakeClient:
    def __init__(self, text: str) -> None:
        self.text = text

    async def stream_message(self, request):
        del request
        message = ConversationMessage(role="assistant", content=[TextBlock(text=self.text)])
        yield ApiMessageCompleteEvent(
            message=message,
            usage=UsageSnapshot(
                input_tokens=1,
                output_tokens=1,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


class _FakeEngine:
    def __init__(self, text: str) -> None:
        self.api_client = _FakeClient(text)
        self.messages = [ConversationMessage.from_user_text("hi")]
        self.model = "fake-model"


@pytest.mark.asyncio
async def test_verify_pass() -> None:
    engine = _FakeEngine('{"passed": true, "reason": "all done"}')
    verification, usage = await verify_goal_completion(engine, _record())
    assert verification.passed is True
    assert usage is not None
    assert usage.total_tokens == 2


@pytest.mark.asyncio
async def test_verify_fail() -> None:
    engine = _FakeEngine('{"passed": false, "reason": "tests missing", "nextAction": "run tests"}')
    verification, _ = await verify_goal_completion(engine, _record())
    assert verification.passed is False
    assert verification.next_action == "run tests"


@pytest.mark.asyncio
async def test_verify_invalid_json_fails_open() -> None:
    engine = _FakeEngine("garbage")
    verification, _ = await verify_goal_completion(engine, _record())
    assert verification.passed is True


@pytest.mark.asyncio
async def test_verify_exception_fails_open() -> None:
    class _BrokenClient:
        async def stream_message(self, request):
            del request
            raise RuntimeError("boom")
            yield  # pragma: no cover

    engine = _FakeEngine("")
    engine.api_client = _BrokenClient()
    verification, usage = await verify_goal_completion(engine, _record())
    assert verification.passed is True
    assert "boom" in verification.reason
    assert usage is None
