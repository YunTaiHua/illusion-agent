"""Import regression tests for swarm startup."""

from __future__ import annotations

import subprocess
import sys


def test_create_default_tool_registry_imports_cleanly():
    """Test that creating the tool registry doesn't fail with the new simplified swarm module."""
    # 冷启动必须在干净解释器验证；不能清空当前进程的模块，造成测试所持
    # 类型、ContextVar 和工作树 lease 与重新导入的模块分裂为两份。
    code = (
        "from illusion.tools import create_default_tool_registry;"
        "r=create_default_tool_registry();"
        "assert all(r.get(n) is not None for n in ('bash','agent','send_message'));"
        "assert r.get('team_create') is None and r.get('team_delete') is None"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True, timeout=30)


def test_swarm_module_exports():
    """Test that the swarm module exports the expected API."""
    from illusion.swarm import (
        AgentAbortController,
        AgentExecutionContext,
        AgentResult,
        AgentSpawnConfig,
        TaskNotification,
        TeammateMessage,
    )

    # Verify types exist
    assert AgentAbortController is not None
    assert AgentExecutionContext is not None
    assert AgentResult is not None
    assert AgentSpawnConfig is not None
    assert TaskNotification is not None
    assert TeammateMessage is not None


def test_task_notification_roundtrip():
    """Test that TaskNotification can be serialized and deserialized."""
    from illusion.swarm import TaskNotification, format_task_notification, parse_task_notification

    original = TaskNotification(
        task_id="agent-123",
        status="completed",
        summary="Agent 'researcher' completed",
        result="Found 3 files matching the pattern.",
        usage={
            "total_tokens": 1500,
            "tool_uses": 5,
            "duration_ms": 3000,
        },
    )

    xml = format_task_notification(original)
    parsed = parse_task_notification(xml)

    assert parsed.task_id == original.task_id
    assert parsed.status == original.status
    assert parsed.summary == original.summary
    assert parsed.result == original.result
    assert parsed.usage == original.usage
