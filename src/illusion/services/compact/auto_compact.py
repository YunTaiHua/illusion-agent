"""
自动压缩与响应式压缩。
"""

from __future__ import annotations

import logging
from typing import Any

from illusion.api.errors import IllusionAgentApiError
from illusion.engine.messages import ConversationMessage
from illusion.services.compact.compact_core import compact_conversation
from illusion.services.compact.constants import (
    DEFAULT_KEEP_RECENT,
    DEFAULT_MIN_TOKEN_SAVINGS,
    MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES,
    MAX_CONSECUTIVE_RAPID_REFILLS,
    RAPID_REFILL_TOOL_TURN_THRESHOLD,
)
from illusion.services.compact.microcompact import (
    microcompact_messages,
    strip_images_from_messages,
)
from illusion.services.compact.models import AutoCompactState, CompactionNoProgressError
from illusion.services.compact.token_utils import should_autocompact

log = logging.getLogger(__name__)


async def reactive_compact(
    messages: list[ConversationMessage],
    *,
    api_client: Any,
    model: str,
    system_prompt: str = "",
    preserve_recent: int | None = None,
    strip_media: bool = False,
) -> tuple[list[ConversationMessage], bool]:
    """当 API 返回 prompt-too-long / 请求体过大（413）错误时，尝试压缩并重试。

    Args:
        strip_media: 剥离全部图片媒体（base64 是请求体字节大头）。
            413 是网关对请求体字节大小的硬限制（而非模型 token 上限），
            仅按 token 估算压缩可能不减小真实字节，必须剥离媒体。
    """
    log.info("Reactive compact triggered (prompt-too-long or payload-too-large)")

    if strip_media:
        messages = strip_images_from_messages(messages)
    # 剥离媒体本身就缩减了请求体；此时不应再被最小收益门槛挡回 LLM 压缩。
    messages, tokens_freed = microcompact_messages(
        messages,
        keep_recent=DEFAULT_KEEP_RECENT,
        min_savings=0 if strip_media else DEFAULT_MIN_TOKEN_SAVINGS,
    )
    if tokens_freed > 0:
        log.info("Reactive microcompact freed ~%d tokens", tokens_freed)
        return messages, True

    try:
        result = await compact_conversation(
            messages,
            api_client=api_client,
            model=model,
            system_prompt=system_prompt,
            preserve_recent=preserve_recent,
            suppress_follow_up=True,
        )
        return result, True
    except CompactionNoProgressError as exc:
        log.warning("Reactive compact made no progress: %s", exc)
        return messages, False
    except IllusionAgentApiError as exc:
        log.error("Reactive compact failed: %s", exc)
        return messages, False


async def auto_compact_if_needed(
    messages: list[ConversationMessage],
    *,
    api_client: Any,
    model: str,
    system_prompt: str = "",
    state: AutoCompactState,
    preserve_recent: int | None = None,
    context_tokens: int | None = None,
) -> tuple[list[ConversationMessage], bool]:
    """检查是否应该自动压缩，如果是则执行压缩。

    Args:
        context_tokens: 外部提供的上下文占用（真实值），
                        与 /context usage 的 "已用上下文" 保持一致
    """
    if not should_autocompact(messages, model, state, context_tokens=context_tokens):
        return messages, False

    log.info("Auto-compact triggered (failures=%d)", state.consecutive_failures)

    messages, tokens_freed = microcompact_messages(messages)
    if tokens_freed > 0:
        # microcompact 已释放 token：从 context_tokens 中减去释放量再判断
        adjusted = (
            None if context_tokens is None else max(0, context_tokens - tokens_freed)
        )
        if not should_autocompact(messages, model, state, context_tokens=adjusted):
            log.info("Microcompact freed ~%d tokens, auto-compact no longer needed", tokens_freed)
            state.warning_suppressed = True
            return messages, True

    # 快速回填判定：上次压缩后还没经历足够的工具轮就再次需要压缩，说明压缩
    # 收益不足或工具输出增长过快。连续达到上限时暂停自动压缩，等新的用户输入。
    if state.compacted and state.tool_turns_since_compact < RAPID_REFILL_TOOL_TURN_THRESHOLD:
        state.consecutive_rapid_refills += 1
    else:
        state.consecutive_rapid_refills = 0
    if state.consecutive_rapid_refills >= MAX_CONSECUTIVE_RAPID_REFILLS:
        state.auto_compact_suspended = True
        log.warning(
            "Auto-compact suspended after %d rapid refills (turns since compact=%d)",
            state.consecutive_rapid_refills,
            state.tool_turns_since_compact,
        )
        return messages, False

    try:
        result = await compact_conversation(
            messages,
            api_client=api_client,
            model=model,
            system_prompt=system_prompt,
            preserve_recent=preserve_recent,
            suppress_follow_up=True,
        )
        state.compacted = True
        state.turn_counter += 1
        state.last_compacted_at_turn = state.turn_counter
        state.consecutive_failures = 0
        state.tool_turns_since_compact = 0
        state.warning_suppressed = True
        return result, True
    except CompactionNoProgressError as exc:
        state.consecutive_failures += 1
        log.warning(
            "Auto-compact made no progress (attempt %d/%d): %s",
            state.consecutive_failures,
            MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES,
            exc,
        )
        return messages, False
    except IllusionAgentApiError as exc:
        state.consecutive_failures += 1
        log.error(
            "Auto-compact failed (attempt %d/%d): %s",
            state.consecutive_failures,
            MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES,
            exc,
        )
        return messages, False
