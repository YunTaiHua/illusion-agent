"""会话引擎级执行进度 sink 测试。"""

from __future__ import annotations

import json

import pytest

from illusion.services.execution_events import read_events
from illusion.ui.execution_progress import (
    add_execution_progress_listener,
    attach_execution_progress,
    flush_execution_progress,
)


class _Engine:
    """仅承载进度属性的轻量引擎桩。"""


@pytest.mark.asyncio
async def test_sink_persists_progress_and_final_result(tmp_path):
    engine = _Engine()
    attach_execution_progress(engine, tmp_path)
    seen: list[tuple[str, str, str]] = []

    async def listener(tool_id: str, message: str, progress_type: str) -> None:
        seen.append((tool_id, message, progress_type))

    # 监听器按会话目录共享，即使 sink 来自另一引擎也能收到
    add_execution_progress_listener(tmp_path, listener)

    await engine.progress_sink("tool-1", "thinking...", "thinking")
    await engine.progress_sink(
        "tool-1",
        json.dumps({"output": "final answer", "is_error": False}),
        "agent_final",
    )
    await flush_execution_progress(engine)

    events = read_events(tmp_path, "tool-1")
    assert [event["type"] for event in events] == ["progress", "result"]
    assert events[0]["progress_type"] == "thinking"
    assert events[1]["output"] == "final answer"
    assert seen == [
        ("tool-1", "thinking...", "thinking"),
        ("tool-1", json.dumps({"output": "final answer", "is_error": False}), "agent_final"),
    ]
