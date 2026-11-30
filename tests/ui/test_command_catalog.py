"""命令面隔离测试。"""

from types import SimpleNamespace

import pytest

from illusion.skills.registry import SkillRegistry
from illusion.skills.types import SkillDefinition
from illusion.ui.command_catalog import (
    slash_resource_entries,
    terminal_command_catalog,
    web_builtin_names,
)


def _bundle(*names: str, cwd: str = "workspace") -> SimpleNamespace:
    commands = SimpleNamespace(
        list_commands=lambda: [SimpleNamespace(name=name) for name in names]
    )
    return SimpleNamespace(commands=commands, cwd=cwd)


def test_web_builtin_names_are_whitelist_intersection() -> None:
    bundle = _bundle("exit", "compact", "goal", "model", "export")

    assert web_builtin_names(bundle) == ["/compact", "/export", "/goal"]
    assert "/exit" not in web_builtin_names(bundle)
    assert "/model" not in web_builtin_names(bundle)


def test_web_dynamic_names_cannot_shadow_builtin_commands() -> None:
    bundle = _bundle("exit", "compact", "goal")
    entries = [
        {"name": "exit", "kind": "skill", "description": "shadow"},
        {"name": "compact", "kind": "command", "description": "shadow"},
        {"name": "project:review", "kind": "command", "description": "review"},
    ]

    candidates = slash_resource_entries(bundle, entries)

    assert [entry["name"] for entry in candidates] == ["/project:review"]


def test_terminal_names_keep_exit_and_append_workspace_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _bundle("help", "exit", "compact", cwd="workspace-a")
    entries = [
        {"name": "/workspace-a:review", "kind": "command"},
        {"name": "/exit", "kind": "skill"},
    ]
    monkeypatch.setattr(
        "illusion.ui.command_catalog.dynamic_command_entries",
        lambda cwd: entries,
    )

    names, resources = terminal_command_catalog(bundle)
    assert [resource["name"] for resource in resources] == ["/workspace-a:review"]

    assert names[:3] == ["/help", "/exit", "/compact"]
    assert "/workspace-a:review" in names
    assert names.count("/exit") == 1


def test_catalog_preserves_resource_kind_source_and_safe_aliases(monkeypatch):
    bundle = _bundle("exit", "help")
    raw = [
        {"name": "/pkg:clean", "kind": "skill", "source": "plugin"},
        {"name": "/pkg:clean", "kind": "command", "source": "plugin", "description": "Run clean"},
        {"name": "/pkg:help", "kind": "command", "source": "plugin"},
        {"name": "/pkg:review", "kind": "skill", "source": "plugin"},
        {"name": "/one:deploy", "kind": "command", "source": "project"},
        {"name": "/two:deploy", "kind": "command", "source": "project"},
        {"name": "/note", "kind": "skill", "source": "user"},
        {"name": "/pkg:note", "kind": "command", "source": "plugin"},
    ]
    monkeypatch.setattr("illusion.ui.command_catalog.dynamic_command_entries", lambda cwd: raw)
    names, resources = terminal_command_catalog(bundle)
    assert resources == slash_resource_entries(bundle, raw)
    assert names == ["/exit", "/help", *(item["name"] for item in resources)]
    assert {item["name"] for item in resources if item["accepts_short_name"]} == {"/pkg:review"}
    assert resources[0] == {
        "name": "/pkg:clean", "kind": "command", "source": "plugin",
        "description": "Run clean", "accepts_short_name": False,
    }


def test_hosts_publish_separate_command_surfaces() -> None:
    from illusion.ui.backend_host import ReactBackendHost
    from illusion.ui.web.ws_host import WebBackendHost

    bundle = _bundle("help", "exit", "compact", "goal")
    terminal = ReactBackendHost.__new__(ReactBackendHost)
    terminal._bundle = bundle
    web = WebBackendHost.__new__(WebBackendHost)
    web._bundle = bundle

    names, _ = terminal._slash_command_catalog()
    assert "/exit" in names
    assert "/exit" not in web._slash_command_names()
    assert web._slash_command_names() == ["/compact", "/goal"]


def test_resource_dynamic_candidates_follow_workspace_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from illusion.config.settings import load_settings
    from illusion.ui.web.ws_web_api import _collect_resources

    def catalog_for(cwd: str) -> list[SkillDefinition]:
        # 快照层改用全量发现（含禁用项回显），斜杠候选仅取 enabled 条目
        name = "workspace-a:review" if cwd.endswith("a") else "workspace-b:review"
        return [
            SkillDefinition(name=name, description="review", content="", source="project", kind="command"),
            SkillDefinition(name="exit", description="shadow", content="", source="project"),
        ]

    monkeypatch.setattr("illusion.skills.loader.load_all_skill_definitions", catalog_for)
    monkeypatch.setattr(
        "illusion.coordinator.agent_definitions.get_all_agent_definitions",
        lambda cwd: [],
    )
    from illusion.permissions.schemas import ProjectPermissions

    monkeypatch.setattr(
        "illusion.permissions.loader.load_project_permissions",
        lambda cwd, **kwargs: ProjectPermissions(),
    )

    def make_bundle(cwd: str) -> SimpleNamespace:
        return SimpleNamespace(
            cwd=cwd,
            commands=_bundle("exit", "compact").commands,
            current_plugins=list,
            current_settings=load_settings,
            mcp_manager=SimpleNamespace(list_statuses=list),
        )

    first = _collect_resources(make_bundle(str(tmp_path / "a")))
    second = _collect_resources(make_bundle(str(tmp_path / "b")))

    assert [entry["name"] for entry in first["slash_commands"]] == ["/workspace-a:review"]
    assert [entry["name"] for entry in second["slash_commands"]] == ["/workspace-b:review"]
    assert all(entry["name"] != "/exit" for entry in first["slash_commands"])


def test_disabled_resources_are_excluded_from_suggestions() -> None:
    """enabled=false 的技能/命令不得出现在斜杠补全目录（输入框建议）。"""
    bundle = _bundle("exit")
    entries = [
        {"name": "report", "kind": "command", "description": "d", "enabled": False},
        {"name": "keep", "kind": "skill", "description": "k", "enabled": True},
        {"name": "legacy", "kind": "skill", "description": "l"},
    ]

    candidates = slash_resource_entries(bundle, entries)

    names = [entry["name"] for entry in candidates]
    assert "/report" not in names
    assert "/keep" in names and "/legacy" in names  # 未声明视为启用
