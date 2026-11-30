"""
启用状态映射工具
================

统一的 ``enabled_*`` 映射语义（用户级 settings.json 与项目级
``.illusion/permissions.json`` 共用）::

    "enabled_skills": {"academic-research-skills": false}
    "enabled_hooks": {"PreToolUse": false}
    "enabled_mcp_servers": {"*": false, "weather": true}

解析规则（:func:`resolve`）：
    1. 项目级精确名（先区分大小写、再大小写不敏感）
    2. 用户级精确名
    3. 项目级通配键 ``"*"``（整体默认值）
    4. 用户级通配键 ``"*"``
    5. 缺省值（``default``，默认启用）

即"具体名称优先于通配符，具体名称冲突时项目级覆盖用户级"。写入
（:func:`set_entry`）始终落布尔值，让配置文件自解释、可读可改。
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any

# 通配键：映射中的 "*" 表示"其余全部资源"的默认启用状态
WILDCARD = "*"


def lookup(preferences: Mapping[str, Any] | None, name: str) -> bool | None:
    """在一个映射内查找名称的启用状态（含通配回退）。

    查找顺序：精确名 → 大小写不敏感同名 → ``"*"``。未命中返回 None
    （表示该映射未对此名称作任何声明，交由调用方决定缺省策略）。

    Args:
        preferences: enabled_* 映射（值按布尔解释）
        name: 资源名称（技能/命令/插件/代理/规则/钩子事件/MCP 服务器）

    Returns:
        bool | None: 声明的启用状态；未声明为 None
    """
    if not preferences:
        return None
    if name in preferences:
        return bool(preferences[name])
    wanted = name.casefold()
    for key, value in preferences.items():
        if str(key).casefold() == wanted:
            return bool(value)
    if WILDCARD in preferences:
        return bool(preferences[WILDCARD])
    return None


def resolve(
    name: str,
    *layers: Mapping[str, Any] | None,
    default: bool = True,
) -> bool:
    """按层解析启用状态：各层精确名优先，其次各层通配，最后缺省。

    ``layers`` 按优先级从高到低传入（通常为项目级、再用户级）。精确名
    始终优先于通配符——因此用户级对某个资源的显式设置不会被项目级
    的整体通配关闭吞掉；同名冲突时排在前面的层胜出。

    Args:
        name: 资源名称
        *layers: 优先级从高到低的 enabled_* 映射（可为 None）
        default: 所有层都未声明时的缺省启用状态

    Returns:
        bool: 是否启用
    """
    for layer in layers:
        if not layer:
            continue
        if name in layer:
            return bool(layer[name])
        wanted = name.casefold()
        for key, value in layer.items():
            if str(key).casefold() == wanted:
                return bool(value)
    for layer in layers:
        if layer and WILDCARD in layer:
            return bool(layer[WILDCARD])
    return default


def remove_entry(preferences: MutableMapping[str, Any], name: str) -> bool:
    """移除名称的显式声明（大小写不敏感），返回是否移除。

    供"启用"路径使用：没有通配兜底时，清掉禁用条目即恢复默认启用，
    让配置文件在关闭→开启往返后回到干净状态。
    """
    wanted = name.casefold()
    for key in list(preferences.keys()):
        if str(key).casefold() == wanted:
            del preferences[key]
            return True
    return False


def needs_override(preferences: Mapping[str, Any] | None, name: str) -> bool:
    """启用某资源时，是否需要在**该层**显式写入 ``true`` 才能生效。

    只有当该层当前解析结果为禁用（精确名 false，或仅被 ``"*": false``
    覆盖）时才需要写入；已启用或未声明时为 False——避免无意义的显式
    ``true`` 条目污染配置文件。
    """
    return lookup(preferences, name) is False


def set_entry(preferences: MutableMapping[str, Any], name: str, enabled: bool) -> bool:
    """写入一条启用声明，返回是否发生变化。

    已存在同名键（大小写不敏感）时复用原键名，避免同一资源出现两条
    大小写不同的声明。

    Args:
        preferences: 目标映射（会被原地修改）
        name: 资源名称
        enabled: 目标启用状态

    Returns:
        bool: 映射是否发生变更
    """
    wanted = name.casefold()
    for key in list(preferences.keys()):
        if str(key).casefold() == wanted:
            if bool(preferences[key]) == enabled:
                return False
            preferences[key] = enabled
            return True
    if name in preferences and bool(preferences[name]) == enabled:
        return False
    preferences[name] = enabled
    return True


__all__ = ["WILDCARD", "lookup", "needs_override", "remove_entry", "resolve", "set_entry"]
