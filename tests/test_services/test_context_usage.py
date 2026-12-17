"""上下文用量快照测试。"""

from __future__ import annotations

from illusion.api.usage import UsageSnapshot
from illusion.engine.messages import (
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ToolResultBlock,
)
from illusion.services.compact.usage import (
    DEFAULT_ESTIMATE_RATIO,
    build_context_usage,
    update_estimate_ratio,
)


def test_usage_with_anchor_and_increment():
    """有真实锚点时只对增量做校准，置信度为 mixed。"""
    messages = [ConversationMessage.from_user_text("x" * 400)]
    usage = UsageSnapshot(
        input_tokens=100,
        output_tokens=50,
        cache_read_input_tokens=1000,
        cache_creation_input_tokens=0,
    )

    result = build_context_usage(
        messages,
        system_prompt="system",
        tools_tokens=10,
        context_window=200_000,
        trigger_tokens=167_000,
        last_usage=usage,
        anchor_count=0,
        ratio=1.0,
    )

    assert result.measured_tokens == 1150
    assert result.estimated_tokens == 100
    assert result.total_tokens == 1250
    assert result.confidence == "mixed"


def test_usage_without_anchor_includes_system_and_tools():
    """无锚点时把系统提示与工具定义计入估算。"""
    messages = [ConversationMessage.from_user_text("x" * 400)]

    result = build_context_usage(
        messages,
        system_prompt="y" * 400,
        tools_tokens=100,
        context_window=200_000,
        trigger_tokens=167_000,
        ratio=1.0,
    )

    assert result.measured_tokens == 0
    assert result.system_tokens == 100
    assert result.message_tokens == 100
    assert result.total_tokens == 300
    assert result.confidence == "estimated"


def test_usage_counts_media_blocks():
    """媒体数量与字节数计入统计。"""
    messages = [
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(
                    tool_use_id="t1",
                    content=[
                        TextBlock(text="shot"),
                        MediaBlock(
                            file_path="/tmp/a.png",
                            media_type="image/png",
                            data="abcdefgh",
                        ),
                    ],
                    is_error=False,
                )
            ],
        )
    ]

    result = build_context_usage(messages, ratio=1.0)

    assert result.media.count == 1
    assert result.media.bytes == 6


def test_update_estimate_ratio_smoothing_and_bounds():
    """比例按滑动平均更新，异常比值不参与校准。"""
    assert update_estimate_ratio(1.0, 2000, 1000) == 1.5
    assert update_estimate_ratio(DEFAULT_ESTIMATE_RATIO, 0, 1000) == DEFAULT_ESTIMATE_RATIO
    assert update_estimate_ratio(DEFAULT_ESTIMATE_RATIO, 100_000, 1) == DEFAULT_ESTIMATE_RATIO


def test_usage_is_zero_before_any_conversation():
    """新会话没有对话内容：不估算尚未发送的系统提示与工具定义，占用为 0。"""
    result = build_context_usage(
        [],
        system_prompt="x" * 4000,
        tools_tokens=1000,
        context_window=200_000,
        trigger_tokens=167_000,
        ratio=1.25,
    )

    assert result.total_tokens == 0
    assert result.estimated_tokens == 0
    assert result.system_tokens == 0
    assert result.tools_tokens == 0
    assert result.message_tokens == 0
    assert result.confidence == "estimated"
    assert result.context_window == 200_000
    assert result.trigger_tokens == 167_000
