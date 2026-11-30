"""
扩展模块启停服务
================

设置面板七大扩展模块（plugin/skill/agent/hook/command/rule/mcp）的
启用/禁用持久化，供 Web 端 ``web_module_toggle`` 请求调用。

存储口径统一为 ``enabled_*`` 映射（``{"名称": false}`` 表示禁用，
``"*"`` 表示其余资源的默认启用状态），与加载器的解析逻辑一一对应：
    - 用户级：settings.json 的 ``enabled_skills`` / ``enabled_agents`` /
      ``enabled_hooks``（覆盖内置、用户级与用户级插件资源）；
    - 项目级：``<cwd>/.illusion/permissions.json`` 的 ``enabled_skills`` /
      ``enabled_rules`` / ``enabled_hooks`` / ``enabled_mcp_servers`` /
      ``enabled_agents`` / ``enabled_plugins``（项目级资源与项目级插件资源）；
    - MCP 用户级服务器：配置对象自身的 ``enabled`` 标记
      （settings.mcp_servers 或用户级 mcp.json）；
    - 插件命名空间 MCP 服务器：随父插件的启停开关统一管理。

写入原则（避免跨层级污染）：
    1. 禁用只写资源**所属层级**：项目级资源 / 项目级插件资源写项目
       文件，其余写用户 settings.json；
    2. 启用只清除**真正生效的禁用声明**：逐层检查 ``needs_override``，
       仅当该层当前解析为禁用时才写入显式 ``true``；没有禁用声明的
       层完全不触碰（不会凭空产生 ``true`` 条目）。
"""

from __future__ import annotations

import logging
from typing import Any

from illusion.config.enabled import WILDCARD, needs_override, remove_entry, set_entry
from illusion.config.settings import load_settings, save_settings
from illusion.permissions.loader import load_project_permissions, set_project_enabled_entry

logger = logging.getLogger(__name__)


class ModuleToggleError(ValueError):
    """模块启停校验/写入失败（Web 层转错误事件返回给前端）。"""


def _set_user_entry(field: str, name: str, enabled: bool) -> bool:
    """合并写 settings.json 的一个用户级 enabled_* 映射，返回是否变更。"""
    settings = load_settings()
    mapping = dict(getattr(settings, field, None) or {})
    if not set_entry(mapping, name, enabled):
        return False
    save_settings(settings.model_copy(update={field: mapping}))
    return True


def _clear_disabled(mapping: dict[str, Any], name: str) -> bool:
    """在映射内清除针对 name 的禁用声明。

    - 该层未禁用它 → 不写（返回 False）；
    - 精确名禁用且无通配关闭 → 直接移除条目（关闭→开启往返回到干净文件）；
    - 仅由 ``"*": false`` 覆盖 → 写显式 ``true``（保留通配语义）。
    """
    if not needs_override(mapping, name):
        return False
    if mapping.get(WILDCARD) is False:
        set_entry(mapping, name, True)
    else:
        remove_entry(mapping, name)
    return True


def _enable_user(field: str, name: str) -> bool:
    """启用时按需清除用户级禁用声明（无声明则不写），返回是否写入。"""
    settings = load_settings()
    mapping = dict(getattr(settings, field, None) or {})
    if not _clear_disabled(mapping, name):
        return False
    save_settings(settings.model_copy(update={field: mapping}))
    return True


def _enable_project(cwd: str | None, key: str, name: str) -> bool:
    """启用时按需清除项目级禁用声明（无声明则不写），返回是否写入。"""
    if not cwd:
        return False
    prefs = dict(getattr(load_project_permissions(cwd), key, None) or {})
    if not needs_override(prefs, name):
        return False
    if prefs.get(WILDCARD) is False:
        set_project_enabled_entry(cwd, key, name, True)
    else:
        # 移除该条目的显式声明（写 true 亦可，但保留干净文件更直观）
        from illusion.permissions.loader import remove_project_enabled_entry

        remove_project_enabled_entry(cwd, key, name)
    return True


