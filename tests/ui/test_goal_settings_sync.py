"""apply_goal_settings_sync 热切换单元测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from illusion.goal.service import GoalService
from illusion.tools.base import ToolRegistry
from illusion.tools.goal_tools import GetGoalTool
from illusion.ui.web.ws_host import WebBackendHost

GOAL_TOOL_NAMES = {"get_goal"}


def _make_host(goal_enabled: bool) -> tuple[WebBackendHost, MagicMock]:
    host = WebBackendHost.__new__(WebBackendHost)
    bundle = MagicMock()
    bundle.tool_registry = ToolRegistry()
    bundle.engine._tool_metadata = {}
    bundle.engine._goal_service = None
    bundle.engine.goal_service = None

    from illusion.config.settings import Settings

    settings = Settings()
    settings.goal.enabled = goal_enabled
    bundle.current_settings = MagicMock(return_value=settings)

    host._bundle = bundle
    host._active_bundle = MagicMock(return_value=bundle)
    host._workspace_bundles = MagicMock(return_value=[bundle])
    host._sessions = {}
    host._create_background_task = MagicMock()
    host._emit = AsyncMock()
    host._status_snapshot = MagicMock(return_value={})
    return host, bundle


def _register_goal_tools(registry: ToolRegistry) -> None:
    registry.register(GetGoalTool())


def test_goal_hot_toggle_on_reaches_materialized_session():
    host, bundle = _make_host(goal_enabled=True)
    session = MagicMock()
    session.engine._tool_metadata = {}
    session.engine._goal_service = None
    session.engine.goal_service = None
    session.bundle = MagicMock()
    session.bundle.tool_registry = ToolRegistry()
    host._sessions = {"s1": session}

    host.apply_goal_settings_sync()

    assert isinstance(bundle.engine._goal_service, GoalService)
    assert isinstance(session.engine._goal_service, GoalService)
    assert session.engine._goal_service is not bundle.engine._goal_service
    assert session.engine._tool_metadata["goal_service"] is session.engine._goal_service
    assert bundle.engine._tool_metadata["goal_service"] is bundle.engine._goal_service
    for reg in (bundle.tool_registry, session.bundle.tool_registry):
        assert GOAL_TOOL_NAMES <= {t.name for t in reg.list_tools()}


def test_goal_hot_toggle_off_clears_materialized_session():
    host, bundle = _make_host(goal_enabled=False)
    stale_service = GoalService()
    _register_goal_tools(bundle.tool_registry)

    session = MagicMock()
    session.engine._tool_metadata = {"goal_service": stale_service}
    session.engine._goal_service = stale_service
    session.engine.goal_service = stale_service
    session.bundle = MagicMock()
    session.bundle.tool_registry = ToolRegistry()
    _register_goal_tools(session.bundle.tool_registry)
    host._sessions = {"s1": session}

    host.apply_goal_settings_sync()

    assert bundle.engine._goal_service is None
    assert session.engine._goal_service is None
    assert "goal_service" not in bundle.engine._tool_metadata
    assert "goal_service" not in session.engine._tool_metadata
    for reg in (bundle.tool_registry, session.bundle.tool_registry):
        assert not (GOAL_TOOL_NAMES & {t.name for t in reg.list_tools()})


def test_goal_hot_toggle_dedupes_shared_engine():
    host, bundle = _make_host(goal_enabled=True)
    session = MagicMock()
    session.engine = bundle.engine
    session.bundle = MagicMock()
    session.bundle.tool_registry = bundle.tool_registry
    host._sessions = {"s1": session}

    host.apply_goal_settings_sync()

    assert isinstance(session.engine._goal_service, GoalService)
    assert GOAL_TOOL_NAMES <= {t.name for t in session.bundle.tool_registry.list_tools()}
