"""
核心压缩执行 — 调用 LLM 生成摘要。
"""

from __future__ import annotations

import logging
from typing import Any

from illusion.engine.messages import ConversationMessage, TextBlock
from illusion.services.compact.compact_prompt import (
    build_compact_summary_message,
    get_compact_prompt,
)
from illusion.services.compact.constants import (
    DEFAULT_KEEP_RECENT,
    DEFAULT_PRESERVE_RECENT,
    DEFAULT_PRESERVE_TOKENS,
    MAX_OUTPUT_TOKENS_FOR_SUMMARY,
    MAX_PTL_RETRIES,
)
from illusion.services.compact.guards import has_meaningful_saving, summary_covers_history
from illusion.services.compact.message_ops import (
    _ensure_message_alternation,
    _find_safe_split_index,
    _find_safe_token_split_index,
    _group_messages_by_turn,
    _remove_orphaned_tool_results,
    create_compact_boundary_marker,
    drop_stale_compact_markers,
    is_compact_summary_message,
)
from illusion.services.compact.microcompact import microcompact_messages, strip_images_from_messages
from illusion.services.compact.models import CompactionNoProgressError
from illusion.services.compact.planner import plan_summary_messages
from illusion.services.compact.token_utils import estimate_message_tokens, get_context_window
from illusion.services.token_estimation import estimate_tokens

log = logging.getLogger(__name__)


async def compact_conversation(
    messages: list[ConversationMessage],
    *,
    api_client: Any,
    model: str,
    system_prompt: str = "",
    preserve_recent: int | None = None,
    preserve_tokens: int = DEFAULT_PRESERVE_TOKENS,
    custom_instructions: str | None = None,
    suppress_follow_up: bool = True,
) -> list[ConversationMessage]:
    """通过调用 LLM 生成摘要来压缩消息。

    preserve_recent 显式提供时按消息条数保留（手动 /compact N）；否则按
    preserve_tokens 预算从最新消息向前保留。
    """
    from illusion.api.client import ApiMessageCompleteEvent, ApiMessageRequest

    if preserve_recent is not None and len(messages) <= preserve_recent:
        return messages

    messages, _ = microcompact_messages(messages, keep_recent=DEFAULT_KEEP_RECENT)
    messages = strip_images_from_messages(messages)

    pre_compact_tokens = estimate_message_tokens(messages)
    log.info("Compacting conversation: %d messages, ~%d tokens", len(messages), pre_compact_tokens)

    if preserve_recent is not None:
        split_index = _find_safe_split_index(messages, preserve_recent)
    else:
        split_index = _find_safe_token_split_index(messages, preserve_tokens)
    if split_index <= 0:
        raise CompactionNoProgressError("no summarizable history before the preserved window")
    older = messages[:split_index]
    newer = messages[split_index:]
    if not any(msg.role == "assistant" for msg in older):
        raise CompactionNoProgressError("history to summarize contains no assistant messages")

    previous_summary = _extract_previous_summary(older)
    compact_prompt = get_compact_prompt(custom_instructions, previous_summary or None)
    # 摘要请求本身也会撞上窗口上限；先按预算裁剪最旧的轮组，避免压缩永远失败。
    summary_budget = max(
        1_000,
        get_context_window()
        - MAX_OUTPUT_TOKENS_FOR_SUMMARY
        - (estimate_tokens(system_prompt) if system_prompt else 0)
        - 2_000,
    )
    older_for_summary, _ = plan_summary_messages(older, summary_budget)
    compact_messages_list = list(older_for_summary) + [
        ConversationMessage.from_user_text(compact_prompt)
    ]

    summary_text = ""
    ptl_retries = 0

    while ptl_retries <= MAX_PTL_RETRIES:
        try:
            async for event in api_client.stream_message(
                ApiMessageRequest(
                    model=model,
                    messages=[message.for_model() for message in compact_messages_list],
                    system_prompt=system_prompt or "You are a conversation summarizer.",
                    max_tokens=MAX_OUTPUT_TOKENS_FOR_SUMMARY,
                    tools=[],
                )
            ):
                if isinstance(event, ApiMessageCompleteEvent):
                    summary_text = event.message.text
            break
        except Exception as exc:
            error_msg = str(exc).lower()
            is_ptl = "prompt" in error_msg and "long" in error_msg
            if is_ptl and ptl_retries < MAX_PTL_RETRIES:
                ptl_retries += 1
                log.warning(
                    "Compact summary hit prompt-too-long, truncating head (retry %d/%d)",
                    ptl_retries, MAX_PTL_RETRIES,
                )
                groups = _group_messages_by_turn(compact_messages_list)
                if len(groups) > 2:
                    compact_messages_list = []
                    for g in groups[1:]:
                        compact_messages_list.extend(g)
                else:
                    log.error("Cannot truncate further for PTL retry")
                    break
            else:
                raise

    if not summary_text.strip():
        raise CompactionNoProgressError("summary is empty")
    if not summary_covers_history(summary_text, older):
        raise CompactionNoProgressError("summary does not reference any summarized history")

    summary_content = build_compact_summary_message(
        summary_text,
        suppress_follow_up=suppress_follow_up,
        recent_preserved=len(newer) > 0,
    )
    summary_msg = ConversationMessage.from_user_text(summary_content)
    boundary_marker = create_compact_boundary_marker()

    # 保留段可能夹带旧的摘要与边界：本次摘要已覆盖它们的内容，继续保留会让摘要
    # 逐次累积成历史里的主要占用。
    result = [summary_msg, boundary_marker, *drop_stale_compact_markers(newer)]
    result = _remove_orphaned_tool_results(result)
    result = _ensure_message_alternation(result)

    post_compact_tokens = estimate_message_tokens(result)
    if not has_meaningful_saving(pre_compact_tokens, post_compact_tokens):
        raise CompactionNoProgressError(
            f"compaction did not reduce context (~{pre_compact_tokens} -> ~{post_compact_tokens} tokens)"
        )

    log.info(
        "Compaction done: %d -> %d messages, ~%d -> ~%d tokens (saved ~%d)",
        len(messages), len(result),
        pre_compact_tokens, post_compact_tokens,
        max(0, pre_compact_tokens - post_compact_tokens),
    )
    return result


