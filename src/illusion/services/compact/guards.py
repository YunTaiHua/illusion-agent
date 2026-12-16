"""
压缩结果校验。

压缩失败有两种形态需要拦截：一是没有可压缩的历史（摘要请求退化为只发送压缩提示，
模型会编造与对话无关的摘要）；二是压缩没有真正减少占用（摘要比被替换的内容还长）。
两者都会让调用方把"未压缩"当成成功，进而反复触发压缩。
"""

from __future__ import annotations

import re
from collections import deque

from illusion.engine.messages import (
    ConversationMessage,
    TextBlock,
    ToolUseBlock,
)

# 压缩后占用必须降到压缩前的该比例以下，否则视为无效压缩。
MIN_COMPACT_SAVING_RATIO = 0.95

# 可从工具入参中提取的标识字段：路径、命令、检索词等会被摘要原样引用。
_ANCHOR_INPUT_KEYS = (
    "file_path",
    "path",
    "command",
    "pattern",
    "url",
    "glob",
    "query",
    "prompt",
)

# 连续 ASCII 标识（路径、标识符、命令片段），用于判断摘要是否真的覆盖了历史。
_ANCHOR_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\\:-]{7,}")
# 连续中文片段：整句不要求原样命中，按滑窗取片段作为锚点。
_CJK_RUN_PATTERN = re.compile(r"[\u4e00-\u9fff]{4,}")
_CJK_WINDOW = 6
_CJK_STEP = 3
_MIN_CJK_ANCHOR_LENGTH = 4

_MIN_ANCHOR_LENGTH = 8
_ANCHOR_HEAD_LIMIT = 100
_ANCHOR_TAIL_LIMIT = 100


def has_meaningful_saving(pre_tokens: int, post_tokens: int) -> bool:
    """压缩后的占用是否显著低于压缩前。"""
    if pre_tokens <= 0:
        return False
    return post_tokens <= int(pre_tokens * MIN_COMPACT_SAVING_RATIO)


def summary_covers_history(
    summary: str,
    messages: list[ConversationMessage],
) -> bool:
    """摘要是否覆盖了被压缩的历史。

    从历史中提取路径、命令、标识符等锚点，要求摘要至少命中一个。历史里没有
    可提取锚点时不做限制，避免对纯对话场景误判。

    Args:
        summary: 模型生成的摘要文本
        messages: 被摘要替换的历史消息

    Returns:
        bool: 摘要是否覆盖历史
    """
    anchors = _extract_anchors(messages)
    if not anchors:
        return True
    lowered = summary.casefold()
    return any(anchor.casefold() in lowered for anchor in anchors)


def _extract_anchors(messages: list[ConversationMessage]) -> list[str]:
    """提取历史中的标识锚点，兼顾最早与最近的内容。"""
    head: list[str] = []
    tail: deque[str] = deque(maxlen=_ANCHOR_TAIL_LIMIT)
    seen: set[str] = set()

    def add(value: str, min_length: int = _MIN_ANCHOR_LENGTH) -> None:
        value = value.strip()
        if len(value) < min_length or value in seen:
            return
        seen.add(value)
        if len(head) < _ANCHOR_HEAD_LIMIT:
            head.append(value)
        else:
            tail.append(value)

    for msg in messages:
        for block in msg.content:
            if isinstance(block, TextBlock):
                for match in _ANCHOR_PATTERN.findall(block.text):
                    add(match)
                for anchor in _cjk_anchors(block.text):
                    add(anchor, min_length=_MIN_CJK_ANCHOR_LENGTH)
            elif isinstance(block, ToolUseBlock):
                for key in _ANCHOR_INPUT_KEYS:
                    value = block.input.get(key)
                    if isinstance(value, str):
                        add(value)

    return head + list(tail)


def _cjk_anchors(text: str) -> list[str]:
    """从连续中文片段提取锚点：短句整段，长句按滑窗取片段。

    整句原样命中对中文摘要过于苛刻（措辞常被改写），滑窗片段既能证明摘要
    覆盖了历史，又允许模型改写描述。
    """
    anchors: list[str] = []
    for run in _CJK_RUN_PATTERN.findall(text):
        if len(run) <= _CJK_WINDOW:
            anchors.append(run)
            continue
        for start in range(0, len(run) - _CJK_WINDOW + 1, _CJK_STEP):
            anchors.append(run[start:start + _CJK_WINDOW])
    return anchors
