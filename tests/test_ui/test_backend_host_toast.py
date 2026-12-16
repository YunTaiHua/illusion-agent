"""压缩状态提示的 toast 路由测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from illusion.engine.stream_events import CompactionStatusEvent, StatusEvent
from illusion.ui.backend_host import ReactBackendHost


def _make_host() -> ReactBackendHost:
    """绕过完整初始化，只保留事件渲染所需的最小状态。"""
    host = ReactBackendHost.__new__(ReactBackendHost)
    host._emit = AsyncMock()
    # 无 bundle 时压缩完成事件只发 toast，不推送状态快照
    host._bundle = None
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


@pytest.mark.asyncio
async def test_compaction_status_emits_indicator_event_and_toast():
    """压缩生命周期同时下发结构化状态（驱动指示器）与 toast。"""
    host = _make_host()
    render = await host._make_render_event()

    await render(CompactionStatusEvent(stage="started", message="正在压缩上下文…"))

    events = [call.args[0] for call in host._emit.await_args_list]
    assert [event.type for event in events] == ["web_compaction_status", "toast"]
    assert events[0].compaction_status["stage"] == "started"
    assert events[0].compaction_status["message"] == "正在压缩上下文…"
    assert events[1].toast["kind"] == "compact"
    assert events[1].toast["body"] == "正在压缩上下文…"


@pytest.mark.asyncio
async def test_compaction_finished_carries_token_counts():
    """结束事件携带压缩前后的占用，供状态与提示复用。"""
    host = _make_host()
    render = await host._make_render_event()

    await render(CompactionStatusEvent(
        stage="finished",
        message="压缩完成",
        before_tokens=1_000,
        after_tokens=100,
    ))

    status = host._emit.await_args_list[0].args[0]
    assert status.compaction_status["stage"] == "finished"
    assert status.compaction_status["before_tokens"] == 1_000
    assert status.compaction_status["after_tokens"] == 100


@pytest.mark.asyncio
async def test_compaction_failed_toast_is_persistent():
    """失败/熔断提示常驻直到手动关闭，其余级别自动消失。"""
    host = _make_host()
    render = await host._make_render_event()

    await render(CompactionStatusEvent(stage="failed", message="压缩失败", level="error"))
    failed_toast = host._emit.await_args_list[1].args[0].toast
    assert failed_toast["persistent"] is True
    assert failed_toast["level"] == "error"

    host._emit.reset_mock()
    await render(CompactionStatusEvent(stage="finished", message="压缩完成"))
    info_toast = host._emit.await_args_list[1].args[0].toast
    assert info_toast["persistent"] is False
