"""Goal 完成验证器。

对当前会话目标做一次无工具模型请求，返回结构化验证结果：
通过则目标完成；失败时给出下一步最小动作进入下一轮续跑。
模型调用/解析失败按 fail-open 视为通过并保留原因。

主要函数：
    - verify_goal_completion: 调用模型验证目标是否完成
    - parse_goal_verification: 解析验证输出 JSON
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any, cast

from illusion.api.client import ApiMessageCompleteEvent, ApiMessageRequest
from illusion.api.usage import UsageSnapshot
from illusion.config.capabilities import ModelCapabilities
from illusion.goal.model import GoalRecord, GoalVerification, now_ts
from illusion.goal.prompts import render_goal_verification_prompt

logger = logging.getLogger(__name__)

_GOAL_VERIFIER_SYSTEM_PROMPT = (
    "You are a strict completion verifier for a session goal. "
    "Return only the requested JSON object."
)

_JSON_FENCE_RE = re.compile(r"^```[ \t]*(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n?```$", re.IGNORECASE)


def _parse_json_object(text: str) -> dict[str, Any] | None:
    trimmed = text.strip()
    candidates = [trimmed]
    try:
        decoded = json.loads(trimmed)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, str) and decoded.strip():
        candidates.append(decoded.strip())
    fenced = _JSON_FENCE_RE.match(trimmed)
    if fenced:
        candidates.append(fenced.group(1).strip())
    for candidate in candidates:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start < 0 or end < start:
            continue
        try:
            parsed = json.loads(candidate[start : end + 1])
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_goal_verification(text: str) -> GoalVerification:
    """解析验证输出；无法解析时 fail-open。"""
    parsed = _parse_json_object(text or "")
    if parsed is None:
        return GoalVerification(
            passed=True,
            reason="The completion verifier did not return valid JSON.",
            next_action=None,
            at=now_ts(),
        )
    raw_passed = parsed.get("passed")
    if not isinstance(raw_passed, bool):
        return GoalVerification(
            passed=True,
            reason="The completion verifier returned an invalid passed value.",
            next_action=None,
            at=now_ts(),
        )
    passed = raw_passed
    reason_raw = parsed.get("reason")
    reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
    if not reason:
        reason = (
            "The completion verifier accepted the goal."
            if passed
            else "The completion verifier could not confirm that every goal requirement is complete."
        )
    next_raw = parsed.get("nextAction")
    next_action = next_raw.strip() if isinstance(next_raw, str) and next_raw.strip() else None
    return GoalVerification(passed=passed, reason=reason, next_action=next_action, at=now_ts())


async def verify_goal_completion(
    engine: Any,
    record: GoalRecord,
) -> tuple[GoalVerification, UsageSnapshot | None]:
    """对目标执行一次完成验证。

    基础设施失败或输出不可解析时 fail-open（passed=True 并保留原因），
    避免验证链路故障阻塞目标收尾。
    """
    from illusion.engine.messages import ConversationMessage

    if engine is None or not getattr(engine, "api_client", None):
        return (
            GoalVerification(
                passed=True,
                reason="Completion verifier unavailable; accepted via fail-open.",
                next_action=None,
                at=now_ts(),
            ),
            None,
        )

    try:
        prompt = render_goal_verification_prompt(record)
        messages = [message.for_model() for message in engine.messages]
        messages.append(ConversationMessage.from_user_text(prompt).for_model())
        capabilities: ModelCapabilities | None = None
        resolve_capabilities = getattr(engine, "_resolve_capabilities", None)
        if callable(resolve_capabilities):
            with contextlib.suppress(Exception):
                capabilities = cast(ModelCapabilities, resolve_capabilities())
        request = ApiMessageRequest(
            model=engine.model,
            messages=messages,
            system_prompt=_GOAL_VERIFIER_SYSTEM_PROMPT,
            max_tokens=2048,
            tools=[],
            capabilities=capabilities,
        )
        text = ""
        usage: UsageSnapshot | None = None
        async for event in engine.api_client.stream_message(request):
            if isinstance(event, ApiMessageCompleteEvent):
                text = getattr(event.message, "text", "") or ""
                usage = event.usage
        return parse_goal_verification(text), usage
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 验证器故障按 fail-open 处理
        logger.warning("Goal completion verifier failed open: %s", exc)
        return (
            GoalVerification(
                passed=True,
                reason=f"Completion verifier request failed: {exc}",
                next_action=None,
                at=now_ts(),
            ),
            None,
        )
