"""
微压缩 — 图片剥离与旧工具结果清除。
"""

from __future__ import annotations

import logging

from illusion.engine.messages import (
    ContentBlock,
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from illusion.services.compact.constants import (
    COMPACTABLE_TOOLS,
    DEFAULT_KEEP_RECENT,
    DEFAULT_MIN_TOKEN_SAVINGS,
    TIME_BASED_MC_CLEARED_MESSAGE,
)
from illusion.services.compact.token_utils import estimate_message_tokens

log = logging.getLogger(__name__)


def strip_images_from_messages(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """将消息中的图片和文档替换为文本占位符。"""
    result: list[ConversationMessage] = []
    for msg in messages:
        new_blocks: list[ContentBlock] = []
        for block in msg.content:
            if isinstance(block, MediaBlock):
                new_blocks.append(TextBlock(
                    text=f"[image: {block.file_path}, {block.media_type}]"
                ))
            elif isinstance(block, ToolResultBlock):
                if isinstance(block.content, list):
                    stripped: list[ContentBlock] = []
                    for inner in block.content:
                        if isinstance(inner, MediaBlock):
                            stripped.append(TextBlock(
                                text=f"[image: {inner.file_path}, {inner.media_type}]"
                            ))
                        else:
                            stripped.append(inner)
                    new_blocks.append(ToolResultBlock(
                        tool_use_id=block.tool_use_id,
                        content=stripped,
                        is_error=block.is_error,
                    ))
                else:
                    new_blocks.append(block)
            else:
                new_blocks.append(block)
        result.append(msg.model_copy(update={"content": new_blocks}))
    return result


def _collect_compactable_tool_groups(
    messages: list[ConversationMessage],
) -> list[list[str]]:
    """按 assistant 消息收集可压缩工具结果组。

    同一条 assistant 消息里的多个工具调用视为一组，保留时不会只留一半。
    """
    groups: list[list[str]] = []
    for msg in messages:
        if msg.role != "assistant":
            continue
        batch = [
            block.id
            for block in msg.content
            if isinstance(block, ToolUseBlock) and block.name in COMPACTABLE_TOOLS
        ]
        if batch:
            groups.append(batch)
    return groups


def microcompact_messages(
    messages: list[ConversationMessage],
    *,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    min_savings: int = DEFAULT_MIN_TOKEN_SAVINGS,
) -> tuple[list[ConversationMessage], int]:
    """清除旧的可压缩工具结果，按工具调用组保留最近 keep_recent 组。

    返回新列表，不修改入参：调用方在收益不足时可直接沿用原历史。
    """
    keep_recent = max(1, keep_recent)
    groups = _collect_compactable_tool_groups(messages)
    if len(groups) <= keep_recent:
        return messages, 0

    clear_ids = {tool_id for group in groups[:-keep_recent] for tool_id in group}
    before = estimate_message_tokens(messages)

    result: list[ConversationMessage] = []
    cleared = 0
    for msg in messages:
        if msg.role != "user":
            result.append(msg)
            continue
        new_content: list[ContentBlock] = []
        changed = False
        for block in msg.content:
            if not (isinstance(block, ToolResultBlock) and block.tool_use_id in clear_ids):
                new_content.append(block)
                continue
            if (
                isinstance(block.content, str)
                and block.content == TIME_BASED_MC_CLEARED_MESSAGE
            ):
                new_content.append(block)
                continue
            new_content.append(ToolResultBlock(
                tool_use_id=block.tool_use_id,
                content=TIME_BASED_MC_CLEARED_MESSAGE,
                is_error=block.is_error,
            ))
            changed = True
            cleared += 1
        result.append(msg.model_copy(update={"content": new_content}) if changed else msg)

    after = estimate_message_tokens(result)
    tokens_saved = max(0, before - after)
    if tokens_saved < max(0, min_savings):
        log.debug("Microcompact skipped: ~%d tokens below min savings", tokens_saved)
        return messages, 0

    log.info("Microcompact cleared %d tool results, saved ~%d tokens", cleared, tokens_saved)
    return result, tokens_saved
