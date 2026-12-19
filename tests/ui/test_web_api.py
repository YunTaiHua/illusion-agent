"""WebApiDispatcher 单元测试模块

验证 Web 专属请求分发器能正确路由 web_* 请求。
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from illusion.browser.base import TabInfo
from illusion.config.paths import get_config_dir, get_config_file_path
from illusion.config.settings import load_settings
from illusion.ui.protocol import FrontendRequest
from illusion.ui.runtime import build_runtime
from illusion.ui.web.ws_host import WebBackendHost, WebHostConfig, _cwd_key, _WorkspaceState
from illusion.ui.web.ws_web_api import WebApiDispatcher


class TestWebApiDispatcherRouting:
    """WebApiDispatcher 请求路由测试"""

    @pytest.fixture
    def dispatcher(self, tmp_path):
        """创建带 mock emit 的分发器"""
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._push_sessions = AsyncMock()
        dispatcher = WebApiDispatcher(host)
        return dispatcher

    def test_dispatcher_constructable(self, dispatcher):
        """测试分发器可构造并持有 host 引用"""
        assert dispatcher._host is not None

    def test_dispatch_table_covers_all_web_types(self, dispatcher):
        """测试 dispatch 表覆盖全部 web_* 请求类型（防御：新增类型必须注册 handler）"""
        from illusion.ui.protocol import FrontendRequest

        table = dispatcher._dispatch_table()
        web_types = [
            t
            for t in FrontendRequest.model_fields["type"].annotation.__args__
            if t.startswith("web_")
        ]
        for wt in web_types:
            assert wt in table, f"web 请求类型 {wt} 未注册 handler"

    @pytest.mark.asyncio
    async def test_handle_isolates_handler_exception(self, monkeypatch, tmp_path):
        """测试 handle 捕获处理异常并发 error 事件，不向主循环冒泡（回归：异常拖垮 host）"""
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        dispatcher = WebApiDispatcher(host)

        # 让 handle_web_restore_session 抛异常
        async def boom(request):
            raise RuntimeError("模拟 resume_handler 内部失败")
        monkeypatch.setattr(dispatcher, "handle_web_restore_session", boom)

        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_restore_session", session_id="s1")
        # 不应抛异常
        await dispatcher.handle(req)
        calls = host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "error" in types

    @pytest.mark.asyncio
    async def test_failed_query_completes_only_the_originating_request(self, dispatcher, monkeypatch):
        monkeypatch.setattr(dispatcher, "handle_web_query", AsyncMock(side_effect=RuntimeError("failed")))
        await dispatcher.handle(FrontendRequest(
            type="web_query", command="compact", session_id="s1", request_id="q1",
        ))
        dispatcher._host._emit.assert_awaited_once()
        call = dispatcher._host._emit.await_args
        event = call.args[0]
        assert call.kwargs["session_id"] == "s1"
        assert (event.type, event.web_request_id, event.is_error) == ("web_query_result", "q1", True)
        assert "failed" in event.web_query_payload


class TestWebHostDispatch:
    """ws_host 主循环分发 web_* 请求到 WebApiDispatcher 测试"""

    def test_host_holds_web_api_dispatcher(self):
        """测试 WebBackendHost 实例持有 _web_api 属性"""
        from illusion.ui.web.ws_host import WebBackendHost, WebHostConfig
        host = WebBackendHost(WebHostConfig(model="test-model"), MagicMock())
        assert hasattr(host, "_web_api")
        assert host._web_api is not None


class TestWebRequestSessions:
    """web_request_sessions 会话列表拉取测试"""

    @pytest.fixture
    def dispatcher_with_bundle(self, monkeypatch, tmp_path):
        """创建带 mock bundle 和 session_storage 的分发器"""
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        host._push_sessions = AsyncMock()
        dispatcher = WebApiDispatcher(host)

        # mock session_storage.list_session_snapshots
        fake_sessions = [
            {"session_id": "s1", "created_at": 1700000000, "message_count": 5, "summary": "测试会话1"},
            {"session_id": "s2", "created_at": 1700000100, "message_count": 3, "summary": "测试会话2"},
        ]
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._list_session_snapshots",
            lambda cwd, limit=20: fake_sessions,
        )
        return dispatcher

    @pytest.mark.asyncio
    async def test_request_sessions_delegates_to_host_push(self, dispatcher_with_bundle):
        """测试拉取会话列表委托给 host._push_sessions（会话列表合并逻辑在 host）"""
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_request_sessions")
        await dispatcher_with_bundle.handle(req)
        dispatcher_with_bundle._host._push_sessions.assert_awaited_once()


class TestWebRestoreSession:
    """web_restore_session 零 suppress 恢复流程测试"""

    @pytest.fixture
    def dispatcher_restore(self, monkeypatch, tmp_path):
        """创建带 mock 恢复流程的分发器。

        预置内存会话（s1），验证"运行时已存在 → 直接从引擎重建转录"路径。
        """
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._ws_closed = False  # 模拟 WebSocket 处于连接状态
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.session_id = "old-sid"
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        host._push_sessions = AsyncMock()
        host._session_state_payload = MagicMock(return_value={"session_id": "restored-sid"})
        host._refresh_session_display = MagicMock()
        host._set_active_session = MagicMock()
        # 预置内存会话：恢复走"已存在"分支，不触碰磁盘
        memory_session = MagicMock()
        memory_session.session_id = "restored-sid"
        memory_session.engine.messages = []
        memory_session.bundle = MagicMock()
        memory_session.bundle.cwd = str(tmp_path)
        host._sessions = {"s1": memory_session}
        host._active_session_id = "old-sid"
        dispatcher = WebApiDispatcher(host)
        return dispatcher

    @pytest.mark.asyncio
    async def test_restore_emits_started_and_completed(self, dispatcher_restore):
        """测试恢复流程发送 web_restore_started 与 web_restore_completed"""
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_restore_session", session_id="s1")
        await dispatcher_restore.handle(req)
        calls = dispatcher_restore._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "web_restore_started" in types
        assert "web_restore_completed" in types
        # web_restore_completed 必须携带 state 快照
        completed = next(c.args[0] for c in calls if c.args[0].type == "web_restore_completed")
        assert completed.state is not None
        assert completed.session_id == "restored-sid"
        # 恢复已存在会话应切换为活跃会话
        dispatcher_restore._host._set_active_session.assert_called_once_with("restored-sid")

    @pytest.mark.asyncio
    async def test_restore_carries_pending_queue_payload(self, dispatcher_restore):
        """恢复流程的 web_restore_completed 携带待发送队列快照。"""
        from illusion.ui.protocol import FrontendRequest

        host = dispatcher_restore._host
        queue = [{"id": "q-1", "text": "next", "images": []}]
        host._queue_payload = MagicMock(return_value=queue)
        await dispatcher_restore.handle(
            FrontendRequest(type="web_restore_session", session_id="s1")
        )
        calls = host._emit.call_args_list
        completed = next(c.args[0] for c in calls if c.args[0].type == "web_restore_completed")
        assert completed.web_queue == queue
        host._queue_payload.assert_called_once()

    @pytest.mark.asyncio
    async def test_restore_no_select_request_or_command_result(self, dispatcher_restore):
        """测试恢复流程不产生 select_request/command_result（零 suppress 保证）"""
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_restore_session", session_id="s1")
        await dispatcher_restore.handle(req)
        calls = dispatcher_restore._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "select_request" not in types
        assert "command_result" not in types


    @pytest.mark.asyncio
    async def test_restore_schedules_active_goal(self, dispatcher_restore):
        """恢复带 active goal 的会话后启动自动续跑调度。"""
        from illusion.goal.model import GoalSettings
        from illusion.goal.service import GoalService
        from illusion.ui.protocol import FrontendRequest

        session = dispatcher_restore._host._sessions["s1"]
        service = GoalService(GoalSettings())
        service.create("ship it")
        session.engine.goal_service = service
        session.busy = False
        session.stopping = False

        await dispatcher_restore.handle(
            FrontendRequest(type="web_restore_session", session_id="s1")
        )

        dispatcher_restore._host._schedule_followup.assert_called_once_with(session)


class _FakeEngine:
    """最小 engine 模拟：attach_session 以 store 为唯一权威（与真实 QueryEngine 一致）。

    真实 QueryEngine.attach_session 会将 session_id 设为 store.session_id，
    MagicMock 无法表达该行为，故用本类替代，使测试能精确断言
    "bundle.session_id 与 store 指向同一会话目录"。
    """

    def __init__(self, session_id: str = "old-sid") -> None:
        self.session_id = session_id
        self.store = None

    def attach_session(self, store) -> None:
        self.store = store
        self.session_id = store.session_id

    def clear(self) -> None:
        pass

    def full_reset(self) -> None:
        self.session_id = ""
        self.store = None

    # sync_app_state 依赖的只读方法
    def set_max_turns(self, _n) -> None:
        pass

    def current_context_tokens(self) -> int:
        return 0

    @property
    def last_api_usage(self):
        return None

    @property
    def total_usage(self):
        return MagicMock(input_tokens=0, output_tokens=0,
                         cache_read_input_tokens=0, cache_creation_input_tokens=0)


class TestWebNewAndDeleteSession:
    """web_new_session 与 web_delete_sessions 测试（多会话架构）"""

    @pytest.fixture
    def dispatcher(self, monkeypatch, tmp_path):
        """多会话架构下新建/删除会话的 mock 宿主。

        新建会话由 host._create_session 负责（真实实现在 host 层测试覆盖），
        此处 mock 返回预置的会话运行时。
        """
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.session_id = "old-sid"
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        host._push_sessions = AsyncMock()
        host._session_state_payload = MagicMock(return_value={"session_id": "new-sid"})
        host._dispose_session = AsyncMock()
        new_session = MagicMock()
        new_session.session_id = "new-sid"
        new_session.bundle = MagicMock()
        new_session.bundle.cwd = str(tmp_path)
        host._create_session = AsyncMock(return_value=new_session)
        host._sessions = {}
        host._active_session_id = "old-sid"
        dispatcher = WebApiDispatcher(host)
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._list_session_snapshots", lambda cwd, limit=20: []
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._delete_session_by_id", lambda cwd, sid: True
        )
        return dispatcher

    @pytest.mark.asyncio
    async def test_delete_sessions_calls_file_history_cleanup(self, monkeypatch, tmp_path):
        """测试删除会话时必须调用对应 file-history 目录清理（与 CLI 对齐）。

        根因：file-history 备份目录独立于会话目录树存储，必须显式调用
        cleanup_file_history/session_id 否则产生磁盘泄漏。
        """
        from illusion.ui.protocol import FrontendRequest
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.session_id = "current-sid"
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        host._push_sessions = AsyncMock()
        host._dispose_session = AsyncMock()
        host._create_session = AsyncMock()
        host._session_state_payload = MagicMock(return_value={})
        host._sessions = {}
        host._active_session_id = "current-sid"

        dispatcher = WebApiDispatcher(host)

        cleanup_calls: list[str] = []
        cleanup_all_calls: list[int] = []

        def fake_cleanup(sid: str) -> None:
            cleanup_calls.append(sid)

        def fake_cleanup_all() -> int:
            cleanup_all_calls.append(1)
            return 0

        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._list_session_snapshots",
            lambda cwd, limit=20: [{"session_id": "s1"}, {"session_id": "s2"}],
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._delete_session_by_id",
            lambda cwd, sid: True,
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._cleanup_file_history",
            fake_cleanup,
        )
        # _cleanup_all_file_histories 已从 ws_web_api 移除（delete_all 改为
        # 按会话清理）；cleanup_all_calls 用于断言该函数绝不被调用

        # 场景一：批量删除指定会话
        req = FrontendRequest(type="web_delete_sessions", session_ids=["s1", "s2"])
        await dispatcher.handle(req)
        # 两个会话都应该清理 file-history
        assert set(cleanup_calls) == {"s1", "s2"}, (
            f"每个被删会话都应调用 cleanup_file_history，实际调用={cleanup_calls}"
        )
        cleanup_calls.clear()

        # 场景二：删除全部会话
        req2 = FrontendRequest(type="web_delete_sessions", delete_all=True)
        await dispatcher.handle(req2)
        # delete_all 限定当前工作区：按会话逐个清理 file-history，
        # 不再调用 cleanup_all_file_histories（会清掉所有工作区的撤销历史）
        assert set(cleanup_calls) == {"s1", "s2"}, (
            f"delete_all 应按会话清理 file-history，实际调用={cleanup_calls}"
        )
        assert len(cleanup_all_calls) == 0, (
            "delete_all 不应调用 cleanup_all_file_histories（避免误删其他工作区历史）"
        )

    @pytest.mark.asyncio
    async def test_new_session_emits_web_restore_completed_empty(self, dispatcher):
        """测试新建会话：创建独立运行时并发送空 transcript 的 web_restore_completed"""
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_new_session")
        await dispatcher.handle(req)
        # 新建会话应调用 host._create_session 并切换活跃会话
        dispatcher._host._create_session.assert_awaited_once()
        dispatcher._host._set_active_session.assert_called_once_with("new-sid")
        calls = dispatcher._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "web_restore_completed" in types
        completed = next(c.args[0] for c in calls if c.args[0].type == "web_restore_completed")
        assert completed.session_id == "new-sid"
        assert completed.items == []

    @pytest.mark.asyncio
    async def test_new_session_does_not_touch_existing_sessions(self, dispatcher):
        """测试新建会话不影响已有会话的运行时（多会话并发核心保证）"""
        from illusion.ui.protocol import FrontendRequest
        existing = MagicMock()
        existing.session_id = "old-sid"
        dispatcher._host._sessions = {"old-sid": existing}
        req = FrontendRequest(type="web_new_session")
        await dispatcher.handle(req)
        # 旧会话运行时必须原样保留
        assert dispatcher._host._sessions["old-sid"] is existing
        dispatcher._host._dispose_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_sessions_pushes_list(self, dispatcher):
        """测试批量删除后释放运行时并推送 web_sessions"""
        from illusion.ui.protocol import FrontendRequest
        target = MagicMock()
        target.session_id = "s1"
        target.busy = False
        dispatcher._host._sessions = {"s1": target}
        req = FrontendRequest(type="web_delete_sessions", session_ids=["s1", "s2"])
        await dispatcher.handle(req)
        # 内存中的被删会话运行时被释放
        dispatcher._host._dispose_session.assert_called_once_with("s1")
        dispatcher._host._push_sessions.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_current_session_creates_fresh_session(self, dispatcher):
        """测试删除活跃会话后原子化新建空会话（两阶段竞态防护）"""
        from illusion.ui.protocol import FrontendRequest
        target = MagicMock()
        target.session_id = "old-sid"
        target.busy = False
        dispatcher._host._sessions = {"old-sid": target}
        dispatcher._host._active_session_id = "old-sid"
        req = FrontendRequest(type="web_delete_sessions", session_ids=["old-sid"])
        await dispatcher.handle(req)
        dispatcher._host._dispose_session.assert_called_once_with("old-sid")
        # 活跃会话被删后新建空会话并切换
        dispatcher._host._create_session.assert_awaited_once()
        dispatcher._host._set_active_session.assert_called_once_with("new-sid")
        calls = dispatcher._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "web_restore_completed" in types
        completed = next(c.args[0] for c in calls if c.args[0].type == "web_restore_completed")
        assert completed.session_id == "new-sid"


class TestWebSetSetting:
    """web_set_setting 统一设置入口测试"""

    @pytest.fixture
    def dispatcher_setting(self, monkeypatch, tmp_path):
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        dispatcher = WebApiDispatcher(host)

        # mock settings 读写：用真实 Settings 实例便于断言字段写入
        fake_settings = MagicMock()
        fake_settings.effort = "medium"
        fake_settings.permission.mode.value = "default"
        fake_settings.ui_language = "zh-CN"
        fake_settings.context_window = 200000
        fake_settings.model = "env_1.model_1"
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._load_settings", lambda: fake_settings
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._save_settings", lambda s: None
        )
        return dispatcher, fake_settings

    @pytest.mark.asyncio
    async def test_set_effort_writes_and_emits(self, dispatcher_setting):
        """测试设置 effort 后写入 settings 并发送 web_setting_changed + state_snapshot"""
        dispatcher, fake_settings = dispatcher_setting
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_set_setting", setting_key="effort", setting_value="high")
        await dispatcher.handle(req)
        assert fake_settings.effort == "high"
        calls = dispatcher._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "web_setting_changed" in types

    @pytest.mark.asyncio
    async def test_set_permission_mode_writes(self, dispatcher_setting):
        """计划模式是会话级覆盖：不写入全局 settings.permission.mode"""
        dispatcher, fake_settings = dispatcher_setting
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_set_setting", setting_key="permission_mode", setting_value="plan")
        await dispatcher.handle(req)
        assert fake_settings.permission.mode.value != "plan"
        calls = dispatcher._host._emit.call_args_list
        assert "web_setting_changed" in [c.args[0].type for c in calls]

    @pytest.mark.asyncio
    async def test_set_unknown_key_emits_error(self, dispatcher_setting):
        """测试未知设置键返回 error"""
        dispatcher, _ = dispatcher_setting
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_set_setting", setting_key="nonexistent", setting_value="x")
        await dispatcher.handle(req)
        calls = dispatcher._host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "error" in types

    @pytest.mark.asyncio
    async def test_set_permission_mode_with_real_enum(self, monkeypatch, tmp_path):
        """测试设置 permission_mode 使用真实 PermissionMode 枚举（回归 Enum 只读 value 问题）"""
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # 多工作区：默认工作区即 host._bundle（active/workspace_bundles 指向它）
        host._active_bundle = MagicMock(return_value=host._bundle)
        host._workspace_bundles = MagicMock(return_value=[host._bundle])
        dispatcher = WebApiDispatcher(host)

        # 使用真实 Settings 实例（含真实 PermissionMode 枚举）
        from illusion.config.settings import Settings
        real_settings = Settings()
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._load_settings", lambda: real_settings
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._save_settings", lambda s: None
        )
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_set_setting", setting_key="permission_mode", setting_value="plan")
        await dispatcher.handle(req)
        # 计划模式为会话级覆盖，不写入全局配置
        assert real_settings.permission.mode.value != "plan"
        # 验证引擎的权限检查器被更新（回归：旧实现未更新 PermissionChecker）
        host._bundle.engine.set_permission_checker.assert_called_once()
        # 验证发送了 web_setting_changed 而非 error
        calls = host._emit.call_args_list
        types = [c.args[0].type for c in calls]
        assert "web_setting_changed" in types
        assert "error" not in types


class TestEngineSettingBroadcast:
    """设置变更广播到所有会话引擎（多会话一致性）测试"""

    @pytest.mark.asyncio
    async def test_permission_mode_reaches_all_session_engines(self, monkeypatch, tmp_path):
        """计划模式按会话隔离：只更新目标会话引擎，不污染其他会话。"""
        from illusion.ui.protocol import FrontendRequest
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # 多工作区：默认工作区即 host._bundle（active/workspace_bundles 指向它）
        host._active_bundle = MagicMock(return_value=host._bundle)
        host._workspace_bundles = MagicMock(return_value=[host._bundle])
        # 初始引擎 + 两个会话引擎
        host._bundle.engine = MagicMock()
        engine_a = MagicMock()
        engine_b = MagicMock()
        session_a = MagicMock()
        session_a.engine = engine_a
        session_b = MagicMock()
        session_b.engine = engine_b
        host._sessions = {"a": session_a, "b": session_b}
        dispatcher = WebApiDispatcher(host)

        from illusion.config.settings import Settings
        real_settings = Settings()
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._load_settings", lambda: real_settings
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._save_settings", lambda s: None
        )

        req = FrontendRequest(
            type="web_set_setting", setting_key="permission_mode",
            setting_value="plan", session_id="a",
        )
        await dispatcher.handle(req)

        # 计划模式只作用于目标会话，其他会话保持各自模式
        engine_a.set_permission_checker.assert_called_once()
        host._bundle.engine.set_permission_checker.assert_not_called()
        engine_b.set_permission_checker.assert_not_called()
        assert real_settings.permission.mode.value != "plan"

    @pytest.mark.asyncio
    async def test_model_switch_reaches_all_session_engines(self, monkeypatch, tmp_path):
        """切换模型必须同步所有会话引擎的 model 与 api_client。"""
        from illusion.ui.protocol import FrontendRequest
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # 多工作区：默认工作区即 host._bundle（active/workspace_bundles 指向它）
        host._active_bundle = MagicMock(return_value=host._bundle)
        host._workspace_bundles = MagicMock(return_value=[host._bundle])
        host._bundle.engine = MagicMock()
        host._bundle.api_client = MagicMock()
        engine_a = MagicMock()
        session_a = MagicMock()
        session_a.engine = engine_a
        session_a.bundle = MagicMock(cwd=str(tmp_path))
        host._sessions = {"a": session_a}
        dispatcher = WebApiDispatcher(host)

        fake_settings = MagicMock()
        fake_settings.effort = "medium"
        fake_settings.permission.mode.value = "default"
        fake_settings.ui_language = "zh-CN"
        fake_settings.context_window = 200000
        fake_settings.model = "env_1.model_1"
        fake_settings.active_model_name = "NewModel"
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._load_settings", lambda: fake_settings
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._save_settings", lambda s: None
        )
        monkeypatch.setattr(
            "illusion.ui.runtime._rebuild_api_client", lambda b, s: None
        )

        req = FrontendRequest(type="web_set_setting", setting_key="model", setting_value="env_1.model_2")
        await dispatcher.handle(req)

        # 初始引擎 + 会话引擎都同步了 model 与 api_client
        host._bundle.engine.set_model.assert_called_once_with("NewModel")
        host._bundle.engine.set_api_client.assert_called_once()
        engine_a.set_model.assert_called_once_with("NewModel")
        engine_a.set_api_client.assert_called_once()


class TestWebModels:
    """web_models 推送与 web_request_models 测试"""

    @pytest.fixture
    def dispatcher_models(self, tmp_path):
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # 复用 ws_host 的 _model_select_options 生成模型选项
        host._model_select_options = MagicMock(return_value=[
            {"value": "env_1.model_1", "label": "M1", "active": True},
        ])
        dispatcher = WebApiDispatcher(host)
        return dispatcher

    @pytest.mark.asyncio
    async def test_request_models_emits_web_models(self, dispatcher_models):
        """测试拉取模型选项发送 web_models 事件"""
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_request_models")
        await dispatcher_models.handle(req)
        calls = dispatcher_models._host._emit.call_args_list
        models_evts = [c.args[0] for c in calls if c.args[0].type == "web_models"]
        assert len(models_evts) == 1
        assert models_evts[0].web_models[0]["active"] is True


class TestWebResources:
    """web_resources 推送测试"""

    @pytest.mark.asyncio
    async def test_request_resources_emits_web_resources(self, monkeypatch, tmp_path):
        """测试拉取资源发送 web_resources 事件"""
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # 多工作区：无会话时资源回退活跃/默认 bundle
        host._sessions = {}
        host._active_bundle = MagicMock(return_value=host._bundle)
        host._workspace_bundles = MagicMock(return_value=[host._bundle])
        dispatcher = WebApiDispatcher(host)

        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._collect_resources",
            lambda bundle: {
                "skills": [{"name": "s1", "description": "d", "source": "project"}],
                "plugins": [],
                "rules": [],
                "mcp_servers": [],
            },
        )
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_request_resources")
        await dispatcher.handle(req)
        calls = host._emit.call_args_list
        res_evts = [c.args[0] for c in calls if c.args[0].type == "web_resources"]
        assert len(res_evts) == 1
        assert res_evts[0].web_resources["skills"][0]["name"] == "s1"

    @pytest.mark.asyncio
    async def test_push_resources_reuses_collect(self, monkeypatch, tmp_path):
        """测试 _push_resources 复用 _collect_resources"""
        host = MagicMock()
        host._emit = AsyncMock()
        bundle = MagicMock()
        bundle.cwd = str(tmp_path)
        dispatcher = WebApiDispatcher(host)
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._collect_resources",
            lambda b: {"skills": [], "plugins": [], "rules": [], "mcp_servers": []},
        )
        await dispatcher._push_resources(bundle)
        assert host._emit.called


class TestWebQuery:
    """web_query B 通道精细化指令测试"""

    @pytest.fixture
    def dispatcher_query(self, monkeypatch, tmp_path):
        host = MagicMock()
        host._emit = AsyncMock()
        host._status_snapshot = MagicMock(return_value=MagicMock())
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        # B 通道指令按会话路由：解析出会话后使用其 bundle
        session = MagicMock()
        session.session_id = "s1"
        session.bundle = MagicMock()
        session.bundle.cwd = str(tmp_path)
        host._resolve_session = MagicMock(return_value=session)
        dispatcher = WebApiDispatcher(host)
        return dispatcher

    @pytest.mark.asyncio
    async def test_query_setting_emits_web_query_result(self, dispatcher_query, monkeypatch):
        """测试设置类指令(/turns 200)走 web_query 后返回 web_query_result"""
        fake_settings = MagicMock()
        fake_settings.effort = "medium"
        fake_settings.permission.mode.value = "default"
        fake_settings.ui_language = "zh-CN"
        fake_settings.context_window = 200000
        fake_settings.model = "env_1.model_1"
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._load_settings", lambda: fake_settings
        )
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._save_settings", lambda s: None
        )
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_query", command="turns", args="200", request_id="r1")
        await dispatcher_query.handle(req)
        calls = dispatcher_query._host._emit.call_args_list
        result_evts = [c.args[0] for c in calls if c.args[0].type == "web_query_result"]
        assert len(result_evts) == 1
        assert result_evts[0].web_request_id == "r1"
        assert result_evts[0].web_query_kind == "text"

    @pytest.mark.asyncio
    async def test_query_unknown_command_emits_result(self, dispatcher_query, monkeypatch):
        """测试未知/执行型指令返回 web_query_result"""
        async def fake_run(line, bundle):
            from illusion.commands.types import CommandResult
            return CommandResult(message="结果文本")
        monkeypatch.setattr(
            "illusion.ui.web.ws_web_api._run_command_via_registry", fake_run
        )
        from illusion.ui.protocol import FrontendRequest
        req = FrontendRequest(type="web_query", command="compact", args="", request_id="r2")
        await dispatcher_query.handle(req)
        calls = dispatcher_query._host._emit.call_args_list
        result_evts = [c.args[0] for c in calls if c.args[0].type == "web_query_result"]
        assert len(result_evts) == 1
        assert result_evts[0].web_query_payload == "结果文本"


class TestBrowserPickAndTabsHandlers:
    """浏览器拾取/tab 处理器：自开兜底、payload 透传、错误不炸分发循环。"""

    def _make_dispatcher(self, tmp_path, manager):
        host = MagicMock()
        host._emit = AsyncMock()
        host._bundle = MagicMock()
        host._bundle.cwd = str(tmp_path)
        host._bundle.app_state.get.return_value = MagicMock(ui_language="zh-CN")
        host._create_background_task = MagicMock(side_effect=lambda coro: coro.close())
        host._sessions = {}
        # 无活跃 bundle：_resolve_resource_bundle 回落 host._bundle（被测 manager）
        host._active_bundle = MagicMock(return_value=None)
        dispatcher = WebApiDispatcher(host)
        host._bundle.browser_manager = manager
        return dispatcher

    @pytest.mark.asyncio
    async def test_pick_start_missing_script_emits_error(self, tmp_path):
        """无脚本（前端漏传 value）：回 error 事件，不挂起也不抛。"""
        manager = MagicMock()
        manager.is_open = True
        manager.ensure_started = AsyncMock()
        backend = MagicMock()
        backend.get_active_tab = AsyncMock(return_value=TabInfo(id="t1", url="https://x", active=True))
        manager.ensure_started.return_value = backend
        dispatcher = self._make_dispatcher(tmp_path, manager)
        req = FrontendRequest(type="web_browser_pick_start")
        await dispatcher.handle(req)
        evts = [c.args[0] for c in dispatcher._host._emit.call_args_list]
        picks = [e for e in evts if e.type == "browser_pick_result"]
        assert len(picks) == 1 and "error" in picks[0].pick

    @pytest.mark.asyncio
    async def test_pick_start_spawns_background_wait(self, tmp_path):
        """有脚本：get_active_tab + 后台长任务等待（不阻塞分发循环）。"""
        manager = MagicMock()
        manager.is_open = True
        backend = MagicMock()
        backend.get_active_tab = AsyncMock(return_value=TabInfo(id="t1", url="https://x", active=True))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        req = FrontendRequest(type="web_browser_pick_start", value="(() => Promise.resolve({status:'cancelled'}))()")
        await dispatcher.handle(req)
        backend.get_active_tab.assert_awaited_once()
        dispatcher._host._create_background_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_pick_cancel_swallows_no_tab_error(self, tmp_path):
        """取消时无可用 tab：静默（BrowserCommandError 不冒泡）。"""
        from illusion.browser.base import BrowserCommandError
        manager = MagicMock()
        manager.is_open = True
        backend = MagicMock()
        backend.get_active_tab = AsyncMock(side_effect=BrowserCommandError("No open tabs."))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher.handle(FrontendRequest(type="web_browser_pick_cancel"))
        evts = [c.args[0] for c in dispatcher._host._emit.call_args_list]
        assert not [e for e in evts if e.type == "error"]

    @pytest.mark.asyncio
    async def test_tabs_new_self_opens_browser(self, tmp_path):
        """+ 新建 tab：自开兜底 + 建页瞬时 + 导航后台（不阻塞串行分发循环）。"""
        manager = MagicMock()
        manager.is_open = False
        manager.panel_open = AsyncMock()
        backend = MagicMock()
        backend.new_tab = AsyncMock(return_value=TabInfo(id="t2", url="about:blank", active=True))
        backend.navigate = AsyncMock(return_value=TabInfo(id="t2", url="https://new.example", active=True))
        manager.ensure_started = AsyncMock(return_value=backend)
        manager.panel_capture = AsyncMock()
        dispatcher = self._make_dispatcher(tmp_path, manager)
        req = FrontendRequest(type="web_browser_tabs", browser_action="new", url="https://new.example")
        await dispatcher.handle(req)
        manager.panel_open.assert_awaited_once()
        # 建页瞬时完成（不带 URL），导航经后台任务执行
        backend.new_tab.assert_awaited_once_with(None)
        dispatcher._host._create_background_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_navigate_runs_in_background(self, tmp_path):
        """面板导航后台执行：分循环不被页面加载阻塞（60s 冻结根因回归）。"""
        manager = MagicMock()
        manager.is_open = True
        backend = MagicMock()
        backend.list_tabs = AsyncMock(return_value=[TabInfo(id="t1", url="about:blank", active=True)])
        backend.get_state = AsyncMock()
        backend.get_state.return_value.tabs = [TabInfo(id="t1", url="about:blank", active=True)]
        backend.get_state.return_value.viewport_width = 1280
        backend.get_state.return_value.viewport_height = 720
        backend.navigate = AsyncMock(return_value=TabInfo(id="t1", url="https://x", active=True))
        manager.ensure_started = AsyncMock(return_value=backend)
        manager.panel_capture = AsyncMock()
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher.handle(FrontendRequest(type="web_browser_navigate", url="https://x.example"))
        # 处理器立即返回：navigate 在后台任务里
        backend.navigate.assert_not_awaited()
        dispatcher._host._create_background_task.assert_called_once()

    @pytest.mark.parametrize("action", ["navigate", "reload", "go_back", "go_forward"])
    async def test_navigation_failure_still_pushes_current_frame(self, tmp_path, action):
        from illusion.browser.base import BrowserCommandError, PageState

        manager = MagicMock()
        manager.is_open = True
        manager.panel_capture = AsyncMock()
        backend = MagicMock(mode="managed")
        setattr(backend, action, AsyncMock(side_effect=BrowserCommandError("Navigation timed out")))
        backend.get_state = AsyncMock(return_value=PageState(tabs=[
            TabInfo(id="t1", url="https://slow.example", active=True),
        ]))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher._background_navigate(manager, backend, "t1", "https://slow.example", action=action)
        manager.panel_capture.assert_awaited_once_with("t1")
        events = [call.args[0] for call in dispatcher._host._emit.call_args_list]
        assert any(event.type == "error" and event.message == "Navigation timed out" for event in events)
        state = next(event.browser for event in events if event.type == "browser_state")
        assert state["tabs"][0]["url"] == "https://slow.example"
        assert state["error"] == "Navigation timed out"

    @pytest.mark.parametrize("message", [
        "Unknown tab: t1",
        "Navigation failed: Target page, context or browser has been closed",
        "Navigation failed: Page.goto: net::ERR_ABORTED; maybe frame was detached?",
        "Navigation failed: tab was closed",
        "Navigation failed: Target crashed",
        "Navigation failed: Tab t1 guest is not attached (browser panel is closed)",
    ])
    async def test_navigation_failure_after_tab_closed_is_silent(self, tmp_path, message):
        """导航期间用户关闭标签页/浏览器：关闭引发的异常静默处理，不弹 toast。"""
        from illusion.browser.base import BrowserCommandError, PageState

        manager = MagicMock()
        manager.is_open = True
        manager.panel_capture = AsyncMock(side_effect=BrowserCommandError("Unknown tab: t1"))
        backend = MagicMock(mode="managed")
        backend.navigate = AsyncMock(side_effect=BrowserCommandError(message))
        backend.get_state = AsyncMock(return_value=PageState(tabs=[
            TabInfo(id="t2", url="about:blank", active=True),
        ]))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher._background_navigate(manager, backend, "t1", "https://slow.example")
        events = [call.args[0] for call in dispatcher._host._emit.call_args_list]
        assert not [e for e in events if e.type == "error"]
        state = next(event.browser for event in events if event.type == "browser_state")
        assert "error" not in state

    @pytest.mark.asyncio
    async def test_aborted_navigation_without_close_marker_still_toasts(self, tmp_path):
        """仅含 ERR_ABORTED（无 frame detached/closed 标记）可能是真实失败，仍提示。"""
        from illusion.browser.base import BrowserCommandError, PageState

        manager = MagicMock()
        manager.is_open = True
        manager.panel_capture = AsyncMock()
        backend = MagicMock(mode="managed")
        backend.navigate = AsyncMock(side_effect=BrowserCommandError(
            "Navigation failed: Page.goto: net::ERR_ABORTED at https://goal.example"))
        backend.get_state = AsyncMock(return_value=PageState(tabs=[
            TabInfo(id="t1", url="https://goal.example", active=True),
        ]))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher._background_navigate(manager, backend, "t1", "https://goal.example")
        events = [call.args[0] for call in dispatcher._host._emit.call_args_list]
        assert any(event.type == "error" and "ERR_ABORTED" in event.message for event in events)

    @pytest.mark.parametrize("message,expect_toast", [
        ("New tab failed: Target page, context or browser has been closed", False),
        ("New tab failed: Target crashed", False),
        ("New tab failed: boom", True),
    ])
    @pytest.mark.parametrize("mode", ["desktop", "managed"])
    async def test_tabs_new_browser_error_toast_policy(self, tmp_path, message, expect_toast, mode):
        """tabs new 路径同样应用关闭类错误静默策略；真实错误仍弹 toast/写 state.error。"""
        from illusion.browser.base import BrowserCommandError, PageState

        manager = MagicMock()
        manager.is_open = True
        backend = MagicMock(mode=mode)
        backend.new_tab = AsyncMock(side_effect=BrowserCommandError(message))
        backend.get_state = AsyncMock(return_value=PageState(tabs=[]))
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher.handle(
            FrontendRequest(type="web_browser_tabs", browser_action="new", url="https://x.example"))
        events = [c.args[0] for c in dispatcher._host._emit.call_args_list]
        errs = [e for e in events if e.type == "error"]
        state = next(e.browser for e in events if e.type == "browser_state")
        if expect_toast:
            assert [e.message for e in errs] == [message]
            assert state["error"] == message
        else:
            assert not errs
            assert "error" not in state

    @pytest.mark.parametrize("request_type,action", [
        ("web_browser_reload", "reload"), ("web_browser_back", "go_back"),
        ("web_browser_forward", "go_forward"),
    ])
    async def test_history_and_reload_do_not_block_dispatch(self, tmp_path, request_type, action):
        manager = MagicMock(is_open=True)
        backend = MagicMock()
        setattr(backend, action, AsyncMock())
        manager.ensure_started = AsyncMock(return_value=backend)
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher.handle(FrontendRequest(type=request_type, tab_id="t1"))
        getattr(backend, action).assert_not_awaited()
        dispatcher._host._create_background_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_tabs_close_when_closed_is_noop(self, tmp_path):
        """关闭态下的 close/select：不开浏览器、不建 tab（保持既有语义）。"""
        manager = MagicMock()
        manager.is_open = False
        manager.panel_open = AsyncMock()
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await dispatcher.handle(FrontendRequest(type="web_browser_tabs", browser_action="close", tab_id="t1"))
        manager.panel_open.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tabs_new_desktop_creates_tab_with_url(self, tmp_path):
        """desktop 模式 + 带 URL 的 new：create-with-url 一次建页（右栏网址
        输入框现在恒走此分支——不得退化为 new_tab(None)+导航的托管路径）。"""
        manager = MagicMock()
        manager.is_open = True
        backend = MagicMock()
        backend.mode = "desktop"
        backend.new_tab = AsyncMock(return_value=TabInfo(id="t9", url="https://new.example", active=True))
        backend.get_state = AsyncMock()
        backend.get_state.return_value.tabs = [TabInfo(id="t9", url="https://new.example", active=True)]
        backend.get_state.return_value.viewport_width = 1280
        backend.get_state.return_value.viewport_height = 720
        manager.ensure_started = AsyncMock(return_value=backend)
        manager.panel_capture = AsyncMock()
        dispatcher = self._make_dispatcher(tmp_path, manager)
        req = FrontendRequest(type="web_browser_tabs", browser_action="new", url="https://new.example")
        await dispatcher.handle(req)
        # 桌面 create-with-url：一次调用携带 URL（绝非 None 占位 + 后台导航）
        backend.new_tab.assert_awaited_once_with("https://new.example")
        dispatcher._host._create_background_task.assert_not_called()
        evts = [c.args[0] for c in dispatcher._host._emit.call_args_list]
        assert any(e.type == "browser_state" for e in evts)

    @pytest.mark.asyncio
    async def test_capture_does_not_block_on_frame(self, tmp_path):
        """真实 BrowserManager：抓帧阻塞期间请求立即返回，完成后任务自行收尾。"""
        import asyncio
        from types import SimpleNamespace

        from illusion.browser.base import PageState, ScreenshotData
        from illusion.browser.manager import BrowserManager

        started = asyncio.Event()
        release = asyncio.Event()

        async def capture_panel_frame(tab_id):
            started.set()
            await release.wait()
            return ScreenshotData(data=b"jpeg")

        tab = TabInfo(id="t1", url="https://x.example", active=True)
        backend = SimpleNamespace(
            mode="managed",
            get_state=AsyncMock(return_value=PageState(tabs=[tab])),
            list_tabs=AsyncMock(return_value=[tab]),
            capture_panel_frame=capture_panel_frame,
            aclose=AsyncMock(),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager._open = True
        dispatcher = self._make_dispatcher(tmp_path, manager)
        await asyncio.wait_for(
            dispatcher.handle(FrontendRequest(type="web_browser_capture", tab_id="t1")),
            timeout=1,
        )
        await started.wait()
        # 截图仍在阻塞中，但 WS 传输路径已返回且状态已推送
        assert "t1" in manager._capture_inflight
        evts = [c.args[0] for c in dispatcher._host._emit.call_args_list]
        assert any(e.type == "browser_state" for e in evts)
        release.set()
        for _ in range(50):
            if not manager._capture_tasks:
                break
            await asyncio.sleep(0.005)
        assert not manager._capture_tasks
        assert not manager._capture_inflight
        await manager.aclose()


def _install_web_test_plugin(root: Path, name: str = "notes", **manifest) -> None:
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps({"name": name, **manifest}), encoding="utf-8")


@pytest.fixture
async def plugin_host(monkeypatch):
    from illusion.mcp.client import McpClientManager
    from illusion.tasks.manager import get_task_manager

    # 使用真实 resolver、运行时和会话引擎，仅隔离外部连接和 WS 输出。
    monkeypatch.setattr(McpClientManager, "connect_all", AsyncMock())
    monkeypatch.setattr(get_task_manager(), "on_task_complete", None)
    monkeypatch.setenv("ILLUSION_BROWSER_PREWARM", "0")
    host = WebBackendHost(WebHostConfig(), MagicMock())
    host._emit = AsyncMock()
    yield host
    await host._close_workspace_bundles()


@pytest.fixture
async def peer_host(plugin_host, monkeypatch):
    peer = WebBackendHost(WebHostConfig(), MagicMock())
    peer._emit = AsyncMock()
    monkeypatch.setattr("illusion.ui.web.ws_host._active_hosts", {plugin_host, peer})
    yield peer
    await peer._close_workspace_bundles()


async def _web_test_workspace(host, path):
    path.mkdir(parents=True, exist_ok=True)
    bundle = await build_runtime(cwd=str(path), api_client=MagicMock())
    host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
    if host._bundle is None:
        host._bundle = bundle
    return bundle


async def _web_plugin_toggle(host, name, enabled, **target):
    host._emit.reset_mock()
    await host._web_api.handle(FrontendRequest(
        type="web_plugin_toggle", setting_key=name, setting_value=enabled, **target,
    ))
    return [call.args[0] for call in host._emit.await_args_list]


def _notes_hook(label):
    return {"PreToolUse": [{"hooks": [{"type": "prompt", "prompt": label}]}]}


class TestScopedPluginToggle:
    async def test_project_toggle_refreshes_only_its_workspace_and_live_sessions(self, plugin_host, tmp_path):
        host = plugin_host
        a, b = tmp_path / "a", tmp_path / "b"
        _install_web_test_plugin(get_config_dir() / "plugins/user-copy", hooks=_notes_hook("user hook"))
        for path in (a, b):
            _install_web_test_plugin(
                path / ".illusion/plugins/project-copy", hooks=_notes_hook("project hook"),
                mcpServers={"worker": {"type": "stdio", "command": "unused-in-test"}},
            )
        first = await _web_test_workspace(host, a)
        other = await _web_test_workspace(host, b)
        sessions = [await host._create_session(first.cwd) for _ in range(2)]
        sessions[0].busy = True
        active = await host._create_session(other.cwd)
        host._set_active_session(active.session_id)
        # 模拟另一个等价拼法的会话与请求；宿主仍以真实 workspace.cwd 写入。
        sessions[1].bundle.cwd += "/."
        hooks = first.hook_executor
        other_registry = other.hook_executor._registry
        mcp = first.mcp_manager
        assert "project hook" in hooks._registry.summary()

        events = await _web_plugin_toggle(host, "notes", False, cwd=first.cwd + "/.", plugin_scope="project")

        assert [event.type for event in events] == ["web_resources", "web_setting_changed"]
        assert events[0].cwd == first.cwd
        snapshot = {p["name"]: p for p in events[0].web_resources["plugins"]}
        assert snapshot["notes"]["scope"] == "project" and snapshot["notes"]["enabled"] is False
        assert snapshot["browser-use"]["scope"] == "user"
        assert snapshot["browser-use"]["enabled"] is False and snapshot["browser-use"]["is_builtin_browser"]
        assert snapshot["notes"]["is_builtin_browser"] is False
        assert json.loads((a / ".illusion/permissions.json").read_text())["enabled_plugins"] == {"notes": False}
        assert not (b / ".illusion/permissions.json").exists()
        assert "notes" not in load_settings().enabled_plugins
        assert first.engine._hook_executor is hooks and "project hook" not in hooks._registry.summary()
        for session in sessions:
            assert session.engine._hook_executor is hooks
            assert session.bundle.mcp_manager is mcp
        assert active.engine._hook_executor._registry is other_registry
        assert "project hook" in other_registry.summary()
        assert sessions[0].busy
        # 已构建的 MCP 连接随运行时生命周期保留。新运行时按最新开关发现服务。
        assert [s.name for s in mcp.list_statuses()] == ["notes:worker"]
        from illusion.ui.runtime import close_runtime
        rebuilt = await build_runtime(cwd=first.cwd, api_client=MagicMock())
        try:
            assert not rebuilt.mcp_manager.list_statuses()
        finally:
            await close_runtime(rebuilt)

    async def test_project_toggle_updates_matching_peer_sessions_and_visible_panel(self, plugin_host, peer_host, tmp_path, monkeypatch):
        from illusion.plugins import loader

        a, b = tmp_path / "a", tmp_path / "b"
        for root in (a, b):
            _install_web_test_plugin(root / ".illusion/plugins/notes", hooks=_notes_hook("local hook"))
        origin = await _web_test_workspace(plugin_host, a)
        peer_a, peer_b = [await _web_test_workspace(peer_host, path) for path in (a, b)]
        sa, sb = [await peer_host._create_session(root.cwd) for root in (peer_a, peer_b)]
        sa.busy = True
        b_hooks = sb.engine._hook_executor._registry
        peer_host._set_active_session(sb.session_id)
        setter = MagicMock(wraps=loader.set_plugin_enabled)
        monkeypatch.setattr(loader, "set_plugin_enabled", setter)
        await _web_plugin_toggle(plugin_host, "notes", False, cwd=origin.cwd, plugin_scope="project")
        assert "local hook" not in sa.engine._hook_executor._registry.summary()
        assert sa.engine._hook_executor._registry is origin.hook_executor._registry
        assert sb.engine._hook_executor._registry is b_hooks and "local hook" in b_hooks.summary()
        peer_host._emit.assert_not_awaited()
        peer_host._set_active_session(sa.session_id)
        await _web_plugin_toggle(plugin_host, "notes", True, cwd=origin.cwd, plugin_scope="project")
        assert setter.call_count == 2
        assert "local hook" in sa.engine._hook_executor._registry.summary() and sa.busy
        snapshot, = [c.args[0] for c in peer_host._emit.await_args_list]
        assert snapshot.type == "web_resources" and snapshot.cwd == origin.cwd
        note, = [p for p in snapshot.web_resources["plugins"] if p["name"] == "notes"]
        assert note["enabled"] and note["scope"] == "project"
        assert not (b / ".illusion/permissions.json").exists()

    async def test_user_toggle_respects_project_shadow_and_denial(self, plugin_host, tmp_path):
        host = plugin_host
        _install_web_test_plugin(get_config_dir() / "plugins/user", hooks=_notes_hook("user hook"))
        _install_web_test_plugin(tmp_path / "shadow/.illusion/plugins/local", hooks=_notes_hook("project hook"))
        policy = tmp_path / "denied/.illusion/permissions.json"
        policy.parent.mkdir(parents=True)
        policy.write_text('{"enabled_plugins":{"notes":false}}', encoding="utf-8")
        plain, shadow, denied = [await _web_test_workspace(host, tmp_path / key)
                                 for key in ("plain", "shadow", "denied")]
        s1 = await host._create_session(plain.cwd)
        s2 = await host._create_session(shadow.cwd)
        host._set_active_session(s2.session_id)
        events = await _web_plugin_toggle(host, "notes", False, session_id=s1.session_id, plugin_scope="user")
        assert events[-1].type == "web_setting_changed"
        assert load_settings().enabled_plugins["notes"] is False
        assert "user hook" not in s1.engine._hook_executor._registry.summary()
        assert "project hook" in s2.engine._hook_executor._registry.summary()
        denied_row = next(p for p in denied.current_plugins() if p.name == "notes")
        assert denied_row.enabled is False
        assert not (Path(shadow.cwd) / ".illusion/permissions.json").exists()
        snapshots = {e.cwd: e.web_resources for e in events if e.type == "web_resources"}
        for cwd, scope, enabled in [(plain.cwd, "user", False), (shadow.cwd, "project", True)]:
            row, = [p for p in snapshots[cwd]["plugins"] if p["name"] == "notes"]
            assert (row["scope"], row["enabled"]) == (scope, enabled)

    async def test_browser_global_toggle_uses_own_manager_for_each_permitted_workspace(self, plugin_host, peer_host, tmp_path):
        host = plugin_host
        policy = tmp_path / "denied/.illusion/permissions.json"
        policy.parent.mkdir(parents=True)
        policy.write_text('{"enabled_plugins":{"browser-use":false}}', encoding="utf-8")
        roots = [await _web_test_workspace(host, tmp_path / key) for key in ("a", "b", "denied")]
        sessions = [await host._create_session(root.cwd) for root in roots]
        sessions[1].busy = True
        peer_root = await _web_test_workspace(peer_host, tmp_path / "a")
        peer_denied = await _web_test_workspace(peer_host, tmp_path / "denied")
        peer_session = await peer_host._create_session(peer_root.cwd)
        peer_session.busy = True
        peer_host._set_active_session(peer_session.session_id)
        events = await _web_plugin_toggle(host, "browser-use", True)
        assert events[-1].type == "web_setting_changed"
        peer_manager = peer_root.browser_manager
        assert peer_manager is not None and peer_manager is not roots[0].browser_manager
        assert peer_manager.on_frame == peer_host._emit_browser_frame
        assert peer_session.engine.tool_metadata["browser_manager"] is peer_manager
        assert peer_denied.browser_manager is None
        snapshot = peer_host._emit.await_args.args[0]
        assert snapshot.type == "web_resources" and snapshot.cwd == peer_root.cwd
        assert any(p["is_builtin_browser"] and p["enabled"] for p in snapshot.web_resources["plugins"])
        peer_manager.aclose = AsyncMock(wraps=peer_manager.aclose)
        assert load_settings().enabled_plugins["browser-use"] is True
        assert roots[0].browser_manager is not roots[1].browser_manager
        for root, session in zip(roots[:2], sessions[:2]):
            manager = root.browser_manager
            assert manager is not None and manager.on_state_change == host._emit_browser_state
            assert manager.on_frame == host._emit_browser_frame
            assert session.bundle.browser_manager is root.engine.tool_metadata["browser_manager"] is manager
            assert session.engine.tool_metadata["browser_manager"] is manager
            assert session.engine.tool_registry.get("browser_navigate") is not None
            manager.aclose = AsyncMock(wraps=manager.aclose)
        assert roots[2].browser_manager is sessions[2].bundle.browser_manager is None
        assert sessions[2].engine.tool_metadata.get("browser_manager") is None
        assert sessions[2].engine.tool_registry.get("browser_navigate") is None
        assert host._web_api._browser_manager(FrontendRequest(
            type="web_browser_open", cwd=roots[2].cwd, session_id=sessions[0].session_id,
        )) is None
        managers = [root.browser_manager for root in roots[:2]]
        first_close = managers[0].aclose
        created_during_purge = []

        async def close_first(*, purge):
            created_during_purge.append(await host._create_session(roots[1].cwd))
            await first_close(purge=purge)

        managers[0].aclose = AsyncMock(side_effect=close_first)
        events = await _web_plugin_toggle(host, "browser-use", False, session_id=sessions[1].session_id,
                                          cwd=roots[1].cwd + "/.", plugin_scope="user")
        assert events[-1].type == "web_setting_changed"
        assert load_settings().enabled_plugins["browser-use"] is False
        peer_manager.aclose.assert_awaited_once_with(purge=True)
        assert "browser_manager" not in peer_session.engine.tool_metadata and peer_root.browser_manager is None
        assert peer_session.engine.tool_registry.get("browser_navigate") is None and peer_session.busy
        for manager in managers:
            manager.aclose.assert_awaited_once_with(purge=True)
        late, = created_during_purge
        assert late.bundle.browser_manager is None and "browser_manager" not in late.engine.tool_metadata
        for root, session in zip(roots, sessions):
            assert session.bundle.browser_manager is root.browser_manager is None
            assert "browser_manager" not in session.engine.tool_metadata
            assert session.engine.tool_registry.get("browser_navigate") is None
        assert sessions[1].busy

    async def test_peer_enable_waits_for_previous_browser_purge(self, plugin_host, peer_host, tmp_path):
        import asyncio

        root, peer_root = [await _web_test_workspace(host, tmp_path / "shared") for host in (plugin_host, peer_host)]
        await _web_plugin_toggle(plugin_host, "browser-use", True, cwd=root.cwd)
        purging, release = asyncio.Event(), asyncio.Event()
        original_close = root.browser_manager.aclose

        async def pause_purge(*, purge):
            purging.set()
            await release.wait()
            await original_close(purge=purge)

        root.browser_manager.aclose = pause_purge
        disabling = asyncio.create_task(_web_plugin_toggle(plugin_host, "browser-use", False, cwd=root.cwd))
        await asyncio.wait_for(purging.wait(), timeout=5)
        enabling = asyncio.create_task(_web_plugin_toggle(peer_host, "browser-use", True, cwd=peer_root.cwd))
        try:
            await asyncio.sleep(0)  # 第二个宿主的请求已进入分发器，等待第一次 purge 结束
            assert not enabling.done() and load_settings().enabled_plugins["browser-use"] is False
        finally:
            release.set()
            await asyncio.gather(disabling, enabling)
        assert root.browser_manager is not None and peer_root.browser_manager is not None
        assert load_settings().enabled_plugins["browser-use"] is True

    @pytest.mark.parametrize("scope", ["user", "project"])
    async def test_lookalike_browser_plugin_cannot_enable_native_tools(self, plugin_host, tmp_path, monkeypatch, scope):
        host = plugin_host
        path = tmp_path / "workspace"
        monkeypatch.setattr("illusion.browser.seeding.seed_builtin_browser_plugin", lambda: None)
        parent = get_config_dir() if scope == "user" else path / ".illusion"
        _install_web_test_plugin(parent / "plugins/lookalike", "browser-use", enabled_by_default=False)
        workspace = await _web_test_workspace(host, path)
        session = await host._create_session(workspace.cwd)
        events = await _web_plugin_toggle(host, "browser-use", True, cwd=workspace.cwd, plugin_scope=scope)
        assert events[-1].type == "web_setting_changed"
        plugin, = workspace.current_plugins()
        assert plugin.enabled and plugin.scope == scope
        row, = events[0].web_resources["plugins"]
        assert row["is_builtin_browser"] is False and row["enabled"] is True
        assert workspace.browser_manager is session.bundle.browser_manager is None
        assert session.engine.tool_registry.get("browser_navigate") is None

    async def test_stale_targets_invalid_values_and_failed_setter_have_no_runtime_effect(
        self, plugin_host, tmp_path, monkeypatch,
    ):
        host = plugin_host
        a, b, outside = [tmp_path / key for key in ("a", "b", "unregistered")]
        for path in (a, b, outside):
            _install_web_test_plugin(path / ".illusion/plugins/notes", hooks=_notes_hook("keep"))
        first, other = [await _web_test_workspace(host, path) for path in (a, b)]
        active = await host._create_session(first.cwd)
        host._set_active_session(active.session_id)
        original = active.engine._hook_executor._registry
        # 即使一个选择器有效，另一个过期或不一致的选择器也必须使整个写操作失败。
        for target in [
            {"cwd": str(outside)}, {"cwd": ""}, {"session_id": "missing"}, {"session_id": ""},
            {"cwd": first.cwd, "session_id": "missing"}, {"cwd": str(outside), "session_id": active.session_id},
            {"cwd": other.cwd, "session_id": active.session_id}, {"cwd": first.cwd, "plugin_scope": "user"},
        ]:
            events = await _web_plugin_toggle(host, "notes", False, **target)
            assert [e.type for e in events] == ["web_plugin_toggle_error"], target
        for value in (None, "false", "true", 0, 1, [], {}):
            events = await _web_plugin_toggle(host, "notes", value, cwd=first.cwd)
            assert [e.type for e in events] == ["web_plugin_toggle_error"], value
        for name in ("", "   ", "not-installed"):
            events = await _web_plugin_toggle(host, name, True, cwd=first.cwd)
            assert [e.type for e in events] == ["web_plugin_toggle_error"], name
        assert all(not (p / ".illusion/permissions.json").exists() for p in (a, b, outside))
        policy = a / ".illusion/permissions.json"
        for invalid in ('{"enabled_plugins":[]}', '{'):
            policy.write_text(invalid, encoding="utf-8")
            events = await _web_plugin_toggle(host, "browser-use", True, cwd=first.cwd)
            assert [e.type for e in events] == ["web_plugin_toggle_error"]
            assert policy.read_text(encoding="utf-8") == invalid
        policy.write_text("{}", encoding="utf-8")
        monkeypatch.setattr("illusion.permissions.loader.atomic_write_text", MagicMock(side_effect=OSError("write failed")))
        events = await _web_plugin_toggle(host, "notes", False, cwd=first.cwd)
        assert [e.type for e in events] == ["web_plugin_toggle_error"] and "write failed" in events[0].message
        assert policy.read_text(encoding="utf-8") == "{}"
        assert not get_config_file_path().exists()
        assert active.engine._hook_executor._registry is original
        assert all(root.browser_manager is None for root in (first, other, active.bundle))

    async def test_legacy_command_writes_do_not_use_the_terminal_handler(self, plugin_host, tmp_path):
        host = plugin_host
        _install_web_test_plugin(tmp_path / "workspace/.illusion/plugins/notes")
        root = await _web_test_workspace(host, tmp_path / "workspace")
        session = await host._create_session(root.cwd)
        host._set_active_session(session.session_id)
        session.busy = True
        for request in [
            FrontendRequest(type="web_query", command="plugin", args="disable notes", cwd=root.cwd),
            FrontendRequest(type="web_query", command="plugin enable", args="notes", cwd=root.cwd),
            FrontendRequest(type="submit_line", line=" /plugin   disable notes ", session_id="stale", cwd=root.cwd),
        ]:
            host._emit.reset_mock()
            await host._dispatch_request(request)
            event, = [call.args[0] for call in host._emit.await_args_list]
            assert event.type == "web_plugin_toggle_error" and event.cwd == root.cwd
            assert "插件面板" in event.message and session.busy
        assert not (Path(root.cwd) / ".illusion/permissions.json").exists()
        await host._dispatch_request(FrontendRequest(type="web_query", command="plugin", args="list"))
        assert host._emit.await_args.args[0].type == "web_query_result"

    async def test_invalid_wire_scope_and_partial_refresh_report_only_plugin_error(self, plugin_host, tmp_path, monkeypatch):
        from starlette.websockets import WebSocketDisconnect

        host = plugin_host
        _install_web_test_plugin(tmp_path / "workspace/.illusion/plugins/notes")
        root = await _web_test_workspace(host, tmp_path / "workspace")
        monkeypatch.setattr(root.hook_executor, "update_registry", MagicMock(side_effect=RuntimeError("refresh failed")))
        events = await _web_plugin_toggle(host, "notes", False, cwd=root.cwd)
        assert [e.type for e in events] == ["web_resources", "web_plugin_toggle_error"]
        assert "已保存" in events[-1].message and events[-1].cwd == root.cwd
        assert json.loads((Path(root.cwd) / ".illusion/permissions.json").read_text())["enabled_plugins"] == {"notes": False}
        host._emit.reset_mock()
        host._shutdown = AsyncMock()
        host._websocket.receive_text = AsyncMock(side_effect=[
            json.dumps({"type": "web_plugin_toggle", "plugin_scope": "unknown", "cwd": root.cwd}), WebSocketDisconnect(),
        ])
        await host._read_requests()
        error, = [call.args[0] for call in host._emit.await_args_list]
        assert error.type == "web_plugin_toggle_error" and error.cwd == root.cwd and error.message

    async def test_legacy_target_uses_active_then_default_workspace(self, plugin_host, tmp_path):
        host = plugin_host
        for key in ("a", "b"):
            _install_web_test_plugin(tmp_path / key / ".illusion/plugins/notes")
        first, other = [await _web_test_workspace(host, tmp_path / key) for key in ("a", "b")]
        session = await host._create_session(other.cwd)
        host._set_active_session(session.session_id)
        events = await _web_plugin_toggle(host, "notes", False)
        assert events[0].type == "web_resources" and events[0].cwd == other.cwd
        assert not (Path(first.cwd) / ".illusion/permissions.json").exists()
        host._active_session_id = None
        events = await _web_plugin_toggle(host, "notes", False)
        assert events[0].type == "web_resources" and events[0].cwd == first.cwd
        assert "notes" not in load_settings().enabled_plugins
