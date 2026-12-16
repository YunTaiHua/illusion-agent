"""
压缩计划：为摘要请求裁剪历史，保证请求本身不超窗口。

修复后的全压缩会把大量历史一次性交给摘要模型；如果历史本身接近窗口上限，
摘要请求会先触发 prompt-too-long，压缩永远无法完成。这里按 token 预算从第二组
开始丢弃最旧的轮次，保留第一组（通常是上一版摘要或用户的初始请求）。
"""

from __future__ import annotations

import logging

from illusion.engine.messages import ConversationMessage
from illusion.services.compact.message_ops import _group_messages_by_turn
from illusion.services.compact.token_utils import estimate_message_tokens

log = logging.getLogger(__name__)

# 摘要请求至少保留的轮组数（第一组 + 最近一组）。
MIN_SUMMARY_GROUPS = 2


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

    groups = _group_messages_by_turn(older)
    if len(groups) <= MIN_SUMMARY_GROUPS:
        return older, 0

    head = groups[0]
    rest = groups[1:]
    dropped = 0
    while len(rest) > 1:
        candidate = [msg for group in [head, *rest] for msg in group]
        if estimate_message_tokens(candidate) <= budget:
            break
        rest = rest[1:]
        dropped += 1

    if dropped:
        log.warning(
            "Summary request trimmed %d oldest turn group(s) to fit %d tokens",
            dropped,
            budget,
        )
    return [msg for group in [head, *rest] for msg in group], dropped
