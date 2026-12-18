"""Web 多会话并发测试模块。

覆盖多会话架构的核心保证：
    - 会话行任务并发执行，互不阻塞（fire-and-forget 分发）
    - 同会话运行中提交进入待发送队列，不同会话可同时提交
    - stop 只作用于目标会话
    - _push_sessions 合并内存会话（含空会话）与磁盘快照
    - 新建会话创建独立引擎，不影响既有会话
    - 事件按 session_id 路由
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from illusion.runtime.session_driver import SessionWork
from illusion.ui.protocol import BackendEvent, FrontendRequest
from illusion.ui.web.session_runtime import SessionRuntime
from illusion.ui.web.ws_host import WebBackendHost, _cwd_key, _WorkspaceState
from illusion.ui.web.ws_web_api import WebApiDispatcher
from illusion.utils.aioqueue import Queue


def _make_host(**fields: Any) -> WebBackendHost:
    """绕过 __init__ 构造 host，仅设置测试所需字段（与既有测试同模式）。"""
    host = object.__new__(WebBackendHost)
    bundle = MagicMock()
    bundle.cwd = "/fake/cwd"
    bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
    bundle.current_settings.return_value = MagicMock(ui_language="zh-CN")
    bundle.session_id = "init-sid"
    defaults: dict[str, Any] = {
        "_config": None,
        "_websocket": MagicMock(),
        "_bundle": bundle,
        "_sessions": {},
        "_active_session_id": None,
        # 多工作区状态：默认工作区挂接 mock bundle（与 run() 初始化一致）
        "_workspaces": {_cwd_key(bundle.cwd): _WorkspaceState(cwd=bundle.cwd, bundle=bundle)},
        "_default_workspace_cwd": bundle.cwd,
        "_write_queue": Queue(),
        "_write_task": None,
        "_dispatch_tasks": set(),
        "_request_queue": asyncio.Queue(),
        "_permission_requests": {},
        "_question_requests": {},
        "_modal_locks": {},
        "_session_allowed_tools": set(),
        "_running": True,
        "_ws_closed": False,
        "_periodic_task": None,
    }
    defaults.update(fields)
    for key, value in defaults.items():
        setattr(host, key, value)
    # 多工作区：默认目录解析改为返回 mock bundle 的 cwd。
    # （object.__new__ 构造无真实配置/注册表；真实 WebBackendHost 中
    #   _resolve_workspace_cwd 动态读取 settings.working_directory）
    if "_resolve_workspace_cwd" not in fields:
        host._resolve_workspace_cwd = lambda cwd=None: bundle.cwd  # type: ignore[method-assign]
    return host


def _make_session(host: WebBackendHost, sid: str) -> SessionRuntime:
    """构造会话运行时并注册到 host。"""
    session = SessionRuntime(
        session_id=sid,
        bundle=MagicMock(),
    )
    session.bundle.app_state = host._bundle.app_state
    session.bundle.cwd = host._bundle.cwd
    session.engine.messages = []
    session.engine.current_context_tokens.return_value = 0
    session.engine._background_tracker.has_completions.return_value = False
    host._sessions[sid] = session
    return session


class TestConcurrentDispatch:
    """行任务并发分发测试"""

    @pytest.mark.asyncio
    async def test_submit_line_spawns_independent_task_per_session(self, monkeypatch):
        """两个会话同时 submit_line：各自创建独立行任务，互不阻塞。"""
        host = _make_host()
        session_a = _make_session(host, "a")
        session_b = _make_session(host, "b")
        host._active_session_id = "a"

        processed: list[str] = []

        async def fake_process_line(session, line, **kwargs):
            processed.append(session.session_id)
            # 模拟长时间任务：让并发窗口真实存在
            await asyncio.sleep(0.05)
            return True

        monkeypatch.setattr(host, "_process_line", fake_process_line)
        monkeypatch.setattr(host, "_finish_session_line", AsyncMock())
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        monkeypatch.setattr(host, "_update_phase", AsyncMock())
        monkeypatch.setattr(host, "_status_snapshot", MagicMock(return_value=MagicMock()))

        # 会话 A 提交（fire-and-forget，主循环不等待）
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="task A", session_id="a")
        )
        assert session_a.busy is True
        assert session_a.active_line_task is not None

        # 会话 B 在 A 运行期间提交——不应被 A 阻塞
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="task B", session_id="b")
        )
        assert session_b.busy is True
        assert session_b.active_line_task is not None

        # 让事件循环调度两个行任务，确认并发执行（A 尚未完成时 B 已开始）
        await asyncio.sleep(0)
        assert set(processed) == {"a", "b"}

        # 等待任务完成（行任务结束后 active_line_task 会被清空，先保存引用）
        task_a = session_a.active_line_task
        task_b = session_b.active_line_task
        await asyncio.gather(task_a, task_b)
        assert processed == ["a", "b"]

    @pytest.mark.asyncio
    async def test_busy_gate_is_per_session(self, monkeypatch):
        """同会话运行中提交进入待发送队列；不同会话可同时提交。"""
        host = _make_host()
        session_a = _make_session(host, "a")
        _make_session(host, "b")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            # 模拟真实 _emit 的会话标记逻辑
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        monkeypatch.setattr(host, "_finish_session_line", AsyncMock())

        session_a.busy = True  # 模拟 A 正在运行

        # 会话 A 再次提交 → 进入待发送队列
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="again", session_id="a")
        )
        assert [item.line for item in session_a.pending_inputs] == ["again"]
        queue_events = [e for e in emitted if e.type == "web_queue"]
        assert queue_events and queue_events[-1].session_id == "a"
        assert [item["text"] for item in queue_events[-1].web_queue] == ["again"]
        assert not [e for e in emitted if e.type == "error"]

        # 会话 B 提交 → 正常接受
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="from B", session_id="b")
        )
        assert host._sessions["b"].busy is True

    @pytest.mark.asyncio
    async def test_queue_action_remove_drops_item(self, monkeypatch):
        """web_queue_action remove 移除指定队列项并回执。"""
        host = _make_host()
        host._web_api = WebApiDispatcher(host)
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = True

        await host._dispatch_request(FrontendRequest(type="submit_line", line="one", session_id="a"))
        await host._dispatch_request(FrontendRequest(type="submit_line", line="two", session_id="a"))
        first_id = session.pending_inputs[0].id

        await host._dispatch_request(
            FrontendRequest(type="web_queue_action", queue_action="remove", queue_item_id=first_id, session_id="a")
        )
        assert [item.line for item in session.pending_inputs] == ["two"]
        results = [e for e in emitted if e.type == "web_queue_action_result"]
        assert results and results[-1].success is True
        assert results[-1].queue_action == "remove"
        assert results[-1].queue_item_id == first_id

    @pytest.mark.asyncio
    async def test_queue_action_send_now_promotes_and_preempts(self, monkeypatch):
        """web_queue_action send_now 将队列项移到队首并触发中断。"""
        host = _make_host()
        host._web_api = WebApiDispatcher(host)
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        preempt = AsyncMock()
        monkeypatch.setattr(host, "_preempt_active_line", preempt)
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = True

        await host._dispatch_request(FrontendRequest(type="submit_line", line="one", session_id="a"))
        await host._dispatch_request(FrontendRequest(type="submit_line", line="two", session_id="a"))
        second_id = session.pending_inputs[1].id

        await host._dispatch_request(
            FrontendRequest(type="web_queue_action", queue_action="send_now", queue_item_id=second_id, session_id="a")
        )
        await asyncio.sleep(0)
        assert [item.line for item in session.pending_inputs] == ["two", "one"]
        assert [item.immediate for item in session.pending_inputs] == [True, False]
        assert [item["text"] for item in host._queue_payload(session)] == ["one"]
        assert preempt.await_count == 1
        results = [e for e in emitted if e.type == "web_queue_action_result"]
        assert results and results[-1].success is True

    @pytest.mark.asyncio
    async def test_submit_delivery_now_inserts_front_and_preempts(self, monkeypatch):
        """delivery=now 的提交插入队首并触发中断。"""
        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        preempt = AsyncMock()
        monkeypatch.setattr(host, "_preempt_active_line", preempt)
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = True

        await host._dispatch_request(FrontendRequest(type="submit_line", line="queued", session_id="a"))
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="urgent", delivery="now", session_id="a")
        )
        await asyncio.sleep(0)
        assert [item.line for item in session.pending_inputs] == ["urgent", "queued"]
        assert [item.immediate for item in session.pending_inputs] == [True, False]
        assert [item["text"] for item in host._queue_payload(session)] == ["queued"]
        assert preempt.await_count == 1

    @pytest.mark.asyncio
    async def test_immediate_inputs_stay_fifo_and_hidden_from_queue_payload(self, monkeypatch):
        """连续立即发送保持到达顺序，且不出现在待发送队列载荷中。"""
        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_preempt_active_line", AsyncMock())
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = True

        await host._dispatch_request(FrontendRequest(type="submit_line", line="queued", session_id="a"))
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="first", delivery="now", session_id="a")
        )
        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="second", delivery="now", session_id="a")
        )
        await asyncio.sleep(0)
        assert [item.line for item in session.pending_inputs] == ["first", "second", "queued"]
        assert [item.immediate for item in session.pending_inputs] == [True, True, False]
        assert [item["text"] for item in host._queue_payload(session)] == ["queued"]

    @pytest.mark.asyncio
    async def test_stopping_session_queues_submit_without_starting_line(self, monkeypatch):
        """停止/抢占收尾窗口内提交进入队列，不抢跑启动新行。"""
        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        process_line = AsyncMock(return_value=True)
        monkeypatch.setattr(host, "_process_line", process_line)
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = False
        session.stopping = True

        await host._dispatch_request(
            FrontendRequest(type="submit_line", line="later", delivery="now", session_id="a")
        )
        assert [item.line for item in session.pending_inputs] == ["later"]
        assert session.pending_inputs[0].immediate is True
        assert session.active_line_task is None
        process_line.assert_not_called()

    @pytest.mark.asyncio
    async def test_preempt_skips_when_no_active_line_task(self, monkeypatch):
        """无独立行任务的占用（如 cron 委托回合）不抢占，避免并发操作引擎。"""
        from illusion.ui.web.session_runtime import QueuedInput

        host = _make_host()
        session = _make_session(host, "a")
        session.busy = True
        session.active_line_task = None
        session.pending_inputs.append(QueuedInput(id="q-1", line="next", immediate=True))
        stop = AsyncMock(return_value=True)
        monkeypatch.setattr("illusion.ui.runtime.stop_session_work", stop)

        await host._preempt_active_line(session)
        stop.assert_not_awaited()
        assert session.busy is True
        assert [item.line for item in session.pending_inputs] == ["next"]

    @pytest.mark.asyncio
    async def test_queued_input_preserves_images_and_treat_as_text(self, monkeypatch):
        """入队保留图片附件，并转为文本通道提交语义。"""
        import base64

        from illusion.engine.messages import ImageAttachment

        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_process_line", AsyncMock(return_value=True))
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        session.busy = True
        image = ImageAttachment(
            id="img-1",
            filename="a.png",
            mime="image/png",
            data=base64.b64encode(b"\x89PNG\r\n\x1a\npayload").decode(),
        )

        await host._dispatch_request(
            FrontendRequest(
                type="submit_line", line="看这张图", images=[image], request_id="req-1", session_id="a"
            )
        )
        assert len(session.pending_inputs) == 1
        queued = session.pending_inputs[0]
        assert queued.images[0].id == "img-1"
        assert queued.treat_as_text is True
        payload = host._queue_payload(session)
        assert payload[0]["request_id"] == "req-1"

    @pytest.mark.asyncio
    async def test_queue_action_remove_missing_item_reports_error(self, monkeypatch):
        """移除不存在的队列项返回失败回执并重发队列快照。"""
        host = _make_host()
        host._web_api = WebApiDispatcher(host)
        _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        await host._dispatch_request(
            FrontendRequest(
                type="web_queue_action", queue_action="remove", queue_item_id="missing", session_id="a"
            )
        )
        results = [e for e in emitted if e.type == "web_queue_action_result"]
        assert results and results[-1].success is False
        assert results[-1].error
        assert any(e.type == "web_queue" for e in emitted)

    @pytest.mark.asyncio
    async def test_queue_full_rejects_new_submit(self, monkeypatch):
        """队列达到上限后新提交被拒绝并返回错误反馈，不无限占用内存。"""
        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr("illusion.ui.web.ws_host.MAX_PENDING_INPUTS", 1)
        session.busy = True

        await host._dispatch_request(FrontendRequest(type="submit_line", line="first", session_id="a"))
        await host._dispatch_request(FrontendRequest(type="submit_line", line="second", session_id="a"))
        assert [item.line for item in session.pending_inputs] == ["first"]
        results = [e for e in emitted if e.type == "command_result"]
        assert results and results[-1].command_result_data
        assert results[-1].command_result_data["type"] == "error"
        assert "队列" in results[-1].command_result_data["message"]

    @pytest.mark.asyncio
    async def test_goal_action_disabled_error_is_localized(self, monkeypatch):
        """GoalBar 失败回执使用本地化文案，不返回裸英文错误。"""
        host = _make_host()
        session = _make_session(host, "a")
        session.engine.goal_service = None
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(
            "illusion.config.i18n.t",
            lambda key, **_: "目标功能已禁用" if key == "goal_error_disabled" else key,
        )
        await host._dispatch_request(
            FrontendRequest(type="goal_action", goal_action="pause", session_id="a")
        )
        results = [e for e in emitted if e.type == "goal_action_result"]
        assert results and results[-1].success is False
        assert results[-1].goal_error == {
            "code": "goal-disabled",
            "message": "目标功能已禁用",
        }

    @pytest.mark.asyncio
    async def test_stop_no_active_task_still_drains_pending_queue(self, monkeypatch):
        """无活动任务时停止仍调度待发送队列，不因提前返回遗留消息。"""
        from illusion.ui.web.session_runtime import QueuedInput

        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        session.pending_inputs.append(QueuedInput(id="q-1", line="next"))
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(
            "illusion.ui.runtime.stop_session_work", AsyncMock(return_value=False)
        )
        schedule = MagicMock()
        monkeypatch.setattr(host, "_schedule_followup", schedule)

        await host._stop_active_line("a")
        schedule.assert_called_once_with(session)
        assert any(e.type == "command_result" for e in emitted)

    @pytest.mark.asyncio
    async def test_preempt_active_line_stops_current_and_starts_queued(self, monkeypatch):
        """抢占中断当前任务后立即消费队首输入。"""
        from illusion.ui.web.session_runtime import QueuedInput

        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        async def fake_process_line(sess: SessionRuntime, line: str, **kwargs: Any) -> bool:
            del sess, kwargs
            processed.append(line)
            return True

        async def fake_auto_work(sess: SessionRuntime) -> None:
            del sess

        async def fake_stop(
            engine: Any, bundle: Any, task: Any, *, session_ids: Any = None, pause_goal: bool = True
        ) -> bool:
            del engine, bundle, session_ids
            pause_goal_seen.append(pause_goal)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            return True

        processed: list[str] = []
        pause_goal_seen: list[bool] = []
        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_process_line", fake_process_line)
        monkeypatch.setattr(host, "_auto_work", fake_auto_work)
        monkeypatch.setattr(host, "_update_phase", AsyncMock())
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())
        monkeypatch.setattr(host, "_session_state_payload", MagicMock(return_value={}))
        monkeypatch.setattr(
            host, "_status_snapshot", MagicMock(return_value=BackendEvent(type="state_snapshot", state={}))
        )
        monkeypatch.setattr("illusion.ui.runtime.stop_session_work", fake_stop)

        async def long_task() -> None:
            await asyncio.sleep(10)

        active = asyncio.create_task(long_task())
        session.active_line_task = active
        session.busy = True
        session.pending_inputs.append(QueuedInput(id="q-1", line="next", treat_as_text=True))

        await host._preempt_active_line(session, expected_task=active)
        next_task = session.active_line_task
        assert next_task is not None and next_task is not active
        await next_task
        assert processed == ["next"]
        assert session.pending_inputs == []
        assert pause_goal_seen == [False]
        assert "line_complete" in [event.type for event in emitted]

    @pytest.mark.asyncio
    async def test_stop_targets_only_requested_session(self, monkeypatch):
        """stop 只取消目标会话的行任务，其他会话任务不受影响。"""
        host = _make_host()
        _make_session(host, "a")
        session_b = _make_session(host, "b")
        host._active_session_id = "a"
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        monkeypatch.setattr(host, "_push_sessions", AsyncMock())

        # 会话 B 有一个运行中的行任务（长任务）
        async def long_task():
            await asyncio.sleep(10)

        task_b = asyncio.create_task(long_task())
        session_b.active_line_task = task_b
        session_b.busy = True

        # 会话 A 没有任务 → stop(A) 提示无活动任务
        await host._stop_active_line("a")
        assert not task_b.done(), "stop(A) 不应影响会话 B 的任务"
        # 会话 B 的任务被取消
        await host._stop_active_line("b")
        assert task_b.cancelled() or task_b.done()


class TestSessionRegistry:
    """会话运行时注册表测试"""

    @pytest.mark.asyncio
    async def test_create_session_builds_independent_engine(self, monkeypatch):
        """新建会话生成新 ID 与独立引擎，不触碰共享 bundle。"""
        host = _make_host()
        fake_engine = MagicMock()
        fake_engine._tool_metadata = {}
        fake_engine._background_tracker = MagicMock()
        fake_engine.current_context_tokens.return_value = 0
        fake_engine.messages = []
        monkeypatch.setattr(
            "illusion.ui.web.ws_host.build_session_engine",
            lambda *a, **k: fake_engine,
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_host.build_session_bundle",
            lambda bundle, sid, engine: MagicMock(engine=engine, session_id=sid),
        )

        session = await host._create_session()

        assert session.session_id
        assert session.session_id in host._sessions
        assert session.engine is fake_engine
        # 初始 bundle 的引擎未被替换
        assert host._bundle.engine is not fake_engine

    @pytest.mark.asyncio
    async def test_create_session_clears_stale_session_name(self, monkeypatch):
        """新建会话清除工作区共享 app_state 的 session_name 残留。

        回归：重命名会话后删除，残留名称会污染新会话——新会话首条消息
        落盘时 _save_session_snapshot 会把它写入新会话的 meta.title，
        导致新会话继承上一次的会话名称。新建会话必须重置该共享字段。
        """
        host = _make_host()
        # 模拟上一会话重命名残留：共享 app_state 已写入 session_name
        host._bundle.app_state.get.return_value = MagicMock(
            session_name="旧会话名称", ui_language="zh-CN"
        )
        fake_engine = MagicMock()
        fake_engine._tool_metadata = {}
        fake_engine._background_tracker = MagicMock()
        fake_engine.current_context_tokens.return_value = 0
        fake_engine.messages = []
        monkeypatch.setattr(
            "illusion.ui.web.ws_host.build_session_engine",
            lambda *a, **k: fake_engine,
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_host.build_session_bundle",
            lambda bundle, sid, engine: MagicMock(
                engine=engine, session_id=sid, app_state=bundle.app_state, cwd=bundle.cwd
            ),
        )

        await host._create_session()

        # 共享 app_state 的 session_name 残留已被清除，不再污染新会话
        host._bundle.app_state.set.assert_called_once_with(session_name="")

    @pytest.mark.asyncio
    async def test_set_active_session_clears_stale_session_name(self, monkeypatch):
        """切换活跃会话清除共享 app_state 的 session_name 残留。

        回归：重命名当前会话后切到"已创建但未输入首条消息"的空会话，
        残留名称会污染该空会话（首条消息落盘时写入 meta.title）。
        切换活跃会话必须重置该共享字段。
        """
        host = _make_host()
        session = _make_session(host, "a")
        # 模拟上一会话重命名残留
        host._bundle.app_state.get.return_value = MagicMock(
            session_name="旧会话名称", ui_language="zh-CN"
        )

        host._set_active_session("a")

        # 切换时同步 session_id 并清除 session_name 残留
        session.bundle.app_state.set.assert_called_once_with(session_id="a", session_name="")

    @pytest.mark.asyncio
    async def test_dispose_session_removes_runtime(self, monkeypatch):
        """释放会话运行时：取消行任务并关闭引擎。"""
        host = _make_host()
        session = _make_session(host, "a")
        host._active_session_id = "a"
        closed: list[str] = []
        session.engine.aclose = AsyncMock(side_effect=lambda: closed.append("a"))  # type: ignore[attr-defined]

        await host._dispose_session("a")

        assert "a" not in host._sessions
        assert closed == ["a"]
        assert host._active_session_id is None


class TestEvictionAndRestoreSafety:
    """淘汰与恢复失败的安全保障测试"""

    @pytest.mark.asyncio
    async def test_dispose_session_stops_owned_tasks(self, monkeypatch):
        """释放会话运行时必须停止其归属的后台任务（防完成通知污染其他会话）。"""
        host = _make_host()
        session = _make_session(host, "a")
        stopped: list[list[str]] = []

        async def fake_stop_all(bundle, *, session_ids=None):
            stopped.append(session_ids or [])

        monkeypatch.setattr(
            "illusion.ui.runtime.stop_all_tasks", fake_stop_all
        )
        session.engine.aclose = AsyncMock()  # type: ignore[attr-defined]

        await host._dispose_session("a")

        assert stopped == [["a"]], "dispose 必须停止该会话归属的后台任务"

    @pytest.mark.asyncio
    async def test_restore_failure_closes_engine(self, monkeypatch):
        """恢复失败时必须关闭已创建的引擎（防运行时泄漏）。"""
        host = _make_host()
        host._emit = AsyncMock()
        host._push_sessions = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._session_state_payload = MagicMock(return_value={})
        host._ws_closed = False
        host._set_active_session = MagicMock()
        host._refresh_session_display = MagicMock()
        host._maybe_evict_sessions = MagicMock()
        host._schedule_followup = MagicMock()
        host._push_resources = AsyncMock()
        host._push_models = AsyncMock()

        fake_engine = MagicMock()
        fake_engine._tool_metadata = {}
        fake_engine._background_tracker = MagicMock()
        fake_engine.aclose = AsyncMock()  # type: ignore[attr-defined]
        # 多工作区：磁盘 meta 存在 → 定位到默认工作区后再走恢复流程
        monkeypatch.setattr(
            "illusion.services.session_storage.read_meta",
            lambda cwd, sid: {"session_id": sid, "cwd": cwd} if sid == "s1" else None,
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api.build_session_engine",
            lambda *a, **k: fake_engine,
        )
        monkeypatch.setattr(
            "illusion.ui.runtime.build_session_bundle",
            lambda bundle, sid, engine: MagicMock(engine=engine, session_id=sid),
        )

        async def failing_resume(args, context):
            raise RuntimeError("磁盘损坏")

        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._resume_handler", failing_resume
        )
        dispatcher = WebApiDispatcher(host)

        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_restore_session", session_id="s1")
        await dispatcher.handle(req)

        # 失败路径：运行时已移除、引擎已关闭、completed 携带错误
        assert "s1" not in host._sessions
        fake_engine.aclose.assert_awaited_once()
        calls = host._emit.call_args_list
        completed = next(c.args[0] for c in calls if c.args[0].type == "web_restore_completed")
        assert completed.web_error is not None

    def test_orphan_task_completion_returns_none(self):
        """无归属任务（其他连接的 host 创建）路由返回 None，完成通知被丢弃。"""
        host = _make_host()
        _make_session(host, "a")
        orphan = MagicMock()
        orphan.metadata = {}
        assert host._route_task_completion(orphan) is None


class TestTaskCompletionRouting:
    """后台任务完成通知按归属会话路由测试"""

    def test_route_task_completion_by_owner(self):
        """任务带 owner_session_id → 路由到对应会话；无归属 → None。"""
        host = _make_host()
        session_a = _make_session(host, "a")
        _make_session(host, "b")
        assert session_a is not None

        owned = MagicMock()
        owned.metadata = {"owner_session_id": "a"}
        assert host._route_task_completion(owned) is session_a

        # 无归属任务（启动期/terminal 遗留）→ None（调用方回退初始引擎）
        orphan = MagicMock()
        orphan.metadata = {}
        assert host._route_task_completion(orphan) is None

        # 归属已淘汰会话的任务 → None（避免投递到错误 tracker）
        stale = MagicMock()
        stale.metadata = {"owner_session_id": "gone"}
        assert host._route_task_completion(stale) is None

    def test_owner_stamp_on_task_creation(self):
        """任务创建时 stamp 归属会话（contextvar 传播）。"""
        import asyncio

        from illusion.tasks.manager import get_task_manager, session_owner_ctx

        manager = get_task_manager()
        task_id = None

        async def run():
            nonlocal task_id
            token = session_owner_ctx.set("session-x")
            try:
                record = manager.create_pending_task(
                    subject="s", description="d"
                )
                task_id = record.id
                assert record.metadata.get("owner_session_id") == "session-x"
            finally:
                session_owner_ctx.reset(token)

        asyncio.run(run())
        assert task_id is not None

    def test_powershell_background_stamps_owner(self):
        """powershell 后台任务经 manager 统一创建，归属 stamp 与 bash 共用同一路径。"""
        import inspect

        from illusion.tasks.manager import BackgroundTaskManager
        from illusion.tools import powershell_tool

        assert "register_shell_process" in inspect.getsource(powershell_tool)
        register_src = inspect.getsource(BackgroundTaskManager.register_shell_process)
        assert "_stamp_owner_session" in register_src
        assert "owner_session_id" in inspect.getsource(BackgroundTaskManager._stamp_owner_session)


class TestPushSessions:
    """会话列表推送测试"""

    @pytest.mark.asyncio
    async def test_push_sessions_merges_memory_and_disk(self, monkeypatch):
        """内存会话（含空会话）与磁盘快照合并；busy/active/in_memory 标记正确。"""
        host = _make_host()
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]
        host._active_session_id = "mem-1"

        # 内存会话：有内容的运行中会话 + 无内容的空会话
        running = _make_session(host, "mem-1")
        running.busy = True
        running.phase = "tool_executing"
        running.message_count = 3
        running.summary = "运行中的会话"
        running.engine.messages = []
        fresh = _make_session(host, "mem-2")
        fresh.engine.messages = []

        # 磁盘快照：一个未 materialized 的旧会话
        monkeypatch.setattr(
            "illusion.services.session_storage.list_session_snapshots",
            lambda cwd, limit=50: [
                {"session_id": "disk-1", "created_at": 1700000000,
                 "message_count": 5, "turn_count": 2, "summary": "旧会话"},
            ],
        )
        monkeypatch.setattr(
            "illusion.services.session_storage.read_meta", lambda cwd, sid: None
        )

        await host._push_sessions()

        sessions_evt = next(e for e in emitted if e.type == "web_sessions")
        items = {i["id"]: i for i in sessions_evt.web_sessions}
        # 有内容的内存会话出现在列表
        assert "mem-1" in items
        # 无内容的纯内存空会话不显示（列表只放有内容的会话，避免"新会话"占位）
        assert "mem-2" not in items
        # 运行中会话携带 busy/phase/active 标记
        assert items["mem-1"]["busy"] is True
        assert items["mem-1"]["phase"] == "tool_executing"
        assert items["mem-1"]["active"] is True
        assert items["mem-1"]["in_memory"] is True
        # 磁盘会话标记未 materialized
        assert items["disk-1"]["in_memory"] is False
        assert items["disk-1"]["active"] is False
        assert sessions_evt.active_session_id == "mem-1"

    @pytest.mark.asyncio
    async def test_event_routing_keeps_session_id(self):
        """会话级事件携带 session_id（前端按此路由）。"""
        host = _make_host()
        session = _make_session(host, "s1")
        emitted: list[BackendEvent] = []

        async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
            # 模拟真实 _emit 的会话标记逻辑
            sid = kwargs.get("session_id")
            if sid:
                event.session_id = sid
            emitted.append(event)

        host._emit = fake_emit  # type: ignore[assignment]

        await host._emit(
            BackendEvent(type="line_complete"), session_id=session.session_id
        )
        assert emitted[-1].session_id == "s1"


class TestWebApiSessionScoping:
    """web_* handler 会话作用域测试"""

    @pytest.mark.asyncio
    async def test_restore_does_not_touch_other_sessions(self, monkeypatch):
        """恢复会话只影响目标会话，其他会话的运行时保持不变。"""
        host = _make_host()
        host._push_sessions = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._session_state_payload = MagicMock(return_value={})
        host._ws_closed = False
        host._set_active_session = MagicMock()
        host._refresh_session_display = MagicMock()
        other = _make_session(host, "other")
        # 预置目标会话（内存路径）
        target = _make_session(host, "target")
        target.engine.messages = []
        dispatcher = WebApiDispatcher(host)

        req = FrontendRequest(type="web_restore_session", session_id="target")
        await dispatcher.handle(req)

        # 其他会话运行时原样保留
        assert host._sessions["other"] is other
        assert host._sessions["target"] is target
        # 恢复切换活跃会话
        host._set_active_session.assert_called_once_with("target")

    @pytest.mark.asyncio
    async def test_restore_creates_runtime_on_demand(self, monkeypatch):
        """目标会话无内存运行时（页面刷新后）：创建独立引擎并从磁盘恢复。"""
        host = _make_host()
        host._push_sessions = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._session_state_payload = MagicMock(return_value={"session_id": "s1"})
        host._ws_closed = False
        host._set_active_session = MagicMock()
        host._refresh_session_display = MagicMock()
        host._maybe_evict_sessions = MagicMock()
        host._schedule_followup = MagicMock()
        host._push_resources = AsyncMock()
        host._push_models = AsyncMock()

        fake_engine = MagicMock()
        fake_engine._tool_metadata = {}
        fake_engine._background_tracker = MagicMock()
        # 多工作区：磁盘 meta 存在 → 定位到默认工作区后再按需物化
        monkeypatch.setattr(
            "illusion.services.session_storage.read_meta",
            lambda cwd, sid: {"session_id": sid, "cwd": cwd} if sid == "s1" else None,
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api.build_session_engine",
            lambda *a, **k: fake_engine,
        )
        monkeypatch.setattr(
            "illusion.ui.runtime.build_session_bundle",
            lambda bundle, sid, engine: MagicMock(engine=engine, session_id=sid),
        )

        async def fake_resume_handler(args, context):
            result = MagicMock()
            result.restored_session_id = "s1"
            result.replay_messages = []
            return result

        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._resume_handler", fake_resume_handler
        )
        dispatcher = WebApiDispatcher(host)
        dispatcher._push_resources = AsyncMock()
        dispatcher._push_models = AsyncMock()

        req = FrontendRequest(type="web_restore_session", session_id="s1")
        await dispatcher.handle(req)

        assert "s1" in host._sessions
        assert host._sessions["s1"].engine is fake_engine
        host._set_active_session.assert_called_once_with("s1")
        # 恢复出的 active goal 应交给空闲驱动器继续续跑
        host._schedule_followup.assert_called_once_with(host._sessions["s1"])


class TestMediaPathResolution:
    def test_relative_doc_dir_is_anchored_to_workspace(self, tmp_path):
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        docs = tmp_path / "docs"
        docs.mkdir()
        target, roots = WebApiDispatcher._resolve_media_target(tmp_path, "img.png", "docs")
        assert target == (docs / "img.png").resolve()
        assert tmp_path.resolve() in roots
        assert docs.resolve() in roots

    def test_absolute_doc_dir_is_outside_workspace_root(self, tmp_path):
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        outside = tmp_path.parent / "media-root"
        outside.mkdir(exist_ok=True)
        target, roots = WebApiDispatcher._resolve_media_target(tmp_path, "a.png", str(outside))
        assert target == (outside / "a.png").resolve()
        assert outside.resolve() in roots

    def test_absolute_media_outside_roots_is_detected(self, tmp_path):
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        target, roots = WebApiDispatcher._resolve_media_target(tmp_path, "/etc/passwd", "docs")
        assert not any(target == root or root in target.parents for root in roots)

@pytest.mark.asyncio
async def test_submit_while_auto_busy_is_queued_and_runs_before_auto_work(monkeypatch):
    """自动回合（后台通知/goal 续跑）运行期间的提交入队，空闲后优先执行。"""
    host = _make_host()
    session = _make_session(host, "a")
    host._active_session_id = "a"
    emitted: list[BackendEvent] = []

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        del kwargs
        emitted.append(event)

    async def fake_process_line(sess: SessionRuntime, line: str, **kwargs: Any) -> bool:
        del sess, kwargs
        processed.append(line)
        return True

    async def fake_auto_work(sess: SessionRuntime) -> None:
        del sess

    processed: list[str] = []
    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_process_line", fake_process_line)
    monkeypatch.setattr(host, "_auto_work", fake_auto_work)
    monkeypatch.setattr(host, "_finish_session_line", AsyncMock())
    monkeypatch.setattr(host, "_update_phase", AsyncMock())
    monkeypatch.setattr(host, "_push_sessions", AsyncMock())
    monkeypatch.setattr(host, "_status_snapshot", MagicMock(return_value=MagicMock()))

    session.busy = True
    await host._dispatch_request(
        FrontendRequest(type="submit_line", line="queued message", session_id="a")
    )
    assert len(session.pending_inputs) == 1
    assert not [event for event in emitted if event.type == "error"]

    session.busy = False
    host._schedule_followup(session)
    task = session.active_line_task
    assert task is not None
    await task
    assert processed == ["queued message"]
    assert session.pending_inputs == []

@pytest.mark.asyncio
async def test_auto_work_does_not_clobber_user_turn(monkeypatch):
    """自动回合收尾时若用户回合已接管会话，不得清 busy / active_line_task。"""
    host = _make_host()
    session = _make_session(host, "a")
    session.busy = False
    holders: list[asyncio.Task[None]] = []

    class _Driver:
        def __init__(self, engine: Any) -> None:
            del engine

        def pending_kind(self) -> str:
            return "background"

        async def next_work(self) -> SessionWork:
            return SessionWork(kind="background")

    async def fake_process(sess: SessionRuntime) -> bool:
        # 模拟 _finish_session_line 释放 busy 后用户回合接管
        sess.busy = False
        sentinel = asyncio.create_task(asyncio.sleep(30))
        holders.append(sentinel)
        sess.active_line_task = sentinel
        sess.busy = True
        return True

    monkeypatch.setattr("illusion.ui.web.ws_host.SessionDriver", _Driver)
    monkeypatch.setattr(host, "_process_bg_completions", fake_process)
    await host._auto_work(session)

    assert session.active_line_task is holders[0]
    assert session.busy is True
    holders[0].cancel()
    await asyncio.gather(holders[0], return_exceptions=True)


@pytest.mark.asyncio
async def test_auto_work_emits_line_started_for_background(monkeypatch):
    """后台完成恢复未出模型输出前先下发 line_started，前端立即进入运行态。"""
    host = _make_host()
    session = _make_session(host, "a")
    session.engine._background_tracker.has_completions.return_value = True
    emitted: list[BackendEvent] = []
    before_process: list[list[str]] = []

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        if kwargs.get("session_id"):
            event.session_id = kwargs["session_id"]
        emitted.append(event)

    async def fake_process(sess: SessionRuntime) -> bool:
        del sess
        before_process.append([e.type for e in emitted])
        return True

    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_process_bg_completions", fake_process)
    monkeypatch.setattr(host, "_schedule_followup", MagicMock())

    await host._auto_work(session)

    assert [e.type for e in emitted] == ["line_started"]
    assert emitted[0].session_id == "a"
    assert before_process == [["line_started"]]
    assert session.phase == "thinking"


@pytest.mark.asyncio
async def test_auto_work_announces_goal_before_preparing_work(monkeypatch):
    """goal 续跑在准备阶段（含验证）前即下发 line_started 与等待类型。"""
    host = _make_host()
    session = _make_session(host, "a")
    emitted: list[BackendEvent] = []

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        if kwargs.get("session_id"):
            event.session_id = kwargs["session_id"]
        emitted.append(event)

    seen_at_prepare: list[list[str]] = []

    class _Driver:
        def __init__(self, engine: Any) -> None:
            del engine

        def pending_kind(self) -> str:
            return "goal"

        async def next_work(self) -> SessionWork:
            seen_at_prepare.append([e.type for e in emitted])
            return SessionWork(kind="goal", prompt="goal prompt")

    async def fake_process(sess: SessionRuntime, work: SessionWork) -> None:
        del sess, work
        seen_at_prepare.append([e.type for e in emitted])

    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_schedule_followup", MagicMock())
    monkeypatch.setattr("illusion.ui.web.ws_host.SessionDriver", _Driver)
    monkeypatch.setattr(host, "_process_goal_work", fake_process)
    session.engine.goal_service = SimpleNamespace(
        record=SimpleNamespace(status="active", continuations=0, last_verification=None)
    )

    await host._auto_work(session)

    assert [e.type for e in emitted] == ["line_started", "goal_status"]
    assert emitted[1].goal_status is not None
    assert emitted[1].goal_status["kind"] == "starting"
    assert seen_at_prepare == [["line_started", "goal_status"]] * 2


@pytest.mark.asyncio
async def test_auto_work_releases_line_when_announced_work_vanishes(monkeypatch):
    """宣告运行态后工作未成立（验证期间目标被清除等）：清指示并收尾释放 busy。"""
    host = _make_host()
    session = _make_session(host, "a")
    emitted: list[BackendEvent] = []

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        if kwargs.get("session_id"):
            event.session_id = kwargs["session_id"]
        emitted.append(event)

    finish = AsyncMock()

    class _Driver:
        def __init__(self, engine: Any) -> None:
            del engine

        def pending_kind(self) -> str:
            return "goal"

        async def next_work(self) -> None:
            return None

    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_finish_session_line", finish)
    monkeypatch.setattr("illusion.ui.web.ws_host.SessionDriver", _Driver)
    session.engine.goal_service = SimpleNamespace(
        record=SimpleNamespace(status="active", continuations=0, last_verification=None)
    )

    await host._auto_work(session)

    assert [e.type for e in emitted] == ["line_started", "goal_status", "goal_status"]
    assert emitted[2].goal_status == {"kind": "idle"}
    finish.assert_awaited_once_with(session)
    assert session.busy is False


@pytest.mark.asyncio
async def test_auto_work_announces_when_pending_kind_missed(monkeypatch):
    """pending_kind 预判为空但 next_work 返回工作时补发 line_started。"""
    host = _make_host()
    session = _make_session(host, "a")
    emitted: list[BackendEvent] = []
    before_process: list[list[str]] = []

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        if kwargs.get("session_id"):
            event.session_id = kwargs["session_id"]
        emitted.append(event)

    async def fake_process(sess: SessionRuntime) -> bool:
        del sess
        before_process.append([e.type for e in emitted])
        return True

    class _Driver:
        def __init__(self, engine: Any) -> None:
            del engine

        def pending_kind(self) -> None:
            return None

        async def next_work(self) -> SessionWork:
            return SessionWork(kind="background")

    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_process_bg_completions", fake_process)
    monkeypatch.setattr(host, "_schedule_followup", MagicMock())
    monkeypatch.setattr("illusion.ui.web.ws_host.SessionDriver", _Driver)

    await host._auto_work(session)

    assert [e.type for e in emitted] == ["line_started"]
    assert before_process == [["line_started"]]


@pytest.mark.asyncio
async def test_auto_work_reschedules_when_completion_arrives_while_preparing(monkeypatch):
    """goal 验证准备期间到达的后台完成通知：不丢失，收尾后继续调度。"""
    host = _make_host()
    session = _make_session(host, "a")
    emitted: list[BackendEvent] = []
    finish = AsyncMock()
    schedule = MagicMock()

    async def fake_emit(event: BackendEvent, **kwargs: Any) -> None:
        if kwargs.get("session_id"):
            event.session_id = kwargs["session_id"]
        emitted.append(event)

    class _Driver:
        def __init__(self, engine: Any) -> None:
            del engine

        def pending_kind(self) -> str:
            return "goal"

        async def next_work(self) -> None:
            # 模拟 goal 验证等待期间后台任务完成（完成通知入队）
            session.engine._background_tracker.has_completions.return_value = True

    monkeypatch.setattr(host, "_emit", fake_emit)
    monkeypatch.setattr(host, "_finish_session_line", finish)
    monkeypatch.setattr(host, "_schedule_followup", schedule)
    monkeypatch.setattr("illusion.ui.web.ws_host.SessionDriver", _Driver)
    session.engine.goal_service = SimpleNamespace(
        record=SimpleNamespace(status="active", continuations=0, last_verification=None)
    )

    await host._auto_work(session)

    assert [e.type for e in emitted] == ["line_started", "goal_status", "goal_status"]
    finish.assert_awaited_once_with(session)
    schedule.assert_called_once_with(session)
