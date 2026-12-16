"""
消息操作 — 分组、分割、孤立清理、交替修复、边界标记。
"""

from __future__ import annotations

import logging

from illusion.engine.messages import (
    ContentBlock,
    ConversationMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from illusion.services.compact.constants import COMPACT_BOUNDARY_PREFIX
from illusion.services.compact.token_utils import estimate_message_tokens

log = logging.getLogger(__name__)


def _group_messages_by_turn(
    messages: list[ConversationMessage],
) -> list[list[ConversationMessage]]:
    """将消息按 API 轮次分组。"""
    groups: list[list[ConversationMessage]] = []
    current_group: list[ConversationMessage] = []

    for msg in messages:
        if msg.role == "assistant" and current_group:
            groups.append(current_group)
            current_group = [msg]
        else:
            current_group.append(msg)

    if current_group:
        groups.append(current_group)

    return groups


def _find_safe_split_index(
    messages: list[ConversationMessage],
    preserve_recent: int,
) -> int:
    """按保留条数找到安全的分割索引。"""
    n = len(messages)
    if n <= preserve_recent:
        return 0
    return _adjust_split_for_tool_pairs(messages, n - preserve_recent)


def _find_safe_token_split_index(
    messages: list[ConversationMessage],
    preserve_tokens: int,
) -> int:
    """按保留 token 预算找到安全的分割索引。

    从最新消息向前累加到预算，至少保留最后一条，再前移到不会切断工具对的位置。
    """
    n = len(messages)
    if n == 0:
        return 0

    used = 0
    split = n - 1
    for index in range(n - 1, -1, -1):
        used += estimate_message_tokens([messages[index]])
        split = index
        if used >= preserve_tokens:
            break
    return _adjust_split_for_tool_pairs(messages, split)


def _adjust_split_for_tool_pairs(
    messages: list[ConversationMessage],
    split: int,
) -> int:
    """把分割点前移到不会切断 tool_use/tool_result 配对的位置。"""
    split = max(0, min(split, len(messages)))
    if split <= 0:
        return 0

    # 尾部窗口自身携带的 tool_use 与对应结果同处保留区，无需向前回退；只把
    # “tool_use 落在待摘要区”的结果当作需要回退的约束。遗漏这一步时，窗口内部的
    # tool_use 永远匹配不到，函数会退化成 0（整段历史都不压缩）。
    newer_tool_use_ids: set[str] = set()
    for msg in messages[split:]:
        if msg.role == "assistant":
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    newer_tool_use_ids.add(block.id)

    pending_result_ids: set[str] = set()
    for msg in messages[split:]:
        if msg.role == "user":
            for block in msg.content:
                if (
                    isinstance(block, ToolResultBlock)
                    and block.tool_use_id not in newer_tool_use_ids
                ):
                    pending_result_ids.add(block.tool_use_id)

    if not pending_result_ids:
        return split

    for i in range(split - 1, -1, -1):
        msg = messages[i]
        if msg.role == "assistant":
            for block in msg.content:
                if isinstance(block, ToolUseBlock) and block.id in pending_result_ids:
                    pending_result_ids.discard(block.id)
                    if not pending_result_ids:
                        return i

    # 找不到对应 tool_use 的结果属于孤立块，交给 _remove_orphaned_tool_results 清理；
    # 不能因为个别孤立块放弃整段压缩。
    log.warning(
        "Cannot locate tool_use for %d tool_result(s); compressing up to the window boundary",
        len(pending_result_ids),
    )
    return split


def _remove_orphaned_tool_results(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """移除没有对应 tool_use 的孤立 tool_result 块。"""
    tool_use_ids: set[str] = set()
    for msg in messages:
        if msg.role == "assistant":
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    tool_use_ids.add(block.id)

    result: list[ConversationMessage] = []
    for msg in messages:
        if msg.role != "user":
            result.append(msg)
            continue

        has_orphan = False
        for block in msg.content:
            if isinstance(block, ToolResultBlock) and block.tool_use_id not in tool_use_ids:
                has_orphan = True
                break

        if not has_orphan:
            result.append(msg)
            continue

        new_blocks: list[ContentBlock] = []
        for block in msg.content:
            if isinstance(block, ToolResultBlock) and block.tool_use_id not in tool_use_ids:
                log.warning(
                    "Removing orphaned tool_result (tool_use_id=%s) — "
                    "corresponding tool_use was compacted away",
                    block.tool_use_id,
                )
                continue
            new_blocks.append(block)

        if new_blocks:
            result.append(msg.model_copy(update={"content": new_blocks}))
        else:
            log.warning("Dropping user message that contained only orphaned tool_results")

    return result


def _ensure_message_alternation(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """确保消息列表中 user/assistant 角色正确交替。"""
    if not messages:
        return messages

    result: list[ConversationMessage] = []

    if messages[0].role != "user":
        from illusion.config.i18n import t
        result.append(ConversationMessage.from_user_text(t("compact_conversation_start")))

    for i, msg in enumerate(messages):
        if not result:
            result.append(msg)
            continue

        last_role = result[-1].role
        current_role = msg.role

        if last_role == current_role:
            if current_role == "user":
                result.append(ConversationMessage(
                    role="assistant",
                    content=[TextBlock(text="")],
                ))
            else:
                result.append(ConversationMessage.from_user_text(""))
        elif last_role == "assistant" and current_role == "user":
            pass

        result.append(msg)

    return result


def create_compact_boundary_marker() -> ConversationMessage:
    """创建压缩边界标记消息。"""
    return ConversationMessage(
        role="assistant",
        content=[TextBlock(text=COMPACT_BOUNDARY_PREFIX)],
    )


def is_compact_boundary_marker(msg: ConversationMessage) -> bool:
    """检查消息是否为压缩边界标记。"""
    return (
        msg.role == "assistant"
        and len(msg.content) == 1
        and isinstance(msg.content[0], TextBlock)
        and msg.content[0].text.strip() == COMPACT_BOUNDARY_PREFIX
    )


def get_messages_after_compact_boundary(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """获取最后一个压缩边界标记之后的消息。"""
    last_boundary = -1
    for i, msg in enumerate(messages):
        if is_compact_boundary_marker(msg):
            last_boundary = i
    if last_boundary >= 0:
        return messages[last_boundary + 1:]
    return messages


# 摘要消息的语言前缀。会话语言可能在两次压缩之间切换，固定识别两种既有前缀，
# 不依赖当前 UI 语言。
_SUMMARY_PREFIXES = (
    "本会话从之前超出上下文限制",
    "This session is being continued from a previous conversation",
)


def is_compact_summary_message(msg: ConversationMessage) -> bool:
    """检查消息是否为压缩摘要（替换旧历史的那条用户消息）。"""
    if msg.role != "user" or not msg.content:
        return False
    first = msg.content[0]
    if not isinstance(first, TextBlock):
        return False
    text = first.text.lstrip()
    return any(text.startswith(prefix) for prefix in _SUMMARY_PREFIXES)


def drop_stale_compact_markers(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """移除待保留段中的旧摘要与旧边界，避免一次压缩后出现多条摘要。

    新摘要已经覆盖这些消息的内容；保留段若残留旧摘要或旧边界，下次压缩会把
    “摘要的摘要”当作素材，摘要数量与占用会持续累积。
    """
    return [
        msg
        for msg in messages
        if not is_compact_boundary_marker(msg) and not is_compact_summary_message(msg)
    ]
