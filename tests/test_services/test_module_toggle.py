"""扩展模块启停服务测试（services/module_toggle.py）。

覆盖七大模块的启停存储路由与加载器过滤联动（统一 enabled_* 映射语义）：
- skill/command：用户级 settings.enabled_skills / 项目级 permissions.enabled_skills
- rule：项目级 enabled_rules
- hook：用户级 settings.enabled_hooks / 项目级 enabled_hooks（事件级粒度）
- agent：用户级 settings.enabled_agents / 项目级 enabled_agents（派发过滤）
- mcp：settings.mcp_servers enabled 标记 / 项目级 enabled_mcp_servers
- set_module_enabled 的请求路由与参数校验
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from illusion.config.settings import load_settings, save_settings
from illusion.coordinator.agent_definitions import (
    get_agent_definition,
    get_all_agent_definitions,
    is_agent_enabled,
)
from illusion.hooks.loader import collect_hook_catalog, load_hook_registry
from illusion.mcp.config import collect_mcp_catalog
from illusion.permissions.loader import load_project_permissions
from illusion.services.module_toggle import (
    ModuleToggleError,
    set_agent_enabled,
    set_hook_event_enabled,
    set_mcp_server_enabled,
    set_module_enabled,
    set_rule_enabled,
    set_skill_enabled,
)
from illusion.skills.loader import (
    get_skill_enabled_preferences,
    load_all_skill_definitions,
    load_skill_registry,
)


@pytest.fixture()
def config_root(tmp_path: Path) -> Path:
    """复用全局 ILLUSION_CONFIG_DIR 隔离（conftest 指向 tmp/config），返回根路径。"""
    from illusion.config.paths import get_config_dir

    root = get_config_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_user_skill(root: Path, name: str = "demo-skill") -> None:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: demo\n---\nbody", encoding="utf-8")


class TestSkillToggle:
    """技能/命令启停：存储路由与注册表过滤联动。"""

    def test_user_skill_disable_goes_to_settings(self, config_root: Path) -> None:
        _make_user_skill(config_root)
        assert load_skill_registry().get("demo-skill") is not None

        scope = set_skill_enabled("demo-skill", False, source="user")
        assert scope == "user"
        assert load_settings().enabled_skills["demo-skill"] is False
        # 注册表过滤（运行时口径）与全量清单回显（管理口径）
        assert load_skill_registry().get("demo-skill") is None
        assert "demo-skill" in {d.name for d in load_all_skill_definitions()}
        project_prefs, user_prefs = get_skill_enabled_preferences()
        from illusion.config.enabled import resolve

        assert resolve("demo-skill", project_prefs, user_prefs) is False

        scope = set_skill_enabled("demo-skill", True, source="user")
        assert scope == "user"
        assert load_skill_registry().get("demo-skill") is not None
        project_prefs, user_prefs = get_skill_enabled_preferences()
        assert resolve("demo-skill", project_prefs, user_prefs) is True

    def test_project_skill_disable_goes_to_permissions(self, config_root: Path, tmp_path: Path) -> None:
        cwd = tmp_path / "project"
        skill_dir = cwd / ".illusion" / "skills" / "proj-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: proj-skill\ndescription: demo\n---\nbody", encoding="utf-8")

        scope = set_skill_enabled("proj-skill", False, cwd=str(cwd), source="project")
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_skills["proj-skill"] is False
        assert "proj-skill" not in load_settings().enabled_skills
        assert load_skill_registry(cwd).get("proj-skill") is None

        set_skill_enabled("proj-skill", True, cwd=str(cwd), source="project")
        # 启用后条目被移除（回到默认），运行时恢复可用
        assert "proj-skill" not in load_project_permissions(cwd).enabled_skills
        assert load_skill_registry(cwd).get("proj-skill") is not None

    def test_enable_clears_only_effective_layers(self, config_root: Path, tmp_path: Path) -> None:
        """启用只清除真正生效的禁用声明，不在无声明层凭空写入 true。"""
        from illusion.permissions.loader import set_project_enabled_entry

        _make_user_skill(config_root)
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        # 仅用户层有禁用声明：启用只清用户层，项目文件不应出现 demo-skill
        settings = load_settings()
        settings.enabled_skills["demo-skill"] = False
        save_settings(settings)

        set_skill_enabled("demo-skill", True, cwd=str(cwd), source="user")
        # 用户层条目被移除（回到默认启用），项目层从未写入
        assert "demo-skill" not in load_settings().enabled_skills
        assert "demo-skill" not in load_project_permissions(cwd).enabled_skills

        # 双存储都有禁用声明时，启用逐层清除
        settings = load_settings()
        settings.enabled_skills["demo-skill"] = False
        save_settings(settings)
        set_project_enabled_entry(cwd, "enabled_skills", "demo-skill", False)
        set_skill_enabled("demo-skill", True, cwd=str(cwd), source="user")
        assert "demo-skill" not in load_settings().enabled_skills
        assert "demo-skill" not in load_project_permissions(cwd).enabled_skills

    def test_enable_without_declarations_writes_nothing(self, config_root: Path, tmp_path: Path) -> None:
        """没有任何禁用声明时，启用是纯无操作（不产生配置文件）。"""
        _make_user_skill(config_root)
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        before = load_settings().model_dump()
        set_skill_enabled("demo-skill", True, cwd=str(cwd), source="user")
        assert load_settings().model_dump()["enabled_skills"] == before["enabled_skills"]
        assert not (cwd / ".illusion" / "permissions.json").exists()

    def test_project_plugin_skill_routes_to_project(self, config_root: Path, tmp_path: Path) -> None:
        """插件资源的写入层级由插件安装作用域决定（项目级插件 → 项目文件）。"""
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        scope = set_skill_enabled("demo-plugin:demo-skill", False, cwd=str(cwd), source="project")
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_skills["demo-plugin:demo-skill"] is False
        assert "demo-plugin:demo-skill" not in load_settings().enabled_skills

    def test_user_plugin_skill_routes_to_user(self, config_root: Path, tmp_path: Path) -> None:
        """用户级插件资源只写用户配置，不污染项目文件。"""
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        scope = set_skill_enabled("browser-use:control-browser", False, cwd=str(cwd), source="user")
        assert scope == "user"
        assert load_settings().enabled_skills["browser-use:control-browser"] is False
        assert "browser-use:control-browser" not in load_project_permissions(cwd).enabled_skills


class TestRuleToggle:
    """规则启停：仅项目级存储。"""

    def test_rule_disable_and_enable(self, tmp_path: Path) -> None:
        cwd = tmp_path / "project"
        rules_dir = cwd / ".illusion" / "rules"
        rules_dir.mkdir(parents=True)
        (rules_dir / "coding.md").write_text("# rule", encoding="utf-8")

        scope = set_rule_enabled("coding", False, str(cwd))
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_rules["coding"] is False

        scope = set_rule_enabled("coding", True, str(cwd))
        assert "coding" not in load_project_permissions(cwd).enabled_rules

    def test_rule_requires_cwd(self, tmp_path: Path) -> None:
        # 空目录显式拒绝；.illusion 不存在的目录由权限文件解析拒绝（strict resolve）
        with pytest.raises(ValueError):
            set_rule_enabled("coding", False, "")
        missing = tmp_path / "no-illusion-dir"
        missing.mkdir()
        with pytest.raises(ValueError):
            set_rule_enabled("coding", False, str(missing))


class TestHookToggle:
    """钩子事件启停：事件级粒度，加载器过滤联动。"""

    def _settings_with_hook(self) -> None:
        settings = load_settings()
        settings.hooks = {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo hi"}]}],
        }
        save_settings(settings)

    def test_user_event_disable_goes_to_settings(self) -> None:
        from illusion.hooks.events import HookEvent

        self._settings_with_hook()
        plugins: list = []

        scope = set_hook_event_enabled("PreToolUse", False, source="user")
        assert scope == "user"
        assert load_settings().enabled_hooks["PreToolUse"] is False
        registry = load_hook_registry(load_settings(), plugins)
        assert registry.get_hooks_flat(HookEvent.PRE_TOOL_USE) == []
        catalog = collect_hook_catalog(load_settings(), plugins)
        assert catalog and all(entry["enabled"] is False for entry in catalog)

        set_hook_event_enabled("PreToolUse", True, source="user")
        assert load_hook_registry(load_settings(), plugins).get_hooks_flat(HookEvent.PRE_TOOL_USE)
        assert "PreToolUse" not in load_settings().enabled_hooks

    def test_project_event_disable_goes_to_permissions(self, tmp_path: Path) -> None:
        self._settings_with_hook()
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)  # 项目权限写入要求 .illusion 已存在

        scope = set_hook_event_enabled("PreToolUse", False, cwd=str(cwd), source="project")
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_hooks["PreToolUse"] is False
        assert load_hook_registry(load_settings(), [], cwd).summary() == ""


class TestAgentToggle:
    """子代理启停：用户级/项目级映射 + 派发入口过滤。"""

    def test_disable_builtin_agent(self) -> None:
        assert get_agent_definition("explore") is not None

        scope = set_agent_enabled("explore", False)
        assert scope == "user"
        assert is_agent_enabled("explore") is False
        # 派发入口返回 None（大小写不敏感）；管理视图仍可见
        assert get_agent_definition("explore") is None
        assert get_agent_definition("EXPLORE") is None
        names = {a.name for a in get_all_agent_definitions()}
        assert "explore" in names

        set_agent_enabled("explore", True)
        assert get_agent_definition("explore") is not None
        assert is_agent_enabled("explore") is True

    def test_project_agent_disable_goes_to_permissions(self, tmp_path: Path) -> None:
        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)

        scope = set_agent_enabled("explore", False, cwd=str(cwd), source="project")
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_agents["explore"] is False
        # 该项目内派发被拦；无项目存储的目录不受影响
        assert get_agent_definition("explore", cwd=str(cwd)) is None
        assert get_agent_definition("explore") is not None


class TestMcpToggle:
    """MCP 服务器启停：settings.mcp_servers enabled 标记。"""

    def test_settings_server_disable(self) -> None:
        from illusion.mcp.types import McpStdioServerConfig

        settings = load_settings()
        settings.mcp_servers = {"weather": McpStdioServerConfig(
            type="stdio", command="echo", args=[])}
        save_settings(settings)

        scope = set_mcp_server_enabled("weather", False, scope="user")
        assert scope == "user"
        assert load_settings().mcp_servers["weather"].enabled is False
        catalog = {e["name"]: e for e in collect_mcp_catalog(load_settings())}
        assert catalog["weather"]["enabled"] is False

        set_mcp_server_enabled("weather", True, scope="user")
        assert load_settings().mcp_servers["weather"].enabled is True

    def test_project_scope_writes_enabled_map(self, tmp_path: Path) -> None:
        import json as _json

        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        # 服务器归属项目级 mcp.json（作用域由配置决定，前端提示值仅作参考）
        (cwd / ".illusion" / "mcp.json").write_text(_json.dumps({
            "mcpServers": {"weather": {"command": "echo", "args": []}},
        }), encoding="utf-8")

        scope = set_mcp_server_enabled("weather", False, cwd=str(cwd), scope="project")
        assert scope == "project"
        assert load_project_permissions(cwd).enabled_mcp_servers["weather"] is False
        catalog = {
            e["name"]: e
            for e in collect_mcp_catalog(load_settings(), [], cwd)
        }
        assert catalog["weather"]["enabled"] is False

    def test_project_enable_overrides_config_disabled_server(self, tmp_path: Path) -> None:
        """项目级服务器自身 enabled=false 时，启用写显式 true 覆盖配置标记。"""
        import json as _json

        cwd = tmp_path / "project"
        (cwd / ".illusion").mkdir(parents=True)
        (cwd / ".illusion" / "mcp.json").write_text(_json.dumps({
            "mcpServers": {"weather": {"command": "echo", "args": [], "enabled": False}},
        }), encoding="utf-8")

        def enabled_now() -> bool:
            catalog = {e["name"]: e for e in collect_mcp_catalog(load_settings(), [], str(cwd))}
            return catalog["weather"]["enabled"]

        assert enabled_now() is False
        set_mcp_server_enabled("weather", True, cwd=str(cwd), scope="project")
        assert enabled_now() is True
        assert load_project_permissions(cwd).enabled_mcp_servers["weather"] is True

        # 关→开循环仍可往返
        set_mcp_server_enabled("weather", False, cwd=str(cwd), scope="project")
        assert enabled_now() is False
        set_mcp_server_enabled("weather", True, cwd=str(cwd), scope="project")
        assert enabled_now() is True

    def test_unknown_server_raises(self) -> None:
        with pytest.raises(ModuleToggleError):
            set_mcp_server_enabled("no-such-server", False, scope="user")


class TestSetModuleEnabledRouting:
    """set_module_enabled 请求路由与参数校验。"""

    def test_missing_arguments_raise(self) -> None:
        request = SimpleNamespace(module="", setting_key="x", setting_value=True, cwd=None, scope=None)
        with pytest.raises(ModuleToggleError):
            set_module_enabled(request)
        request = SimpleNamespace(module="skill", setting_key="x", setting_value="yes", cwd=None, scope=None)
        with pytest.raises(ModuleToggleError):
            set_module_enabled(request)

    def test_unknown_module_raises(self) -> None:
        request = SimpleNamespace(module="tools", setting_key="x", setting_value=True, cwd=None, scope=None)
        with pytest.raises(ModuleToggleError):
            set_module_enabled(request)

    def test_agent_routing(self) -> None:
        request = SimpleNamespace(
            module="agent", setting_key="explore", setting_value=False, cwd=None, scope=None)
        assert set_module_enabled(request) == "user"
        assert is_agent_enabled("explore") is False
        restore = SimpleNamespace(
            module="agent", setting_key="explore", setting_value=True, cwd=None, scope=None)
        set_module_enabled(restore)
        assert is_agent_enabled("explore") is True
