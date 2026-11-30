"""
项目级权限配置测试
================

测试 ProjectPermissions 数据类的功能。
"""

from __future__ import annotations

from illusion.permissions.schemas import ProjectPermissions


class TestProjectPermissions:
    """ProjectPermissions 数据类测试"""

    def test_default_values(self) -> None:
        """测试默认值：启用映射为空、记忆默认启用"""
        perms = ProjectPermissions()
        assert perms.enabled_skills == {}
        assert perms.enabled_hooks == {}
        assert perms.enabled_plugins == {}
        assert perms.enabled_mcp_servers == {}
        assert perms.enabled_agents == {}
        assert perms.enabled_rules == {}
        assert perms.enabled_memory is True

    def test_custom_values(self) -> None:
        """测试自定义值（enabled_* 映射：false 表示禁用）"""
        perms = ProjectPermissions(
            enabled_skills={"skill-a": False, "skill-b": False},
            enabled_hooks={"PreToolUse": False},
            enabled_plugins={"plugin-a": False},
            enabled_mcp_servers={"server-a": False},
            enabled_agents={"explore": False},
            enabled_memory=False,
            enabled_rules={"rule-a": False, "rule-b": False},
        )
        assert perms.enabled_skills == {"skill-a": False, "skill-b": False}
        assert perms.enabled_hooks == {"PreToolUse": False}
        assert perms.enabled_plugins == {"plugin-a": False}
        assert perms.enabled_mcp_servers == {"server-a": False}
        assert perms.enabled_agents == {"explore": False}
        assert perms.enabled_memory is False
        assert perms.enabled_rules == {"rule-a": False, "rule-b": False}

    def test_wildcard(self) -> None:
        """测试通配键 "*"：其余资源默认关闭，具体名可单独启用"""
        perms = ProjectPermissions(
            enabled_skills={"*": False, "skill-a": True},
            enabled_hooks={"*": False},
            enabled_plugins={"*": False},
            enabled_mcp_servers={"*": False},
            enabled_agents={"*": False},
            enabled_rules={"*": False},
        )
        assert perms.enabled_skills == {"*": False, "skill-a": True}
        assert perms.enabled_hooks == {"*": False}
        assert perms.enabled_plugins == {"*": False}
        assert perms.enabled_mcp_servers == {"*": False}
        assert perms.enabled_agents == {"*": False}
        assert perms.enabled_rules == {"*": False}
