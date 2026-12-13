"""TaskOutputTool 单元测试。

注：TaskCreateTool/TaskGetTool/TaskListTool/TaskUpdateTool 已删除，
TodoWrite 与后台 task 记录之间不再有同步层。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from illusion.tasks.manager import get_task_manager
from illusion.tools.base import ToolExecutionContext
from illusion.tools.task_output_tool import TaskOutputTool, TaskOutputToolInput


@pytest.mark.asyncio
async def test_task_output_tool_reads_existing_task(tmp_path: Path, monkeypatch):
    """TaskOutputTool 能读取已存在任务的输出。"""
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    # 直接通过 manager 创建任务，不再依赖 TaskCreateTool
    record = await manager.create_shell_task(
        description="test task",
        cwd=str(tmp_path),
        command="printf 'hello'",
    )
    # 等待任务完成
    await asyncio.wait_for(manager._waiters[record.id], timeout=5)  # type: ignore[attr-defined]

    context = ToolExecutionContext(cwd=tmp_path)
    tool = TaskOutputTool()
    result = await tool.execute(TaskOutputToolInput(task_id=record.id), context)
    assert "hello" in result.output
    assert "Status: completed" in result.output
    assert result.metadata["exit_code"] == 0


@pytest.mark.asyncio
async def test_running_agent_with_empty_output_returns_status(tmp_path, monkeypatch):
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    record = get_task_manager().register_in_process_agent_task(description="review", cwd=tmp_path)
    result = await TaskOutputTool().execute(
        TaskOutputToolInput(task_id=record.id), ToolExecutionContext(cwd=tmp_path),
    )
    assert "Status: running" in result.output
    assert "still running" in result.output
    assert result.metadata["running"] is True
    assert not result.is_error


@pytest.mark.asyncio
async def test_stopped_task_output_reports_user_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    record = manager.register_in_process_agent_task(description="review", cwd=tmp_path)
    await manager.stop_task(record.id)
    result = await TaskOutputTool().execute(
        TaskOutputToolInput(task_id=record.id), ToolExecutionContext(cwd=tmp_path),
    )
    assert "Status: killed" in result.output
    assert "Stopped by the user" in result.output
    assert result.metadata["termination_reason"] == "user_stop"


@pytest.mark.asyncio
async def test_failed_agent_retains_error_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    record = manager.register_in_process_agent_task(description="review", cwd=tmp_path)
    manager.complete_in_process_agent(record.id, success=False, reason="timeout", detail="Agent inactivity timeout")
    result = await TaskOutputTool().execute(
        TaskOutputToolInput(task_id=record.id), ToolExecutionContext(cwd=tmp_path),
    )
    assert "Status: failed" in result.output
    assert "Agent inactivity timeout" in result.output
    assert result.metadata["termination_reason"] == "timeout"


@pytest.mark.asyncio
async def test_max_bytes_applies_to_in_memory_result(tmp_path, monkeypatch):
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    record = manager.register_in_process_agent_task(description="review", cwd=tmp_path)
    manager.complete_in_process_agent(record.id, success=True, result="开始" * 100 + "结尾")
    result = await TaskOutputTool().execute(
        TaskOutputToolInput(task_id=record.id, max_bytes=12), ToolExecutionContext(cwd=tmp_path),
    )
    output = result.output.split("Output:\n", 1)[1]
    assert len(output.encode("utf-8")) <= 12
    assert output.endswith("结尾")


@pytest.mark.asyncio
async def test_pending_task_output_is_not_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    record = get_task_manager().create_pending_task(subject="review", description="review")
    result = await TaskOutputTool().execute(
        TaskOutputToolInput(task_id=record.id), ToolExecutionContext(cwd=tmp_path),
    )
    assert "Status: pending" in result.output
    assert "not started" in result.output


@pytest.mark.asyncio
async def test_task_output_report_marks_truncated_shell_output(tmp_path: Path, monkeypatch):
    """task_output_report.truncated：只保留尾部时如实标记（右栏任务卡片提示）"""
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    record = await manager.create_shell_task(
        description="big output",
        cwd=str(tmp_path),
        command="printf 'abcdefghij'",
    )
    await asyncio.wait_for(manager._waiters[record.id], timeout=5)  # type: ignore[attr-defined]

    small = manager.task_output_report(record.id, max_bytes=4)
    assert small["truncated"] is True
    assert small["output"].endswith("ghij")
    assert small["command"] == "printf 'abcdefghij'"

    full = manager.task_output_report(record.id, max_bytes=4096)
    assert full["truncated"] is False
    assert "abcdefghij" in full["output"]


@pytest.mark.asyncio
async def test_task_output_report_marks_truncated_in_memory_result(tmp_path: Path, monkeypatch):
    """进程内 agent 结果按字节判断截断"""
    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    manager = get_task_manager()
    record = manager.register_in_process_agent_task(description="review", cwd=tmp_path)
    manager.complete_in_process_agent(record.id, success=True, result="x" * 100)

    assert manager.task_output_report(record.id, max_bytes=50)["truncated"] is True
    assert manager.task_output_report(record.id, max_bytes=4096)["truncated"] is False
