"""
压缩计划：为摘要请求裁剪历史，保证请求本身不超窗口。

修复后的全压缩会把大量历史一次性交给摘要模型；如果历史本身接近窗口上限，
摘要请求会先触发 prompt-too-long，压缩永远无法完成。这里按级别降级摘要
输入：先截断工具输出，再省略工具输出，再只留纯文本，最后从第二组起丢弃
最旧的轮次（保留第一组，通常是上一版摘要或用户的初始请求）。
"""

from __future__ import annotations

import logging

from illusion.engine.messages import (
    ContentBlock,
    ConversationMessage,
    TextBlock,
    ToolResultBlock,
)
from illusion.services.compact.message_ops import (
    _ensure_message_alternation,
    _group_messages_by_turn,
)
from illusion.services.compact.token_utils import estimate_message_tokens

log = logging.getLogger(__name__)

# 摘要请求至少保留的轮组数（第一组 + 最近一组）。
MIN_SUMMARY_GROUPS = 2
# 单条工具结果裁剪后保留的字符数（首尾各一半）。
TRANSCRIPT_CLIP = 2_000
OMITTED_TOOL_RESULT = "[tool result omitted]"


def plan_summary_messages(
    older: list[ConversationMessage],
    budget: int,
) -> tuple[list[ConversationMessage], int]:
    """按预算裁剪待摘要历史。

    Args:
        older: 待摘要的历史
        budget: 摘要请求可用的输入 token 上限

    Returns:
        (用于摘要的历史, 被丢弃的轮组数)；未超预算时原样返回
    """
    if budget <= 0 or estimate_message_tokens(older) <= budget:
        return older, 0

    # 逐级降级，优先保留更多轮次：截断工具结果 → 省略工具结果 → 仅纯文本
    degraded = older
    for level, transform in enumerate(
        (_truncate_tool_results, _omit_tool_results, _text_only), start=1
    ):
        degraded = transform(degraded)
        if estimate_message_tokens(degraded) <= budget:
            log.info(
                "Summary request degraded to level %d to fit %d tokens", level, budget
            )
            return degraded, 0

    return _drop_oldest_groups(degraded, budget)


def _drop_oldest_groups(
    messages: list[ConversationMessage],
    budget: int,
) -> tuple[list[ConversationMessage], int]:
    """从第二组开始丢弃最旧轮次，直到满足预算或只剩一组。"""
    groups = _group_messages_by_turn(messages)
    if len(groups) <= MIN_SUMMARY_GROUPS:
        return messages, 0

    # 按组预先估算并做前缀和，避免每丢一组就全量重估（O(n²) 会在大历史下
    # 阻塞事件循环数秒以上）。
    group_tokens = [estimate_message_tokens(group) for group in groups]
    total = sum(group_tokens)
    head_tokens = group_tokens[0]
    remaining = total - head_tokens
    rest_count = len(groups) - 1
    drop_index = 1
    dropped = 0
    while rest_count - dropped > 1 and head_tokens + remaining > budget:
        remaining -= group_tokens[drop_index]
        drop_index += 1
        dropped += 1

    if dropped == 0:
        return messages, 0

    log.warning(
        "Summary request trimmed %d oldest turn group(s) to fit %d tokens",
        dropped,
        budget,
    )
    kept_groups = [groups[0], *groups[drop_index:]]
    return [msg for group in kept_groups for msg in group], dropped


def _truncate_tool_results(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """把过长的工具结果截断为首尾各一半。"""
    result: list[ConversationMessage] = []
    any_changed = False
    for msg in messages:
        new_blocks: list[ContentBlock] = []
        changed = False
        for block in msg.content:
            if isinstance(block, ToolResultBlock):
                if isinstance(block.content, str):
                    clipped = _clip_text(block.content)
                    if clipped != block.content:
                        changed = True
                        new_blocks.append(ToolResultBlock(
                            tool_use_id=block.tool_use_id,
                            content=clipped,
                            is_error=block.is_error,
                        ))
                        continue
                elif isinstance(block.content, list):
                    inner_changed = False
                    new_inner: list[ContentBlock] = []
                    for inner in block.content:
                        if isinstance(inner, TextBlock):
                            clipped = _clip_text(inner.text)
                            if clipped != inner.text:
                                inner_changed = True
                                new_inner.append(TextBlock(text=clipped))
                                continue
                        new_inner.append(inner)
                    if inner_changed:
                        changed = True
                        new_blocks.append(ToolResultBlock(
                            tool_use_id=block.tool_use_id,
                            content=new_inner,
                            is_error=block.is_error,
                        ))
                        continue
            new_blocks.append(block)
        if changed:
            any_changed = True
            result.append(msg.model_copy(update={"content": new_blocks}))
        else:
            result.append(msg)
    return result if any_changed else messages


def _omit_tool_results(
    messages: list[ConversationMessage],
) -> list[ConversationMessage]:
    """丢弃工具结果正文，只保留占位文本。"""
    result: list[ConversationMessage] = []
    any_changed = False
    for msg in messages:
        new_blocks: list[ContentBlock] = []
        changed = False
        for block in msg.content:
            if isinstance(block, ToolResultBlock) and block.content != OMITTED_TOOL_RESULT:
                changed = True
                new_blocks.append(ToolResultBlock(
                    tool_use_id=block.tool_use_id,
                    content=OMITTED_TOOL_RESULT,
                    is_error=block.is_error,
                ))
                continue
            new_blocks.append(block)
        if changed:
            any_changed = True
            result.append(msg.model_copy(update={"content": new_blocks}))
        else:
            result.append(msg)
    return result if any_changed else messages


def _text_only(messages: list[ConversationMessage]) -> list[ConversationMessage]:
    """只保留纯文本块，丢弃工具调用、工具结果与 thinking。"""
    result: list[ConversationMessage] = []
    any_changed = False
    for msg in messages:
        text_blocks: list[ContentBlock] = [
            block for block in msg.content
            if isinstance(block, TextBlock) and block.text.strip()
        ]
        if len(text_blocks) != len(msg.content) or not text_blocks:
            any_changed = True
        if not text_blocks:
            continue
        if len(text_blocks) == len(msg.content):
            result.append(msg)
        else:
            result.append(msg.model_copy(update={"content": text_blocks}))
    if not any_changed:
        return messages
    return _ensure_message_alternation(result)


def _clip_text(text: str, limit: int = TRANSCRIPT_CLIP) -> str:
    """把长文本裁剪为首尾各一半，中间标注省略字符数。"""
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n[… {omitted} characters omitted …]\n{text[-half:]}"
