"""MCP 模块启停的 WS 集成回归（复现项目级服务器启停往返）。

覆盖用户报告：项目级 MCP 关闭后 UI 快照应回显 enabled=false，再次启用
不应报「未找到 MCP 服务器配置」。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from illusion.mcp.client import McpClientManager
from illusion.ui.protocol import FrontendRequest
from illusion.ui.runtime import build_runtime
from illusion.ui.web.ws_host import WebBackendHost, WebHostConfig, _cwd_key, _WorkspaceState


@pytest.fixture
async def host(monkeypatch):
    from illusion.tasks.manager import get_task_manager

    monkeypatch.setattr(McpClientManager, "connect_all", AsyncMock())
    monkeypatch.setattr(get_task_manager(), "on_task_complete", None)
    monkeypatch.setenv("ILLUSION_BROWSER_PREWARM", "0")
    h = WebBackendHost(WebHostConfig(), MagicMock())
    h._emit = AsyncMock()
    yield h
    await h._close_workspace_bundles()


async def _toggle(host, workspace, enabled: bool, scope: str = "project", name: str = "my-coffee"):
    host._emit.reset_mock()
    await host._web_api.handle(FrontendRequest(
        type="web_module_toggle", module="mcp", setting_key=name,
        setting_value=enabled, scope=scope, cwd=str(workspace),
    ))
    return [call.args[0] for call in host._emit.await_args_list]


def _snapshot_row(events, name: str = "my-coffee") -> dict:
    snapshots = [e for e in events if e.type == "web_resources"]
    assert snapshots, [e.type for e in events]
    return next(
        p for p in snapshots[-1].web_resources["mcp_servers"] if p["name"] == name
    )


async def test_project_mcp_toggle_round_trip(host, tmp_path):
    workspace = tmp_path / "ws"
    (workspace / ".illusion").mkdir(parents=True)
    (workspace / ".illusion" / "mcp.json").write_text(json.dumps({
        "mcpServers": {"my-coffee": {"type": "streamablehttp", "url": "https://example.com/mcp"}},
    }), encoding="utf-8")
    bundle = await build_runtime(cwd=str(workspace), api_client=MagicMock())
    host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
    host._bundle = bundle

    events = await _toggle(host, workspace, False)
    row = _snapshot_row(events)
    assert row["enabled"] is False and row["scope"] == "project"
    policy = json.loads((workspace / ".illusion" / "permissions.json").read_text(encoding="utf-8"))
    assert policy["enabled_mcp_servers"]["my-coffee"] is False

    events = await _toggle(host, workspace, True)
    row = _snapshot_row(events)
    assert row["enabled"] is True
    policy = json.loads((workspace / ".illusion" / "permissions.json").read_text(encoding="utf-8"))
    assert "my-coffee" not in policy.get("enabled_mcp_servers", {})


async def test_scope_missing_or_wrong_still_routes_to_project_config(host, tmp_path):
    """旧版前端/过期快照传 scope=user 时，仍按实际配置作用域路由而非报错。"""
    workspace = tmp_path / "ws2"
    (workspace / ".illusion").mkdir(parents=True)
    (workspace / ".illusion" / "mcp.json").write_text(json.dumps({
        "mcpServers": {"my-coffee": {"command": "echo", "args": []}},
    }), encoding="utf-8")
    bundle = await build_runtime(cwd=str(workspace), api_client=MagicMock())
    host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
    host._bundle = bundle

    events = await _toggle(host, workspace, False, scope="user")
    errors = [e for e in events if e.type == "web_module_toggle_error"]
    assert not errors, errors[0].message if errors else ""
    row = _snapshot_row(events)
    assert row["enabled"] is False


class TestMcpRuntimeSync:
    """MCP 启停必须热卸载/热挂载运行时连接与工具（不能只在下次建会话生效）。"""

    async def test_disable_unmounts_tools_and_enable_remounts(self, host, tmp_path, monkeypatch):
        from illusion.mcp.client import McpClientManager
        from illusion.mcp.types import McpToolInfo
        from illusion.services.module_toggle import set_mcp_server_enabled  # noqa: F401  语义参照

        workspace = tmp_path / "ws3"
        (workspace / ".illusion").mkdir(parents=True)
        (workspace / ".illusion" / "mcp.json").write_text(json.dumps({
            "mcpServers": {"weather": {"command": "echo", "args": []}},
        }), encoding="utf-8")
        bundle = await build_runtime(cwd=str(workspace), api_client=MagicMock())
        host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
        host._bundle = bundle
        manager = bundle.mcp_manager

        # 模拟运行中的已挂载状态：连接 + 工具注册（避免真实拉起子进程）
        monkeypatch.setattr(McpClientManager, "_connect_stdio", AsyncMock())
        monkeypatch.setattr(McpClientManager, "_connect_remote", AsyncMock())
        manager._server_configs["weather"] = manager.get_server_config("weather")
        manager.list_tools = MagicMock(return_value=[McpToolInfo(
            server_name="weather", name="brew", description="", input_schema={},
        )])
        from illusion.tools.mcp_tool import McpToolAdapter

        adapter = McpToolAdapter(manager, manager.list_tools()[0])
        bundle.tool_registry.register(adapter)
        assert bundle.tool_registry.get(adapter.name) is not None

        events = await _toggle(host, workspace, False, name="weather")
        assert not [e for e in events if e.type == "web_module_toggle_error"]
        # 连接被卸载、工具从注册表移除，当前会话立即不可调用
        assert "weather" not in manager.server_names()
        assert bundle.tool_registry.get(adapter.name) is None
        row = _snapshot_row(events, "weather")
        assert row["enabled"] is False and row["state"] == "disabled"

        events = await _toggle(host, workspace, True, name="weather")
        assert not [e for e in events if e.type == "web_module_toggle_error"]
        # 重新启用：立即重连并挂载工具（无需重建会话）
        assert "weather" in manager.server_names()
        assert bundle.tool_registry.get(adapter.name) is not None
        row = _snapshot_row(events, "weather")
        assert row["enabled"] is True