def _enable_layered(field: str, key: str, name: str, cwd: str | None) -> str:
    """分层启用：只清除真正生效的禁用声明，返回最后写入的作用域。

    项目级声明优先于用户级，因此先清项目层、再清用户层；两层都无
    禁用声明时不产生任何写入。
    """
    wrote_project = _enable_project(cwd, key, name)
    wrote_user = _enable_user(field, name)
    if wrote_project:
        return "project"
    if wrote_user:
        return "user"
    return "user"


def set_skill_enabled(
    name: str, enabled: bool, *, cwd: str | None = None, source: str | None = None,
) -> str:
    """技能/命令（含插件命名空间资源）启停，返回写入的存储作用域。

    ``source`` 为资源来源（builtin / user / project / plugin）；插件资源
    由后端下发其安装作用域（user / project），用于区分用户级与项目级
    插件。禁用只写所属层级，启用只清除真正生效的禁用声明。
    """
    if enabled:
        return _enable_layered("enabled_skills", "enabled_skills", name, cwd)
    # 项目级资源（含项目级插件资源）只写项目层；其余写用户级 settings.json
    if source == "project" and cwd:
        set_project_enabled_entry(cwd, "enabled_skills", name, False)
        return "project"
    _set_user_entry("enabled_skills", name, False)
    return "user"


def set_rule_enabled(name: str, enabled: bool, cwd: str) -> str:
    """项目规则启停（规则仅存在于项目级），返回写入的存储作用域。"""
    if not cwd or not str(cwd).strip():
        # 空目录会让权限文件解析回退到进程当前目录（误写），显式拒绝
        raise ModuleToggleError("规则启停需要指定工作区目录")
    if enabled:
        _enable_project(cwd, "enabled_rules", name)
    else:
        set_project_enabled_entry(cwd, "enabled_rules", name, False)
    return "project"


def set_hook_event_enabled(
    event: str, enabled: bool, *, cwd: str | None = None, source: str | None = None,
) -> str:
    """钩子事件启停（事件级粒度），返回写入的存储作用域。

    项目级来源的声明写项目级 ``enabled_hooks``；settings.hooks / 用户级
    本地声明 / 插件声明写 ``settings.enabled_hooks``（插件 hook 条目由
    后端下发其安装作用域以区分项目级插件）。
    """
    if enabled:
        return _enable_layered("enabled_hooks", "enabled_hooks", event, cwd)
    if source == "project" and cwd:
        set_project_enabled_entry(cwd, "enabled_hooks", event, False)
        return "project"
    _set_user_entry("enabled_hooks", event, False)
    return "user"


def set_agent_enabled(
    name: str, enabled: bool, *, cwd: str | None = None, source: str | None = None,
) -> str:
    """子代理启停，返回写入的存储作用域。

    项目级来源的代理写项目级 ``enabled_agents``；内置/用户级/插件代理写
    用户级 ``settings.enabled_agents``。启用只清除真正生效的禁用声明。
    """
    if enabled:
        return _enable_layered("enabled_agents", "enabled_agents", name, cwd)
    if source == "project" and cwd:
        set_project_enabled_entry(cwd, "enabled_agents", name, False)
        return "project"
    _set_user_entry("enabled_agents", name, False)
    return "user"


