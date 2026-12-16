"""媒体预算与媒体 token 估算测试。"""

from __future__ import annotations

from illusion.engine.messages import (
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ToolResultBlock,
)
from illusion.services.compact.media_budget import (
    DEFAULT_MEDIA_TOKENS,
    KEEP_RECENT_MEDIA,
    MAX_MEDIA_BYTES,
    enforce_media_budget,
    estimate_media_tokens,
)


def _image(size: int, path: str = "/tmp/shot.jpg") -> MediaBlock:
    return MediaBlock(
        file_path=path,
        media_type="image/jpeg",
        data="",
        metadata={"size": size},
    )


def _message(*blocks) -> ConversationMessage:
    return ConversationMessage(role="user", content=list(blocks))


def test_estimate_media_tokens_prefers_pixel_area():
    """有宽高时按像素面积折算。"""
    block = _image(size=100_000)
    block.metadata["width"] = 1280
    block.metadata["height"] = 720

    assert estimate_media_tokens(block) == 1229


def test_estimate_media_tokens_falls_back_to_bytes():
    """无宽高时按字节数折算，并落在合理区间内。"""
    small = _image(size=10_000)
    large = _image(size=1_000_000)

    assert estimate_media_tokens(small) == 1_200
    assert estimate_media_tokens(large) == 8_000
    assert estimate_media_tokens(MediaBlock(file_path="", media_type="image/jpeg")) == DEFAULT_MEDIA_TOKENS


def test_enforce_media_budget_strips_oldest_media():
    """超过字节预算时从最旧的媒体开始剥离，并保留最近若干张。"""
    messages: list[ConversationMessage] = []
    for index in range(5):
        messages.append(_message(_image(size=3 * 1024 * 1024, path=f"/tmp/{index}.jpg")))

    stripped_messages, stripped = enforce_media_budget(messages)

    assert stripped == min(2, 5 - KEEP_RECENT_MEDIA)
    assert stripped_messages is not messages
    assert isinstance(stripped_messages[0].content[0], TextBlock)
    assert "/tmp/0.jpg" in stripped_messages[0].content[0].text
    # 最近 3 张保持原样
    for message in stripped_messages[-3:]:
        assert isinstance(message.content[0], MediaBlock)


def test_enforce_media_budget_is_noop_within_budget():
    """未超预算时返回原列表。"""
    messages = [_message(_image(size=1024))]

    stripped_messages, stripped = enforce_media_budget(messages, max_bytes=MAX_MEDIA_BYTES)

    assert stripped == 0
    assert stripped_messages is messages


def test_enforce_media_budget_handles_tool_result_media():
    """工具结果内部的媒体同样参与预算。"""
    block = _image(size=5 * 1024 * 1024)
    messages = [
        _message(ToolResultBlock(tool_use_id="t1", content=[TextBlock(text="shot"), block], is_error=False)),
        _message(_image(size=4 * 1024 * 1024, path="/tmp/new.jpg")),
    ]

    stripped_messages, stripped = enforce_media_budget(
        messages, max_bytes=5 * 1024 * 1024, keep_recent=1
    )

    assert stripped == 1
    tool_result = stripped_messages[0].content[0]
    assert isinstance(tool_result, ToolResultBlock)
    assert isinstance(tool_result.content[0], TextBlock)
    assert isinstance(tool_result.content[1], TextBlock)


def test_tool_result_content_keeps_media_dimensions():
    """工具结果元数据中的宽高写入 MediaBlock，供像素估算使用。"""
    from illusion.engine.messages import _build_tool_result_content

    content = _build_tool_result_content(
        "shot",
        {
            "media_category": "image",
            "media_type": "image/jpeg",
            "media_data": "",
            "media_size": 1024,
            "media_width": 800,
            "media_height": 600,
        },
    )

    assert isinstance(content, list)
    media = content[1]
    assert isinstance(media, MediaBlock)
    assert media.metadata["width"] == 800
    assert media.metadata["height"] == 600


def test_persist_media_writes_session_file(tmp_path):
    """截图写入会话媒体目录，文件名使用工具调用 ID。"""
    from illusion.tools.base import ToolExecutionContext
    from illusion.tools.browser_tools import _persist_media

    context = ToolExecutionContext(
        cwd=tmp_path,
        metadata={"session_id": "s1", "tool_use_id": "t1"},
    )

    path = _persist_media(b"jpeg-bytes", "image/jpeg", context, root=tmp_path)

    assert path is not None
    assert path == tmp_path / "s1" / "t1.jpg"
    assert path.read_bytes() == b"jpeg-bytes"


def test_persist_media_sanitizes_identifiers(tmp_path):
    """路径分隔与点号被清洗，写入不会逃出媒体根目录。"""
    from illusion.tools.base import ToolExecutionContext
    from illusion.tools.browser_tools import _persist_media

    context = ToolExecutionContext(
        cwd=tmp_path,
        metadata={"session_id": "../evil", "tool_use_id": "../../x"},
    )

    path = _persist_media(b"d", "image/png", context, root=tmp_path)

    assert path is not None
    assert path.is_relative_to(tmp_path)
    assert path.parent.name == "evil"
    assert path.name == "x.png"

