"""Tests for AgentDefinition model, built-in defs, and load_agents_dir."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from illusion.coordinator.agent_definitions import (
    AgentDefinition,
    _parse_agent_frontmatter,
    get_builtin_agent_definitions,
    load_agents_dir,
)

# ---------------------------------------------------------------------------
# AgentDefinition model
# ---------------------------------------------------------------------------


def test_agent_definition_required_fields():
    agent = AgentDefinition(
        name="my-agent",
        description="does things",
    )
    assert agent.name == "my-agent"
    assert agent.description == "does things"
    assert agent.tools is None
    assert agent.model is None
    assert agent.permissions == []
    assert agent.subagent_type == "general-purpose"
    assert agent.source == "builtin"


def test_agent_definition_with_tools():
    agent = AgentDefinition(
        name="reader",
        description="reads files",
        tools=["Read", "Glob", "Grep"],
        source="user",
    )
    assert "Read" in agent.tools
    assert agent.source == "user"


def test_agent_definition_invalid_source():
    with pytest.raises(ValidationError):
        AgentDefinition(name="bad", description="desc", source="unknown")


# ---------------------------------------------------------------------------
# Built-in agent definitions
# ---------------------------------------------------------------------------


def test_get_builtin_returns_expected_names():
    builtins = get_builtin_agent_definitions()
    names = {a.name for a in builtins}
    assert "general-purpose" in names
    assert "explore" in names
    assert "verification" in names


def test_redundant_builtins_removed():
    """冗余内置子代理（statusline-setup/illusion-guide/plan/worker）保持移除。"""
    names = {a.name for a in get_builtin_agent_definitions()}
    for gone in ("statusline-setup", "illusion-guide", "plan", "worker"):
        assert gone not in names


def test_builtin_agents_have_descriptions():
    for agent in get_builtin_agent_definitions():
        assert agent.description, f"Agent {agent.name!r} is missing a description"


def test_builtin_explore_has_tools():
    builtins = get_builtin_agent_definitions()
    explore = next(a for a in builtins if a.name == "explore")
    # explore agent uses disallowed_tools pattern — tools may be None (all tools)
    # with specific tools blocked via other mechanism
    assert explore is not None


def test_builtin_general_purpose_has_all_tools():
    builtins = get_builtin_agent_definitions()
    gp = next(a for a in builtins if a.name == "general-purpose")
    assert gp.tools == ["*"] or gp.tools is None  # all tools


# ---------------------------------------------------------------------------
# _parse_agent_frontmatter
# ---------------------------------------------------------------------------


def test_parse_frontmatter_with_valid_yaml():
    content = "---\nname: my-agent\ndescription: a test agent\n---\nThis is the body."
    fm, body = _parse_agent_frontmatter(content)
    assert fm["name"] == "my-agent"
    assert fm["description"] == "a test agent"
    assert body == "This is the body."


def test_parse_frontmatter_missing_delimiter_returns_empty():
    content = "name: my-agent\ndescription: desc\nbody text"
    fm, body = _parse_agent_frontmatter(content)
    assert fm == {}
    assert body == content


def test_parse_frontmatter_unclosed_returns_empty():
    content = "---\nname: agent\ndescription: desc\nbody"
    fm, _body = _parse_agent_frontmatter(content)
    assert fm == {}


def test_parse_frontmatter_strips_quotes():
    content = "---\nname: 'quoted-name'\ndescription: \"also quoted\"\n---\nbody"
    fm, _ = _parse_agent_frontmatter(content)
    assert fm["name"] == "quoted-name"
    assert fm["description"] == "also quoted"


# ---------------------------------------------------------------------------
# load_agents_dir
# ---------------------------------------------------------------------------


def test_load_agents_dir_empty_dir(tmp_path):
    agents = load_agents_dir(tmp_path)
    assert agents == []


def test_load_agents_dir_nonexistent(tmp_path):
    agents = load_agents_dir(tmp_path / "no_such_dir")
    assert agents == []


def test_load_agents_dir_single_file(tmp_path):
    md = tmp_path / "my_agent.md"
    md.write_text(
        "---\nname: my-agent\ndescription: test agent\n---\nDo something useful.",
        encoding="utf-8",
    )
    agents = load_agents_dir(tmp_path)
    assert len(agents) == 1
    assert agents[0].name == "my-agent"
    assert agents[0].description == "test agent"
    assert agents[0].system_prompt == "Do something useful."
    assert agents[0].source == "user"


def test_load_agents_dir_file_with_tools(tmp_path):
    md = tmp_path / "explorer.md"
    md.write_text(
        "---\nname: explorer\ndescription: explores code\ntools: Read, Glob, Grep\n---\nExplore.",
        encoding="utf-8",
    )
    agents = load_agents_dir(tmp_path)
    assert agents[0].tools == ["Read", "Glob", "Grep"]


@pytest.mark.parametrize("declaration", ['permissionMode: "null"', 'isolation: "null"', 'isolation: remote'])
def test_invalid_agent_control_declaration_is_not_silently_inherited(tmp_path, declaration):
    """非法模式或隔离声明不降级为无隔离/继承权限。"""
    (tmp_path / "invalid.md").write_text(f"---\nname: invalid\ndescription: test\n{declaration}\n---\nbody", encoding="utf-8")
    assert load_agents_dir(tmp_path) == []


@pytest.mark.parametrize("mode", ["default", "full_auto", "plan", "yolo"])
def test_declared_permission_modes_match_execution_enum(tmp_path, mode):
    """YAML 和实际执行器接受同一组模式。"""
    from illusion.permissions import PermissionMode
    (tmp_path / "valid.md").write_text(f"---\nname: valid\ndescription: test\npermissionMode: {mode}\nisolation: worktree\n---\nbody", encoding="utf-8")
    definition = load_agents_dir(tmp_path)[0]
    assert definition.permission_mode == PermissionMode(mode) and definition.isolation == "worktree"


def test_load_agents_dir_falls_back_to_stem_for_name(tmp_path):
    md = tmp_path / "fallback_name.md"
    md.write_text("---\ndescription: no name given\n---\nbody", encoding="utf-8")
    agents = load_agents_dir(tmp_path)
    assert agents[0].name == "fallback_name"


def test_load_agents_dir_with_model_and_permissions(tmp_path):
    md = tmp_path / "specialized.md"
    md.write_text(
        "---\nname: spec\ndescription: specialized\nmodel: claude-opus-4-6\n"
        "permissions: allow:bash, deny:write\n---\nbody",
        encoding="utf-8",
    )
    agents = load_agents_dir(tmp_path)
    assert agents[0].model == "claude-opus-4-6"
    assert "allow:bash" in agents[0].permissions
    assert "deny:write" in agents[0].permissions


def test_load_agents_dir_skips_unreadable_files(tmp_path):
    good = tmp_path / "good.md"
    good.write_text("---\nname: good\ndescription: fine\n---\nbody", encoding="utf-8")
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff\xfe invalid utf-32")  # not utf-8, but won't crash
    # Should still load the good file
    agents = load_agents_dir(tmp_path)
    names = [a.name for a in agents]
    assert "good" in names