def set_mcp_server_enabled(
    name: str, enabled: bool, *, cwd: str | None = None, scope: str | None = None,
) -> str:
    """MCP 服务器启停，返回实际写入的存储作用域。

    作用域判定：显式 scope 优先；缺省时按配置清单解析（settings.mcp_servers
    → 用户 mcp.json → 项目 mcp.json → 插件命名空间）。
    """
    from illusion.mcp.config import collect_mcp_catalog, set_user_mcp_file_server_enabled

    def actual_scope() -> str | None:
        catalog = {
            entry["name"]: entry
            for entry in collect_mcp_catalog(load_settings(), plugins=[], cwd=cwd)
        }
        found = catalog.get(name, {}).get("scope")
        # 插件命名空间服务器未随本函数加载（需插件清单），先按名称前缀识别
        if found is None and ":" in name:
            found = "plugin"
        return found

    # 前端传回的 scope 只是提示：快照过期/旧前端可能携带错误层级，
    # 以服务器实际配置来源为准，避免误路由到错误文件（报「未找到」）
    resolved = actual_scope()
    if scope is None or (resolved is not None and scope in ("user", "project") and resolved != scope):
        scope = resolved or scope

    if scope == "plugin":
        parent = name.split(":", 1)[0]
        if not parent:
            raise ModuleToggleError(f"无法识别 MCP 服务器所属插件: {name}")
        if not cwd:
            # 插件启停需要发现工作区内的安装（项目级插件按目录隔离）
            raise ModuleToggleError("插件 MCP 服务器启停需要指定工作区目录")
        from illusion.plugins.loader import set_plugin_enabled

        return set_plugin_enabled(parent, enabled, cwd)
    if scope == "project" and cwd:
        # 项目级服务器必须真实存在于该目录的 MCP 配置中：对未知/过期名称
        # 直接报错，避免把垃圾条目写进 permissions.json
        catalog = {
            entry["name"]: entry
            for entry in collect_mcp_catalog(load_settings(), plugins=[], cwd=cwd)
        }
        if name not in catalog:
            raise ModuleToggleError(f"未找到 MCP 服务器配置: {name}")
        if enabled:
            # 先清除项目级禁用声明（与其它模块一致）；清除后若服务器自身
            # 配置仍为 enabled=false（映射已无声明可清），写显式 true 启用
            _enable_project(cwd, "enabled_mcp_servers", name)
            refreshed = {
                entry["name"]: entry
                for entry in collect_mcp_catalog(load_settings(), plugins=[], cwd=cwd)
            }
            entry = refreshed.get(name)
            if entry is not None and entry["enabled"] is False:
                set_project_enabled_entry(cwd, "enabled_mcp_servers", name, True)
        else:
            set_project_enabled_entry(cwd, "enabled_mcp_servers", name, False)
        return "project"

    # 用户级：settings.mcp_servers 优先，其次用户级 mcp.json 文件
    settings = load_settings()
    cfg = settings.mcp_servers.get(name)
    if cfg is not None:
        settings = settings.model_copy(update={
            "mcp_servers": {
                **settings.mcp_servers,
                name: cfg.model_copy(update={"enabled": enabled}),
            }
        })
        save_settings(settings)
        return "user"
    if set_user_mcp_file_server_enabled(name, enabled):
        return "user"
    raise ModuleToggleError(f"未找到 MCP 服务器配置: {name}")


def set_module_enabled(request: Any) -> str:
    """按模块类型路由启停请求（web_module_toggle 的统一入口）。

    Args:
        request: FrontendRequest（module/setting_key/setting_value/cwd/scope）

    Returns:
        str: 实际写入的存储作用域（"user" | "project"）

    Raises:
        ModuleToggleError: 模块类型不支持或参数非法
    """
    module = (request.module or "").strip()
    name = (request.setting_key or "").strip()
    enabled = request.setting_value
    cwd = request.cwd
    source = request.scope
    if not module or not name or not isinstance(enabled, bool):
        raise ModuleToggleError("模块启停需要模块类型、资源名和布尔启用状态")

    if module in ("skill", "command"):
        return set_skill_enabled(name, enabled, cwd=cwd, source=source)
    if module == "rule":
        if not cwd:
            raise ModuleToggleError("规则启停需要指定工作区目录")
        return set_rule_enabled(name, enabled, cwd)
    if module == "hook":
        return set_hook_event_enabled(name, enabled, cwd=cwd, source=source)
    if module == "agent":
        return set_agent_enabled(name, enabled, cwd=cwd, source=source)
    if module == "mcp":
        return set_mcp_server_enabled(name, enabled, cwd=cwd, scope=source)
    raise ModuleToggleError(f"不支持的模块类型: {module}")


__all__ = [
    "ModuleToggleError",
    "set_agent_enabled",
    "set_hook_event_enabled",
    "set_mcp_server_enabled",
    "set_module_enabled",
    "set_rule_enabled",
    "set_skill_enabled",
]
