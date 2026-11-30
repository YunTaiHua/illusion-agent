"""
项目级权限配置数据类
==================

本模块定义项目级权限配置的数据结构。

主要组件：
    - ProjectPermissions: 项目级权限配置

字段统一采用 ``enabled_*`` 映射语义（``{"名称": false}`` 表示禁用，
``"*"`` 表示其余资源的默认启用状态），与用户级 settings.json 一致。
解析规则见 :mod:`illusion.config.enabled`。

使用示例：
    >>> from illusion.permissions.schemas import ProjectPermissions
    >>> perms = ProjectPermissions(enabled_skills={"skill-a": False})
"""

from __future__ import annotations

from pydantic import BaseModel, Field, StrictBool

# 项目级 enabled_* 映射字段名白名单（设置面板启停写入的目标键）
PROJECT_ENABLED_KEYS: tuple[str, ...] = (
    "enabled_skills",
    "enabled_rules",
    "enabled_hooks",
    "enabled_plugins",
    "enabled_mcp_servers",
    "enabled_agents",
)


class ProjectPermissions(BaseModel):
    """项目级权限配置

    用于控制项目级的启用/禁用开关，配置文件位于
    ``<project>/.illusion/permissions.json``。

    Attributes:
        enabled_skills: 技能/命令启用映射，``{"名称": false}`` 禁用，``"*"`` 为其余默认
        enabled_rules: 规则启用映射
        enabled_hooks: 钩子事件启用映射（键为 HookEvent 事件名）
        enabled_plugins: 插件启用映射（对全部来源生效，项目级覆盖用户级）
        enabled_mcp_servers: MCP 服务器启用映射
        enabled_agents: 子智能体启用映射（项目级覆盖用户级）
        enabled_memory: 是否启用项目记忆功能
    """

    enabled_skills: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_rules: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_hooks: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_plugins: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_mcp_servers: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_agents: dict[str, StrictBool] = Field(default_factory=dict)
    enabled_memory: StrictBool = True
