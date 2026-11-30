"""模块启停后的系统提示词与工具描述同步（Web + 终端共用加载器）。"""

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


async def _toggle(host, workspace, module: str, name: str, enabled: bool, scope: str = "project"):
    host._emit.reset_mock()
    await host._web_api.handle(FrontendRequest(
        type="web_module_toggle", module=module, setting_key=name,
        setting_value=enabled, scope=scope, cwd=str(workspace),
    ))
    return [call.args[0] for call in host._emit.await_args_list]


async def test_disabling_project_skill_rebuilds_system_prompt(host, tmp_path):
    workspace = tmp_path / "ws"
    skill_dir = workspace / ".illusion" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo skill\n---\nbody", encoding="utf-8")
    bundle = await build_runtime(cwd=str(workspace), api_client=MagicMock())
    host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
    host._bundle = bundle

    assert "demo-skill" in bundle.engine._system_prompt

    events = await _toggle(host, workspace, "skill", "demo-skill", False)
    assert not [e for e in events if e.type == "web_module_toggle_error"]
    # 提示词重建：模型不再被告知该技能可用
    assert "demo-skill" not in bundle.engine._system_prompt

    await _toggle(host, workspace, "skill", "demo-skill", True)
    assert "demo-skill" in bundle.engine._system_prompt


async def test_disabling_project_agent_hides_it_from_agent_tool_description(host, tmp_path):
    workspace = tmp_path / "ws2"
    agents_dir = workspace / ".illusion" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "synth.md").write_text(
        "---\nname: synth\ndescription: synthesis helper\n---\nbody", encoding="utf-8")
    bundle = await build_runtime(cwd=str(workspace), api_client=MagicMock())
    host._workspaces[_cwd_key(bundle.cwd)] = _WorkspaceState(cwd=bundle.cwd, bundle=bundle)
    host._bundle = bundle

    tool = bundle.tool_registry.get("agent")
    assert tool is not None and "- synth:" in tool.description

    await _toggle(host, workspace, "agent", "synth", False)
    # Agent 工具描述按工作区解析项目级启用映射：被禁用代理不再出现在提示中
    assert "- synth:" not in tool.description
    # 实际派发同样拒绝
    from illusion.coordinator.agent_definitions import get_agent_definition

    assert get_agent_definition("synth", cwd=str(workspace)) is None
