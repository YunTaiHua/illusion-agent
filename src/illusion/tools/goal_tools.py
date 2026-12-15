"""Goal 模型工具。

模型侧只有一个只读工具 get_goal：读取当前会话目标与状态。
目标的创建、暂停、恢复、编辑、清除由用户命令与 UI 操作完成。

主要组件：
    - GetGoalTool: 读取当前会话 goal
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from illusion.goal.service import GoalService
from illusion.tools.base import BaseTool, ToolExecutionContext, ToolResult


def _goal_service(context: ToolExecutionContext) -> GoalService | None:
    service = context.metadata.get("goal_service")
    return service if isinstance(service, GoalService) else None


class GetGoalToolInput(BaseModel):
    """get_goal 输入（无参数）。"""


class GetGoalTool(BaseTool[GetGoalToolInput]):
    """读取当前会话 goal。"""

    name = "get_goal"
    description = (
        "Read the active session goal. Use this when you need the objective, status, "
        "token usage, or continuation count. Goals are user-controlled and read-only "
        "for you; do not attempt to create or modify them."
    )
    input_model = GetGoalToolInput

    def is_read_only(self, arguments: GetGoalToolInput) -> bool:
        del arguments
        return True

    async def execute(self, arguments: GetGoalToolInput, context: ToolExecutionContext) -> ToolResult:
        del arguments
        service = _goal_service(context)
        if service is None:
            return ToolResult(output="Goal tools are not available in this context.", is_error=True)
        return ToolResult(
            output=json.dumps({"goal": service.to_payload()}, ensure_ascii=False)
        )


def apply_goal_toggle(engine: Any, registry: Any, service: GoalService | None, enabled: bool) -> None:
    """启用/禁用 goal 功能：注册或注销 get_goal 工具并同步引擎元数据。"""
    tool = GetGoalTool()
    if enabled and service is not None:
        engine._goal_service = service
        engine._tool_metadata["goal_service"] = service
        if tool.name not in {t.name for t in registry.list_tools()}:
            registry.register(tool)
    else:
        engine._goal_service = None
        engine._tool_metadata.pop("goal_service", None)
        registry.unregister(tool.name)
