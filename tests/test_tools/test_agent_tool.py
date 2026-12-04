"""Tests for agent tool foreground/background behavior in team mode."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from illusion.config.settings import PermissionSettings
from illusion.engine.query_engine import QueryEngine
from illusion.permissions import PermissionChecker, PermissionMode
from illusion.state import AppState, AppStateStore
from illusion.swarm.agent_executor import AgentResult
from illusion.tools.agent_tool import AgentTool, AgentToolInput
from illusion.tools.base import ToolExecutionContext, ToolRegistry


def _query_engine(tmp_path: Path) -> QueryEngine:
    """用真实上下文工厂验证继承，不用缺少字段的桩迫使业务逻辑加兼容。"""
    return QueryEngine(api_client=MagicMock(), tool_registry=ToolRegistry(),
                       permission_checker=PermissionChecker(PermissionSettings()),
                       cwd=tmp_path, model="demo-model", system_prompt="demo-system",
                       max_tokens=1024, max_turns=8)


def _context(tmp_path: Path, store: AppStateStore) -> ToolExecutionContext:
    registry = ToolRegistry()
    return ToolExecutionContext(
        cwd=tmp_path,
        metadata={
            "tool_registry": registry,
            "query_engine": _query_engine(tmp_path),
            "app_state_store": store,
            "session_id": "session-test",
        },
    )


@pytest.mark.asyncio
async def test_agent_tool_keeps_background_outside_team_mode(tmp_path: Path, monkeypatch):
    store = AppStateStore(AppState(model="demo-model", permission_mode="default"))
    context = _context(tmp_path, store)
    calls: dict[str, bool] = {}

    async def _fake_run_agent_in_process(
        config,
        query_context,
        parent_registry,
        *,
        is_async: bool = False,
        existing_context=None,
        **kwargs,
    ):
        del config, query_context, parent_registry, existing_context, kwargs
        calls["is_async"] = is_async
        return AgentResult(agent_id="agent-test", success=True, result_text="agent done")

    monkeypatch.setattr(
        "illusion.swarm.agent_executor.run_agent_in_process",
        _fake_run_agent_in_process,
    )

    result = await AgentTool().execute(
        AgentToolInput(
            description="run background task",
            prompt="Do a short task and return.",
            run_in_background=True,
        ),
        context,
    )

    assert result.is_error is False
    assert "launched in background" in result.output

    await asyncio.sleep(0)
    assert calls["is_async"] is True


@pytest.mark.asyncio
async def test_agent_tool_subagent_gets_independent_file_state_cache(tmp_path: Path, monkeypatch):
    """子 agent 使用独立文件状态缓存，不继承父会话的"已读"标记。

    回归：继承父会话 file_state_cache 会让子 agent 的 read_file 命中
    父会话的已读标记而返回占位提示（子 agent 从未读过该文件）。
    """
    from illusion.utils.file_state_cache import FileState, FileStateCache

    store = AppStateStore(AppState(model="demo-model", permission_mode="default"))
    # 父引擎缓存预置一个"已读"条目
    engine = _query_engine(tmp_path)
    parent_cache = FileStateCache()
    parent_cache.set(str(tmp_path / "x.txt"), FileState(content="x", timestamp=1.0))
    engine._file_state_cache = parent_cache
    context = ToolExecutionContext(
        cwd=tmp_path,
        metadata={
            "tool_registry": ToolRegistry(),
            "query_engine": engine,
            "app_state_store": store,
            "session_id": "session-test",
        },
    )
    captured: dict[str, object] = {}

    async def _fake_run_agent_in_process(config, query_context, parent_registry, **kwargs):
        del config, parent_registry, kwargs
        captured["file_state_cache"] = query_context.file_state_cache
        return AgentResult(agent_id="agent-test", success=True, result_text="agent done")

    monkeypatch.setattr(
        "illusion.swarm.agent_executor.run_agent_in_process",
        _fake_run_agent_in_process,
    )

    result = await AgentTool().execute(
        AgentToolInput(
            description="run background task",
            prompt="Do a short task and return.",
            run_in_background=True,
        ),
        context,
    )
    assert result.is_error is False

    await asyncio.sleep(0)
    child_cache = captured["file_state_cache"]
    # 独立新缓存：非父缓存实例、初始为空（子 agent 的 read 不会被父的已读标记污染）
    assert isinstance(child_cache, FileStateCache)
    assert child_cache is not parent_cache
    assert child_cache.size == 0


@pytest.mark.asyncio
async def test_agent_tool_inherits_parent_tool_metadata(tmp_path: Path, monkeypatch):
    """子 agent 的 QueryContext 必须继承父引擎 tool_metadata（browser_manager 等）。

    回归：子 agent QueryContext 构造漏传 tool_metadata，导致子 agent 调
    browser_* 工具时 ToolExecutionContext.metadata 缺 browser_manager，
    报"浏览器插件未启用"（插件实际已开启）。继承的应是父引擎的活字典
    引用：插件热切换就地写入后，子 agent 下一次工具调用立即 fail-closed。
    """
    store = AppStateStore(AppState(model="demo-model", permission_mode="default"))
    engine = _query_engine(tmp_path)
    engine._tool_metadata = {"browser_manager": object()}
    context = ToolExecutionContext(
        cwd=tmp_path,
        metadata={
            "tool_registry": ToolRegistry(),
            "query_engine": engine,
            "app_state_store": store,
            "session_id": "session-test",
        },
    )
    captured: dict[str, object] = {}

    async def _fake_run_agent_in_process(config, query_context, parent_registry, **kwargs):
        del config, parent_registry, kwargs
        captured["tool_metadata"] = query_context.tool_metadata
        return AgentResult(agent_id="agent-test", success=True, result_text="agent done")

    monkeypatch.setattr(
        "illusion.swarm.agent_executor.run_agent_in_process",
        _fake_run_agent_in_process,
    )

    result = await AgentTool().execute(
        AgentToolInput(
            description="run background task",
            prompt="Do a short task and return.",
            run_in_background=True,
        ),
        context,
    )
    assert result.is_error is False

    await asyncio.sleep(0)
    inherited = captured["tool_metadata"]
    # 活字典引用（非拷贝）：热切换写入同一字典后子 agent 立即可见
    assert inherited is engine._tool_metadata
    assert "browser_manager" in inherited


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False])
async def test_agent_cancellation_reason_and_notification(tmp_path, monkeypatch, manual):
    from illusion.tasks.manager import get_task_manager
    from illusion.swarm.agent_executor import parse_task_notification

    monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
    started = asyncio.Event()

    async def run(config, query_context, parent_registry, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("illusion.swarm.agent_executor.run_agent_in_process", run)
    context = _context(tmp_path, AppStateStore(AppState(model="demo-model", permission_mode="default")))
    tracker = context.metadata["query_engine"]._bg_agent_tracker
    context.metadata["bg_agent_tracker"] = tracker
    context.metadata["tool_use_id"] = "source-call"
    await AgentTool().execute(AgentToolInput(description="review", prompt="review", run_in_background=True), context)
    manager = get_task_manager()
    record = manager.list_tasks()[0]
    await started.wait()
    execution = record.async_task
    if manual:
        await manager.stop_task(record.id)
        assert record.status == "killed"
        assert record.termination_reason == "user_stop"
        assert not tracker.has_completions()
        notifications = tracker.drain_deferred()
    else:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        assert record.status == "failed"
        assert record.termination_reason == "cancelled"
        notifications = tracker.drain_now()
    assert record.metadata["source_tool_use_id"] == "source-call"
    assert len(notifications) == 1
    notification = parse_task_notification(notifications[0].notification_xml)
    assert notification.status == record.status
    assert notification.termination_reason == record.termination_reason
    assert "Termination reason:" in notification.result


@pytest.mark.parametrize("field,value", [("isolation", "null"), ("mode", "null"), ("run_in_background", "false"), ("unknown", None)])
def test_agent_control_fields_reject_invalid_values(field, value):
    """控制字段不接受字符串占位或隐式布尔转换，名称仍保留字面值。"""
    from pydantic import ValidationError
    from illusion.tools.base import format_input_error

    with pytest.raises(ValidationError) as error:
        AgentToolInput.model_validate({"description": "review", "prompt": "review", field: value})
    if field == "isolation":
        assert "JSON null" in format_input_error("agent", AgentToolInput, error.value)
    assert AgentToolInput(description="review", prompt="review", name="null", isolation=None).name == "null"


@pytest.mark.parametrize("values", [{"model": "null"}, {"model": "unconfigured"}, {"cwd": "missing"}])
async def test_agent_rejects_invalid_parameters_before_isolation(tmp_path, monkeypatch, values):
    """派发前校验失败不能留下工作树或启动代理。"""
    from unittest.mock import AsyncMock
    create = AsyncMock()
    run = AsyncMock()
    monkeypatch.setattr("illusion.swarm.worktree.WorktreeManager.create_worktree", create)
    monkeypatch.setattr("illusion.swarm.agent_executor.run_agent_in_process", run)
    context = _context(tmp_path, AppStateStore(AppState(model="demo-model", permission_mode="default")))
    result = await AgentTool().execute(AgentToolInput(description="review", prompt="review", isolation="worktree", **values), context)
    assert result.is_error
    create.assert_not_awaited()
    run.assert_not_awaited()


async def test_agent_relative_cwd_and_literal_name(tmp_path, monkeypatch):
    """cwd 以工具上下文解析，名称 null 不被改为空值。"""
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    seen = {}
    async def run(config, *args, **kwargs):
        seen.update(cwd=config.cwd, name=config.name)
        return AgentResult(agent_id="test", success=True, result_text="done")
    monkeypatch.setattr("illusion.swarm.agent_executor.run_agent_in_process", run)
    context = _context(tmp_path, AppStateStore(AppState(model="demo-model", permission_mode="default")))
    result = await AgentTool().execute(AgentToolInput(description="review", prompt="review", cwd="subdir", name="null"), context)
    assert not result.is_error
    assert seen == {"cwd": str(subdir), "name": "null"}


async def test_agent_initialization_failure_finishes_created_worktree_once(tmp_path, monkeypatch):
    """隔离目录创建后、执行体构造前失败也必须收尾且报告保留位置。"""
    from unittest.mock import AsyncMock
    from illusion.swarm.worktree import WorktreeInfo
    info = WorktreeInfo("isolated", tmp_path / "isolated", "branch", tmp_path, 0,
                        base_commit="base", repo_path=tmp_path, owner_id="agent:isolated")
    create = AsyncMock(return_value=info)
    finish = AsyncMock(return_value="Worktree preserved at isolated")
    monkeypatch.setattr("illusion.swarm.worktree.WorktreeManager.create_worktree", create)
    monkeypatch.setattr("illusion.swarm.worktree.WorktreeManager.finish_worktree", finish)
    def broken(**kwargs):
        raise ValueError("context initialization failed")
    monkeypatch.setattr("illusion.swarm.agent_executor.AgentSpawnConfig", broken)
    context = _context(tmp_path, AppStateStore(AppState(model="demo-model", permission_mode="default")))
    result = await AgentTool().execute(AgentToolInput(description="review", prompt="review", isolation="worktree"), context)
    assert result.is_error and "context initialization failed" in result.output
    assert "Worktree preserved" in result.output
    finish.assert_awaited_once_with(info)


async def test_agent_plan_mode_cannot_be_relaxed_by_child(tmp_path, monkeypatch):
    """权限覆盖在派发前校验，父计划模式不能通过子代理 YOLO 绕过。"""
    from unittest.mock import AsyncMock
    run = AsyncMock()
    monkeypatch.setattr("illusion.swarm.agent_executor.run_agent_in_process", run)
    store = AppStateStore(AppState(model="demo-model", permission_mode="plan"))
    context = _context(tmp_path, store)
    context.metadata["query_engine"]._permission_checker = PermissionChecker(PermissionSettings(mode=PermissionMode.PLAN))
    result = await AgentTool().execute(AgentToolInput(description="review", prompt="review", mode="yolo"), context)
    assert result.is_error and "plan" in result.output
    run.assert_not_awaited()


@pytest.mark.parametrize("model,expected", [
    ("env_99.model_1", "environment not configured"),
    ("env_1.model_99", "model not configured"),
    ("env_6", "Invalid agent model format"),
    ("gpt-4o", "Invalid agent model format"),
    ("null", "Invalid agent model format"),
])
async def test_model_diagnostics_distinguish_errors_before_dispatch(tmp_path, monkeypatch, model, expected):
    from unittest.mock import AsyncMock
    from illusion.config.settings import Settings
    settings = Settings(env_1={"api_format": "openai", "model_1": {"name": "demo"}})
    monkeypatch.setattr("illusion.config.settings.load_settings", lambda: settings)
    create = AsyncMock()
    run = AsyncMock()
    monkeypatch.setattr("illusion.swarm.worktree.WorktreeManager.create_worktree", create)
    monkeypatch.setattr("illusion.swarm.agent_executor.run_agent_in_process", run)
    context = _context(tmp_path, AppStateStore(AppState(model="demo-model", permission_mode="default")))
    result = await AgentTool().execute(AgentToolInput(description="review", prompt="review", model=model, isolation="worktree"), context)
    assert result.is_error and expected in result.output
    assert model in result.output
    create.assert_not_awaited()
    run.assert_not_awaited()
