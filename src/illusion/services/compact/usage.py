"""
上下文用量快照。

真实用量与本地估算分开记录：最后一次 API 调用的 context_size 作为锚点，
其后新增的消息按校准比例折算；没有锚点时整段估算按比例放大。比例来自
provider 实测与本地估算的比值，用来吸收 tokenizer 与序列化差异。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from illusion.api.usage import UsageSnapshot
from illusion.engine.messages import (
    ConversationMessage,
    MediaBlock,
    ToolResultBlock,
)
from illusion.services.compact.token_utils import estimate_message_tokens
from illusion.services.token_estimation import estimate_tokens

# 无实测数据时的初始保守系数，以及参与校准的合理区间。
DEFAULT_ESTIMATE_RATIO = 1.25
MIN_ESTIMATE_RATIO = 0.3
MAX_ESTIMATE_RATIO = 3.0
# 校准比例采用滑动平均，避免单次异常 usage 让显示值跳变。
RATIO_SMOOTHING = 0.5


@dataclass
class MediaUsage:
    """会话中的媒体占用。"""

    count: int = 0
    bytes: int = 0


@dataclass
class ContextUsage:
    """一次上下文用量快照。"""

    measured_tokens: int = 0
    estimated_tokens: int = 0
    total_tokens: int = 0
    system_tokens: int = 0
    tools_tokens: int = 0
    message_tokens: int = 0
    media: MediaUsage = field(default_factory=MediaUsage)
    confidence: Literal["measured", "estimated", "mixed"] = "estimated"
    trigger_tokens: int = 0
    context_window: int = 0
    estimate_ratio: float = DEFAULT_ESTIMATE_RATIO

    def to_payload(self) -> dict[str, Any]:
        """转换为协议字段，供状态载荷与命令输出复用。"""
        return {
            "context_trigger": self.trigger_tokens,
            "context_confidence": self.confidence,
            "context_breakdown": {
                "system": self.system_tokens,
                "tools": self.tools_tokens,
                "messages": self.message_tokens,
            },
            "context_media_count": self.media.count,
            "context_media_bytes": self.media.bytes,
        }


def collect_media_usage(messages: list[ConversationMessage]) -> MediaUsage:
    """统计消息中的媒体数量与字节数（base64 长度折算为原始字节）。"""
    usage = MediaUsage()
    for msg in messages:
        for block in msg.content:
            if isinstance(block, MediaBlock):
                _add_media(usage, block)
            elif isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                for inner in block.content:
                    if isinstance(inner, MediaBlock):
                        _add_media(usage, inner)
    return usage


def _add_media(usage: MediaUsage, block: MediaBlock) -> None:
    usage.count += 1
    usage.bytes += len(block.data) * 3 // 4


def build_context_usage(
    messages: list[ConversationMessage],
    *,
    system_prompt: str = "",
    tools_tokens: int = 0,
    context_window: int = 0,
    trigger_tokens: int = 0,
    last_usage: UsageSnapshot | None = None,
    anchor_count: int = 0,
    ratio: float = DEFAULT_ESTIMATE_RATIO,
) -> ContextUsage:
    """构建上下文用量快照。

    Args:
        messages: 当前历史
        system_prompt: 当前系统提示词
        tools_tokens: 工具定义序列化后的估算
        context_window: 上下文窗口
        trigger_tokens: 自动压缩阈值
        last_usage: 最后一次 API 调用的真实用量
        anchor_count: 该次调用对应的消息游标
        ratio: 本地估算到 provider 用量的校准比例
    """
    message_tokens = estimate_message_tokens(messages)
    media = collect_media_usage(messages)

    if last_usage is None and message_tokens <= 0:
        # 没有任何对话内容（新会话）：不估算尚未发送的系统提示与工具定义，
        # 上下文占用保持为 0，浮层只展示窗口汇总。
        return ContextUsage(
            confidence="estimated",
            trigger_tokens=trigger_tokens,
            context_window=context_window,
            estimate_ratio=ratio,
        )

    system_tokens = estimate_tokens(system_prompt) if system_prompt else 0

    if last_usage is not None:
        new_messages = messages[anchor_count:]
        increment = estimate_message_tokens(new_messages) if new_messages else 0
        estimated = int(increment * ratio)
        total = last_usage.context_size + estimated
        confidence: Literal["measured", "estimated", "mixed"] = (
            "mixed" if increment > 0 else "measured"
        )
        measured = last_usage.context_size
    else:
        estimated = int((message_tokens + system_tokens + tools_tokens) * ratio)
        total = estimated
        measured = 0
        confidence = "estimated"

    return ContextUsage(
        measured_tokens=measured,
        estimated_tokens=estimated,
        total_tokens=max(0, total),
        system_tokens=system_tokens,
        tools_tokens=tools_tokens,
        message_tokens=message_tokens,
        media=media,
        confidence=confidence,
        trigger_tokens=trigger_tokens,
        context_window=context_window,
        estimate_ratio=ratio,
    )


def update_estimate_ratio(current: float, measured: int, estimated: int) -> float:
    """根据一次实测结果更新校准比例；异常比值不参与校准。"""
    if measured <= 0 or estimated <= 0:
        return current
    ratio = measured / estimated
    if ratio < MIN_ESTIMATE_RATIO or ratio > MAX_ESTIMATE_RATIO:
        return current
    return current * (1 - RATIO_SMOOTHING) + ratio * RATIO_SMOOTHING
