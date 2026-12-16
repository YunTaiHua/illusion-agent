"""
媒体预算：按字节估算图片 token，并在超预算时剥离最旧的媒体。

图片的 token 开销取决于分辨率，固定值在不同截图上偏差很大；base64 字节则是
请求体大小的直接来源，网关的 payload 限制与 token 上限并不等价。两者都需要
单独计量。
"""

from __future__ import annotations

import math

from illusion.engine.messages import (
    ContentBlock,
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ToolResultBlock,
)

# 单张图片的 token 估算区间与兜底值。
MIN_MEDIA_TOKENS = 1_200
MAX_MEDIA_TOKENS = 8_000
DEFAULT_MEDIA_TOKENS = 2_000
# 按原始字节折算 token 的系数（压缩后的 JPEG 约 64 字节/token）。
BYTES_PER_TOKEN = 64

# 历史媒体的字节上限；超出后从最旧的开始剥离。
MAX_MEDIA_BYTES = 8 * 1024 * 1024
# 剥离时至少保留的最近媒体数量。
KEEP_RECENT_MEDIA = 3


def estimate_media_tokens(block: MediaBlock) -> int:
    """估算单张媒体的 token 数：优先按像素面积，其次按字节数。"""
    width = _positive_int(block.metadata.get("width"))
    height = _positive_int(block.metadata.get("height"))
    if width and height:
        return _clamp(math.ceil(width * height / 750))

    size = _positive_int(block.metadata.get("size"))
    if not size and block.data:
        size = len(block.data) * 3 // 4
    if size:
        return _clamp(size // BYTES_PER_TOKEN)
    return DEFAULT_MEDIA_TOKENS


def collect_media_blocks(
    messages: list[ConversationMessage],
) -> list[tuple[int, int, int | None, MediaBlock]]:
    """按出现顺序收集媒体块及其位置 (消息索引, 块索引, 内层索引)。"""
    found: list[tuple[int, int, int | None, MediaBlock]] = []
    for msg_index, msg in enumerate(messages):
        for block_index, block in enumerate(msg.content):
            if isinstance(block, MediaBlock):
                found.append((msg_index, block_index, None, block))
            elif isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                for inner_index, inner in enumerate(block.content):
                    if isinstance(inner, MediaBlock):
                        found.append((msg_index, block_index, inner_index, inner))
    return found


def enforce_media_budget(
    messages: list[ConversationMessage],
    *,
    max_bytes: int = MAX_MEDIA_BYTES,
    keep_recent: int = KEEP_RECENT_MEDIA,
) -> tuple[list[ConversationMessage], int]:
    """媒体字节超预算时剥离最旧的媒体，返回新列表与剥离数量。

    无变化时返回原列表，调用方可用 identity 判断是否发生了剥离。
    """
    blocks = collect_media_blocks(messages)
    if not blocks:
        return messages, 0

    total_bytes = sum(_media_bytes(block) for *_, block in blocks)
    if total_bytes <= max_bytes:
        return messages, 0

    removable = max(0, len(blocks) - max(0, keep_recent))
    clear_positions: set[tuple[int, int, int | None]] = set()
    remaining = total_bytes
    for message_index, block_index, inner_index, block in blocks:
        if remaining <= max_bytes or len(clear_positions) >= removable:
            break
        clear_positions.add((message_index, block_index, inner_index))
        remaining -= _media_bytes(block)

    if not clear_positions:
        return messages, 0

    return _replace_media_with_placeholders(messages, clear_positions), len(clear_positions)


def _replace_media_with_placeholders(
    messages: list[ConversationMessage],
    clear_positions: set[tuple[int, int, int | None]],
) -> list[ConversationMessage]:
    result: list[ConversationMessage] = []
    for msg_index, msg in enumerate(messages):
        new_blocks: list[ContentBlock] = []
        changed = False
        for block_index, block in enumerate(msg.content):
            if isinstance(block, MediaBlock) and (msg_index, block_index, None) in clear_positions:
                new_blocks.append(TextBlock(text=_placeholder(block)))
                changed = True
                continue
            if isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                new_inner: list[ContentBlock] = []
                inner_changed = False
                for inner_index, inner in enumerate(block.content):
                    position = (msg_index, block_index, inner_index)
                    if isinstance(inner, MediaBlock) and position in clear_positions:
                        new_inner.append(TextBlock(text=_placeholder(inner)))
                        inner_changed = True
                    else:
                        new_inner.append(inner)
                if inner_changed:
                    new_blocks.append(ToolResultBlock(
                        tool_use_id=block.tool_use_id,
                        content=new_inner,
                        is_error=block.is_error,
                    ))
                    changed = True
                    continue
            new_blocks.append(block)
        result.append(msg.model_copy(update={"content": new_blocks}) if changed else msg)
    return result


def _placeholder(block: MediaBlock) -> str:
    return f"[image: {block.file_path}, {block.media_type}]"


def _media_bytes(block: MediaBlock) -> int:
    size = _positive_int(block.metadata.get("size"))
    if size:
        return size
    return len(block.data) * 3 // 4


def _positive_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    return 0


def _clamp(value: int) -> int:
    return max(MIN_MEDIA_TOKENS, min(MAX_MEDIA_TOKENS, value))