def summarize_messages(
    messages: list[ConversationMessage],
    *,
    max_messages: int = 8,
) -> str:
    """生成最近消息的紧凑文本摘要（传统方法，仅用于 /summary 命令）。"""
    selected = messages[-max_messages:]
    lines: list[str] = []
    for message in selected:
        text = message.text.strip()
        if not text:
            continue
        lines.append(f"{message.role}: {text[:300]}")
    return "\n".join(lines)


def compact_messages(
    messages: list[ConversationMessage],
    *,
    preserve_recent: int = DEFAULT_PRESERVE_RECENT,
) -> list[ConversationMessage]:
    """用合成摘要替换旧的会话历史（传统方法，仅作为后备）。"""
    if len(messages) <= preserve_recent:
        return list(messages)
    split_index = _find_safe_split_index(messages, preserve_recent)
    older = messages[:split_index]
    newer = messages[split_index:]
    summary = summarize_messages(older)
    if not summary:
        return list(newer)
    result = [
        ConversationMessage(
            role="user",
            content=[TextBlock(text=f"[conversation summary]\n{summary}")],
        ),
        create_compact_boundary_marker(),
        *newer,
    ]
    result = _remove_orphaned_tool_results(result)
    return _ensure_message_alternation(result)


def _extract_previous_summary(messages: list[ConversationMessage]) -> str:
    """取历史中最后一条压缩摘要，供 update 模式合并。"""
    for msg in reversed(messages):
        if is_compact_summary_message(msg):
            return msg.text
    return ""
