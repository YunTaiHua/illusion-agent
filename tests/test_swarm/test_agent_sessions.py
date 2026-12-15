"""通过真实 AgentTool/执行器/query 循环验证历史续聊，不调用外部模型。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from illusion.api.client import ApiMessageCompleteEvent
from illusion.api.errors import RequestFailure
from illusion.api.usage import UsageSnapshot
from illusion.config.settings import PermissionSettings
from illusion.engine.messages import ConversationMessage, TextBlock, ToolResultBlock, ToolUseBlock
from illusion.engine.query_engine import QueryEngine
from illusion.permissions import PermissionChecker, PermissionMode
from illusion.swarm.agent_executor import list_active_agents, parse_task_notification
from illusion.swarm.worktree import WorktreeManager, release_worktree, worktree_holder
from illusion.tools.agent_tool import AgentTool, AgentToolInput
from illusion.tools.base import ToolExecutionContext, ToolRegistry
from illusion.tools.file_write_tool import FileWriteTool
from illusion.tools.send_message_tool import SendMessageTool, SendMessageToolInput
from illusion.tools.task_output_tool import TaskOutputTool, TaskOutputToolInput


class MemoryModel:
    def __init__(self):
        self.requests = []
        self.started = asyncio.Event()
        self.release = None
        self.on_request = None

    async def stream_message(self, request):
        self.requests.append([message.model_copy(deep=True) for message in request.messages])
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.on_request is not None:
            self.on_request(request)
        has_42 = any("42" in message.text for message in request.messages)
        message = ConversationMessage(role="assistant", content=[TextBlock(text="42" if has_42 else "missing")])
        yield ApiMessageCompleteEvent(message=message, usage=UsageSnapshot(input_tokens=3, output_tokens=1))


def setup(tmp_path, client=None, owner="session-one"):
    client = client or MemoryModel()
    registry = ToolRegistry()
    engine = QueryEngine(api_client=client, tool_registry=registry,
                         permission_checker=PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)),
                         cwd=tmp_path, model="memory-model", system_prompt="test", session_id=owner, max_turns=6)
    context = ToolExecutionContext(cwd=tmp_path, metadata={"query_engine": engine, "tool_registry": registry, "session_id": owner})
    return engine, context, client


async def spawn(context, description="remember", prompt="Remember 42", name="tester", **kwargs):
    result = await AgentTool().execute(
        AgentToolInput(description=description, prompt=prompt, name=name, **kwargs), context
    )
    assert not result.is_error, result.output
    session = context.metadata["query_engine"].agent_sessions.matching(context.metadata["session_id"], result.metadata["agent_id"])[0]
    return result, session


async def send(context, target="tester", message="What number did I give you?"):
    return await SendMessageTool().execute(SendMessageToolInput(to=target, message=message), context)


async def settled(session):
    # 等待实际执行体和完成回调，不用时间轮询。
    rounds = 0
    while session.execution is not None:
        rounds += 1
        assert rounds < 20, (session.execution, session.settlement, session.record, asyncio.all_tasks())
        await asyncio.gather(session.execution, return_exceptions=True)
        if session.settlement is not None:
            await session.settlement


async def test_completed_agent_resumes_by_name_and_id(tmp_path):
    engine, context, client = setup(tmp_path)
    result, session = await spawn(context)
    assert "launched in background" in result.output
    await settled(session)
    assert session.record.status == "completed"
    assert not list_active_agents()
    assert len(engine._background_tracker.drain_now()) == 1
    for target in ("tester", session.record.id):
        response = await send(context, target)
        assert not response.is_error, response.output
        await settled(session)
        notifications = engine._background_tracker.drain_now()
        assert len(notifications) == 1
        notification = parse_task_notification(notifications[0].notification_xml)
        assert notification.task_id == session.record.id
        assert notification.result == "42"
        assert notification.usage["total_tokens"] == 4
    # 通知展示名（description）同样是有效追问目标。
    assert not (await send(context, target="remember")).is_error
    await settled(session)
    assert len(engine._background_tracker.drain_now()) == 1
    assert [m.role for m in session.messages] == ["user", "assistant"] * 4
    assert [m.text for m in client.requests[-1]][:2] == ["Remember 42", "42"]
    output = await TaskOutputTool().execute(TaskOutputToolInput(task_id=session.record.id), context)
    assert "Status: completed" in output.output and "Output:\n42" in output.output
    await engine.aclose()
    assert not engine.agent_sessions.matching("session-one", "tester")


async def test_queued_concurrent_followups_are_serial_and_not_lost_at_completion(tmp_path):
    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    _, session = await spawn(context)
    # 回执后执行体尚未开始时也能按名称寻址。
    first = await send(context, message="first follow-up")
    await client.started.wait()
    responses = await asyncio.gather(send(context, message="second follow-up"), send(context, message="third follow-up"))
    assert not any(response.is_error for response in [first, *responses])
    boundary_response = []
    def on_request(request):
        if len(client.requests) == 1:
            boundary_response.append(asyncio.create_task(send(context, message="completion boundary")))
    client.on_request = on_request
    client.release.set()
    await settled(session)
    assert not (await boundary_response[0]).is_error
    assert [m.text for m in session.messages if m.role == "user"] == [
        "Remember 42", "first follow-up", "second follow-up", "third follow-up", "completion boundary",
    ]
    assert all([m.role for m in request] == ["user", "assistant"] * (len(request) // 2) + ["user"] for request in client.requests)
    assert len(engine._background_tracker.drain_now()) == 5
    await engine.aclose()


async def test_stop_at_completion_boundary_cancels_queued_generation(tmp_path):
    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    _, session = await spawn(context)
    await client.started.wait()
    assert not (await send(context, message="queued but must not execute")).is_error
    stopped = []
    def on_complete(task_id, record):
        if not stopped:
            stopped.append(asyncio.create_task(session.manager.stop_task(task_id)))
    session.manager.on_task_complete = on_complete
    first_execution = session.execution
    client.release.set()
    await first_execution
    await stopped[0]
    await settled(session)
    assert session.record.status == "killed"
    assert len(client.requests) == 1
    await engine.aclose()


async def test_background_agent_stopped_by_task_stop_defers_notification(tmp_path):
    """后台 agent 被 task_stop 停止时产生延迟通知，不抛错到父轮次。"""
    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    result, session = await spawn(context)
    assert "launched in background" in result.output
    await client.started.wait()
    stopped = await session.manager.stop_task(session.record.id)
    assert stopped.status == "killed"
    assert stopped.termination_reason == "user_stop"
    assert not engine._background_tracker.has_completions()
    notifications = engine._background_tracker.drain_deferred()
    assert len(notifications) == 1
    notification = parse_task_notification(notifications[0].notification_xml)
    assert notification.status == "killed"
    assert notification.termination_reason == "user_stop"
    await engine.aclose()


async def test_binding_failure_cleans_session_even_without_task_record(tmp_path, monkeypatch):
    """绑定失败且任务记录已删时仍完成 tracker/会话清理，异常照常上抛。"""
    from illusion.swarm.agent_executor import AgentSpawnConfig, list_active_agents

    engine, context, _ = setup(tmp_path)
    sessions = engine.agent_sessions
    session = sessions.create(
        AgentSpawnConfig(name="tester", prompt="p", cwd=str(tmp_path)),
        "remember", "session-one", None, None,
    )
    session.manager._tasks.pop(session.record.id, None)  # 模拟记录已删除

    def boom(*args, **kwargs):
        raise RuntimeError("binding failed")

    monkeypatch.setattr(session.manager, "bind_agent_task", boom)
    with pytest.raises(RuntimeError, match="binding failed"):
        sessions.start(session, "p")
    for _ in range(3):
        await asyncio.sleep(0)
    assert sessions.matching("session-one", "tester") == []
    assert all(agent.agent_id != session.record.id for agent in list_active_agents())
    assert engine._background_tracker._pending == set()
    await engine.aclose()


async def test_engine_close_survives_stop_failures(tmp_path, monkeypatch):
    """关闭引擎时单个 agent 停止失败不中断流程，执行体被兜底取消。"""
    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    _, session = await spawn(context)
    await client.started.wait()

    async def broken(task_id, **kwargs):
        raise ValueError("record gone")

    monkeypatch.setattr(session.manager, "stop_task", broken)
    await engine.aclose()  # 不应抛出，也不被未结束的执行体挂起
    assert session.execution is None or session.execution.done()


async def test_followup_rebuilds_when_directory_vanishes_but_record_remains(tmp_path):
    """目录已回收但所有权记录残留（清理中途失败）时，续聊按原基准重建。"""
    repo = repo_at(tmp_path)
    engine, context, client = setup(repo)
    _, session = await spawn(context, isolation="worktree")
    await settled(session)
    info = session.worktree
    assert not info.path.exists()  # 干净目录已被回收
    # 模拟清理中途失败：手动残留所有权记录
    record_path = info.path.parent / f"{info.path.name}.json"
    record_path.write_text(json.dumps(info.to_dict()), encoding="utf-8")

    assert not (await send(context)).is_error
    await settled(session)
    assert session.record.status == "completed"
    assert not info.path.exists()
    assert worktree_holder(info.path) is None
    await engine.aclose()


async def test_duplicate_names_require_id_and_other_sessions_cannot_route(tmp_path):
    engine, context, _ = setup(tmp_path)
    _, first = await spawn(context)
    _, second = await spawn(context)
    response = await send(context)
    assert response.is_error and "Ambiguous" in response.output
    assert first.record.id in response.output and second.record.id in response.output
    other_engine, other_context, _ = setup(tmp_path, owner="session-two")
    for target in (first.record.id, "tester", "test"):
        denied = await send(other_context, target)
        assert denied.is_error
    assert not (await send(context, first.record.id)).is_error
    await settled(first)
    # 名称恰好等于另一个 agent ID 时，ID 仍然是无歧义的权威标识。
    named = await AgentTool().execute(AgentToolInput(description="collision", prompt="remember", name=first.record.id), context)
    assert not named.is_error
    assert not (await send(context, first.record.id)).is_error
    await settled(first)
    await engine.aclose()
    await other_engine.aclose()


@pytest.mark.parametrize("prestart", [False, True])
async def test_stop_and_close_do_not_resume_or_leak(tmp_path, prestart):
    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    _, session = await spawn(context)
    if not prestart:
        await client.started.wait()
    assert not (await send(context, message="must never run")).is_error
    await engine.aclose()
    assert session.record.status == "killed"
    assert session.record.termination_reason == "session_closed"
    assert not list_active_agents()
    assert (await send(context)).is_error
    assert len(client.requests) <= 1
    assert session.execution is None


async def test_shared_runtime_shutdown_stops_agents_before_tool_services(tmp_path):
    from unittest.mock import AsyncMock, Mock
    from illusion.state import AppState, AppStateStore
    from illusion.ui.runtime import RuntimeBundle, close_runtime

    client = MemoryModel()
    client.release = asyncio.Event()
    engine, context, _ = setup(tmp_path, client)
    _, session = await spawn(context)
    await client.started.wait()
    async def close_services():
        assert session.record.status == "killed"
        assert not engine.agent_sessions.matching("session-one", "tester")
    mcp = Mock(close=AsyncMock(side_effect=close_services))
    bundle = RuntimeBundle(api_client=client, cwd=str(tmp_path), mcp_manager=mcp,
                           tool_registry=engine._tool_registry, app_state=AppStateStore(AppState(model="memory-model", permission_mode="full_auto")),
                           hook_executor=Mock(execute=AsyncMock()), engine=engine, commands=Mock(),
                           external_api_client=True)
    await close_runtime(bundle)
    mcp.close.assert_awaited_once()
    assert session.record.termination_reason == "session_closed"


async def test_failed_agent_cannot_be_silently_restarted(tmp_path):
    class BrokenModel:
        async def stream_message(self, request):
            raise RequestFailure("deliberate API failure")
            yield
    engine, context, _ = setup(tmp_path, BrokenModel())
    result, session = await spawn(context, description="broken", prompt="test")
    await settled(session)
    assert session.record.status == "failed"
    assert "deliberate API failure" in (session.record.termination_detail or "")
    notifications = engine._background_tracker.drain_now()
    assert len(notifications) == 1
    notification = parse_task_notification(notifications[0].notification_xml)
    assert notification.status == "failed"
    assert (await send(context)).is_error
    await engine.aclose()


async def test_history_preserves_tool_messages_and_refreshes_current_permissions(tmp_path):
    class WriterModel(MemoryModel):
        async def stream_message(self, request):
            self.requests.append([message.model_copy(deep=True) for message in request.messages])
            if any(isinstance(block, ToolResultBlock) for block in request.messages[-1].content):
                message = ConversationMessage(role="assistant", content=[TextBlock(text="done")])
            else:
                message = ConversationMessage(role="assistant", content=[ToolUseBlock(
                    id=f"write-{len(self.requests)}", name="write_file", input={"file_path": "output.txt", "content": str(len(self.requests))},
                )])
            yield ApiMessageCompleteEvent(message=message, usage=UsageSnapshot())
    engine, context, client = setup(tmp_path, WriterModel())
    engine._tool_registry.register(FileWriteTool())
    _, session = await spawn(context)
    await settled(session)
    assert (tmp_path / "output.txt").read_text() == "1"
    assert any(isinstance(block, ToolResultBlock) for message in session.messages for block in message.content)
    engine._permission_checker = PermissionChecker(PermissionSettings(mode=PermissionMode.PLAN))
    assert not (await send(context, message="write again")).is_error
    await settled(session)
    assert (tmp_path / "output.txt").read_text() == "1"
    assert "Permission" in " ".join(block.text_content for message in client.requests[-1] for block in message.content if isinstance(block, ToolResultBlock))
    engine._permission_checker = PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO, denied_tools=["write_file"]))
    assert not (await send(context, message="write again denied")).is_error
    await settled(session)
    assert (tmp_path / "output.txt").read_text() == "1"
    await engine.aclose()


async def test_compacted_final_history_is_used_for_followup(tmp_path, monkeypatch):
    engine, context, client = setup(tmp_path)
    from illusion.services.compact import auto_compact_if_needed
    calls = 0
    async def compact(messages, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [ConversationMessage.from_user_text("Compacted memory: 42")], True
        return await auto_compact_if_needed(messages, **kwargs)
    monkeypatch.setattr("illusion.services.compact.auto_compact_if_needed", compact)
    _, session = await spawn(context)
    await settled(session)
    assert session.messages[0].text == "Compacted memory: 42"
    assert session.record.result == "42"
    assert not (await send(context)).is_error
    await settled(session)
    assert client.requests[-1][0].text == "Compacted memory: 42"
    await engine.aclose()


@pytest.mark.parametrize("when", ["prestart", "running", "cleanup"])
async def test_worktree_cancel_waits_for_cleanup_and_never_runs_queued_followup(tmp_path, monkeypatch, when):
    repo = repo_at(tmp_path)
    engine, context, client = setup(repo)
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    original_finish = WorktreeManager.finish_worktree
    async def slow_cleanup(manager, info):
        cleanup_started.set()
        await cleanup_release.wait()
        return await original_finish(manager, info)
    if when == "cleanup":
        monkeypatch.setattr(WorktreeManager, "finish_worktree", slow_cleanup)
    elif when == "running":
        client.release = asyncio.Event()
    _, session = await spawn(context, isolation="worktree")
    if when == "running":
        await client.started.wait()
    if when == "cleanup":
        await cleanup_started.wait()
    assert not (await send(context, message="must never run")).is_error
    stop = asyncio.create_task(session.manager.stop_task(session.record.id))
    if when == "cleanup":
        await asyncio.sleep(0)
        assert not stop.done()
        cleanup_release.set()
    await stop
    await settled(session)
    assert session.record.status == "killed"
    assert session.record.termination_reason == "user_stop"
    assert not session.worktree.path.exists()
    assert worktree_holder(session.worktree.path) is None
    assert len(client.requests) <= 1
    assert len(engine._background_tracker.drain_deferred()) == 1
    await engine.aclose()


async def test_followup_cannot_use_disabled_tool_or_override_parent_plan(tmp_path):
    engine, context, client = setup(tmp_path)
    engine._tool_registry.register(FileWriteTool())
    _, session = await spawn(context)
    tools = []
    client.on_request = lambda request: tools.extend(tool['name'] for tool in request.tools)
    engine._tool_registry.unregister("write_file")
    assert not (await send(context)).is_error
    await settled(session)
    assert "write_file" not in tools
    _, explicit = await spawn(context, mode="full_auto")
    engine._permission_checker = PermissionChecker(PermissionSettings(mode=PermissionMode.PLAN))
    assert not (await send(context, explicit.record.id)).is_error
    await settled(explicit)
    assert explicit.record.status == "failed" and "plan" in explicit.record.termination_detail
    await engine.aclose()


def repo_at(path):
    repo = path / "repo"
    repo.mkdir()
    for args in (["init"], ["-c", "user.name=Tests", "-c", "user.email=tests@example.com", "commit", "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


@pytest.mark.parametrize("dirty", [False, True])
async def test_worktree_followup_restores_original_base_or_preserved_work(tmp_path, dirty):
    repo = repo_at(tmp_path)
    engine, context, client = setup(repo)
    seen = []
    def inspect(request):
        from illusion.swarm.agent_executor import get_agent_context
        cwd = get_agent_context().cwd
        seen.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip())
        if dirty:
            (cwd / "result.txt").write_text("keep")
    client.on_request = inspect
    result, session = await spawn(context, isolation="worktree")
    await settled(session)
    info = session.worktree
    assert info.path.exists() == dirty
    assert worktree_holder(info.path) is None
    subprocess.run(["git", "-c", "user.name=Tests", "-c", "user.email=tests@example.com", "commit", "--allow-empty", "-m", "new HEAD"], cwd=repo, check=True, capture_output=True)
    assert not (await send(context)).is_error
    await settled(session)
    assert seen == [info.base_commit] * 2
    assert info.path.exists() == dirty
    assert worktree_holder(info.path) is None
    if dirty:
        notes = engine._background_tracker.drain_now()
        results = [parse_task_notification(note.notification_xml).result for note in notes]
        assert any("Worktree preserved" in result for result in results)
        assert (info.path / "result.txt").read_text() == "keep"
        manager = WorktreeManager(info.path.parent)
        latest = await manager.attach_worktree(info.slug, "someone-else")
        release_worktree(latest.path, latest.owner_id)
        assert not (await send(context)).is_error
        await settled(session)
        assert session.record.status == "failed" and "changed" in session.record.termination_detail
        assert len(seen) == 2
    await engine.aclose()


async def test_followup_round_reports_user_message_and_final_to_sink(tmp_path):
    """send_message 追问续轮把追问与后续过程写进同一执行过程侧车。

    回归：续轮此前没有进度回调，右栏目标 Agent 卡片完全看不到追问与
    后续思考/回复；追问必须在续轮真正开始时上报（user_message），
    且归属发起派发的工具调用 ID。
    """
    engine, context, _ = setup(tmp_path)
    context.metadata["tool_use_id"] = "tool-follow"
    seen: list[tuple[str, str, str]] = []

    async def sink(tool_id: str, message: str, progress_type: str) -> None:
        seen.append((tool_id, message, progress_type))

    engine.progress_sink = sink
    _, session = await spawn(context)
    await settled(session)
    # 首轮不是续轮：不得上报 user_message
    assert seen and all(tool_id == "tool-follow" for tool_id, _, _ in seen)
    assert "user_message" not in {progress_type for _, _, progress_type in seen}
    first_final = [index for index, (_, _, kind) in enumerate(seen) if kind == "agent_final"]
    assert first_final
    seen.clear()
    # 已完成 agent 的追问：续轮开始时上报追问，随后过程与最终结果同源写入
    response = await send(context, message="Explain 42")
    assert not response.is_error, response.output
    await settled(session)
    kinds = [progress_type for _, _, progress_type in seen]
    assert kinds[0] == "user_message"
    assert seen[0] == ("tool-follow", "Explain 42", "user_message")
    assert "agent_final" in kinds
    assert all(tool_id == "tool-follow" for tool_id, _, _ in seen)
    await engine.aclose()
