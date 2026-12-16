"""压缩状态提示的 toast 路由测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from illusion.engine.stream_events import StatusEvent
from illusion.ui.backend_host import ReactBackendHost


def _make_host() -> ReactBackendHost:
    """绕过完整初始化，只保留事件渲染所需的最小状态。"""
    host = ReactBackendHost.__new__(ReactBackendHost)
    host._emit = AsyncMock()
    return host


@pytest.mark.asyncio
async def test_compact_status_event_routes_to_toast():
    """压缩状态事件走 toast，不写入主聊天转录。"""
    host = _make_host()
    render = await host._make_render_event()

    await render(StatusEvent(
        message="上下文压缩完成：1,000 → 100 tokens（100% → 10%）",
        presentation="toast",
        level="warning",
    ))

    event = host._emit.await_args.args[0]
    assert event.type == "toast"
    assert event.toast["kind"] == "compact"
    assert event.toast["level"] == "warning"
    assert event.toast["body"].startswith("上下文压缩完成")
    assert event.toast["play_sound"] is False


@pytest.mark.asyncio
async def test_plain_status_event_stays_in_transcript():
    """普通状态事件仍按转录系统消息展示。"""
    host = _make_host()
    render = await host._make_render_event()

    await render(StatusEvent(message="普通状态"))

    event = host._emit.await_args.args[0]
    assert event.type == "transcript_item"
    assert event.item.text == "普通状态"
