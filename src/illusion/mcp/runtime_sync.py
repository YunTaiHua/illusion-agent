"""
MCP 运行时热同步
================

按当前配置对账运行中的 MCP 管理器：断开被禁用/移除的服务器并从工具
注册表卸载其工具，对重新启用的服务器立即建连并挂载工具。

Web 设置面板与终端 ``/plugin`` 启停共用本模块，保证两端行为一致：
开关收起后当前会话立即无法调用被关闭服务器的工具；重新启用无需重建
会话即可调用。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _unregister_server_tools(registry: Any, server_name: str) -> None:
    """从工具注册表卸载指定 MCP 服务器的全部工具。"""
    from illusion.mcp.types import McpToolInfo

    for tool in list(registry.list_tools()):
        info = getattr(tool, "_tool_info", None)
        if isinstance(info, McpToolInfo) and info.server_name == server_name:
            registry.unregister(tool.name)


async def sync_mcp_runtime(bundles: list[Any]) -> None:
    """按当前配置对账 MCP 运行时（同一管理器只处理一次）。

    Args:
        bundles: 目标工作区/会话 bundle 列表（可含共享管理器的重复项）
    """
    from illusion.mcp.config import load_mcp_server_configs
    from illusion.tools.mcp_tool import McpToolAdapter

    seen: set[int] = set()
    for bundle in bundles:
        manager = getattr(bundle, "mcp_manager", None)
        if manager is None or id(manager) in seen:
            continue
        seen.add(id(manager))
        try:
            desired = load_mcp_server_configs(
                bundle.current_settings(), bundle.current_plugins(), bundle.cwd,
            )
        except Exception:
            logger.exception("重新加载 MCP 配置失败: cwd=%s", bundle.cwd)
            continue
        try:
            current = manager.server_names()
        except Exception:
            logger.exception("读取 MCP 服务器清单失败: cwd=%s", bundle.cwd)
            continue
        # 停用/移除：断开连接并卸载工具（当前会话立即不可调用）
        for server in sorted(current - set(desired)):
            try:
                await manager.disconnect_server(server)
            except Exception:
                logger.exception("断开 MCP 服务器失败: %s", server)
            _unregister_server_tools(bundle.tool_registry, server)
        # 新增/启用：建立连接并挂载工具
        for server, config in desired.items():
            if server in current:
                continue
            try:
                await manager.connect_server(server, config)
            except Exception:
                logger.exception("连接 MCP 服务器失败: %s", server)
                continue
            for info in manager.list_tools():
                if info.server_name != server:
                    continue
                try:
                    bundle.tool_registry.register(McpToolAdapter(manager, info))
                except Exception:
                    logger.exception("挂载 MCP 工具失败: %s/%s", server, info.name)


__all__ = ["sync_mcp_runtime"]
