"""
发送消息工具
============

本模块提供向当前父会话的子代理发送追问、以及恢复已完成代理历史的功能。

主要组件：
    - SendMessageToolInput: 发送消息参数
    - SendMessageTool: 按精确名称或稳定 ID 寻址并发送消息

寻址约定：
    - 仅在发起 agent 的父会话内匹配，禁止跨会话投递
    - 名称出现歧义时返回候选 ID，要求改用精确 ID
    - 进程内历史随父运行时关闭而释放，不跨程序重启

使用示例：
    >>> from illusion.tools import SendMessageTool
    >>> tool = SendMessageTool()
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from illusion.tools.base import BaseTool, ToolExecutionContext, ToolResult
from illusion.utils.aioqueue import QueueShutDown


class SendMessageToolInput(BaseModel):
    """发送消息参数。

    Attributes:
        to: 目标代理的精确名称或稳定 ID（歧义名称会被拒绝并附候选 ID）
        message: 追问内容
    """

    to: str = Field(description="Exact agent name or ID to send the message to")
    message: str = Field(description="Message content to send")


class SendMessageTool(BaseTool[SendMessageToolInput]):
    """向运行中或已完成的子代理发送消息。

    运行中的 agent 追问进入待处理队列，在当前完整执行轮结束后串行处理；
    已完成的 agent 恢复对话历史后在后台启动新一轮，结果经 task-notification
    自动回传。failed/killed 的 agent 不允许静默复活，需重新用 Agent 派发。
    """

    name = "send_message"
    description = """Send a message to an agent in the current parent session.

- Use the exact agent name or ID returned by Agent; duplicate names require an ID.
- Running agents queue follow-ups for their next complete query round; messages are not silently discarded at completion.
- Completed agents resume with their conversation history preserved. Follow-ups run in the background and results arrive automatically as task notifications.
- In-process history is retained for this parent runtime, not across program restarts. Failed/stopped agents must be started again with Agent.

Usage: SendMessage({ to: "researcher", message: "..." })
"""
    input_model = SendMessageToolInput

    async def execute(self, arguments: SendMessageToolInput, context: ToolExecutionContext) -> ToolResult:
        """投递追问。

        匹配优先级：父引擎的进程内会话 → 同父会话的子进程/teammate 任务
        （含已完成可恢复的）→ 活跃代理注册表。父会话不活跃或目标缺失时
        报错，绝不跨会话投递；子进程续聊会刷新权限快照且不允许借旧派发
        覆盖逃出父计划模式。

        Args:
            arguments: 工具输入参数。
            context: 工具执行上下文。

        Returns:
            ToolResult: 投递回执；目标缺失、被停止或投递失败时为错误结果。
        """
        from illusion.swarm.agent_executor import TeammateMessage, list_active_agents
        from illusion.tasks.manager import get_task_manager

        target = arguments.to
        owner = str(context.metadata.get("session_id") or "")
        engine = context.metadata.get("query_engine")
        if engine is not None and engine.session_id and engine.session_id != owner:
            return ToolResult(output="The owning session is not active; switch back before sending a message.", is_error=True)
        sessions = engine.agent_sessions.matching(owner, target) if engine is not None else []
        manager = get_task_manager()
        tasks = [task for task in manager.list_tasks()
                 if task.type in {"local_agent", "remote_agent", "in_process_teammate"}
                 and task.metadata.get("owner_session_id", "") == owner
                 and target in (task.id, task.metadata.get("agent_id"),
                                task.metadata.get("agent_name"), task.description)]
        active = [agent for agent in list_active_agents()
                  if agent.parent_session_id == owner and target in (agent.agent_id, agent.agent_name)
                  and not any(session.record.id == agent.agent_id for session in sessions)]
        if (any(session.record.id == target for session in sessions)
                or any(target in (task.id, task.metadata.get("agent_id")) for task in tasks)
                or any(agent.agent_id == target for agent in active)):
            sessions = [session for session in sessions if session.record.id == target]
            tasks = [task for task in tasks if target in (task.id, task.metadata.get("agent_id"))]
            active = [agent for agent in active if agent.agent_id == target]
        ids = [session.record.id for session in sessions] + [task.id for task in tasks] + [agent.agent_id for agent in active]
        if len(ids) > 1:
            return ToolResult(output=f"Ambiguous agent name {target!r}. Use an exact ID: {', '.join(ids)}", is_error=True)
        try:
            if sessions and engine is not None:
                session = sessions[0]
                engine.agent_sessions.send(session, arguments.message)
                return ToolResult(
                    output=f"Queued message for agent '{target}' (task_id={session.record.id}). Results will be delivered automatically.",
                    metadata=self._agent_metadata(session.record.metadata),
                )
            if tasks:
                task = tasks[0]
                if task.status in {"failed", "killed"}:
                    raise ValueError(f"Agent {task.id} cannot resume after {task.status}. Start a new agent.")
                from illusion.permissions.checker import PermissionChecker
                from illusion.permissions.modes import PermissionMode

                checker = engine._permission_checker if engine is not None else context.metadata.get("permission_checker")
                options = None
                if isinstance(checker, PermissionChecker):
                    requested = task.metadata.get("requested_permission_mode")
                    if checker.effective_mode == PermissionMode.PLAN and requested not in (None, PermissionMode.PLAN.value):
                        raise ValueError("An agent cannot leave the parent's plan permission mode")
                    options = {"permissions": checker.agent_policy().model_dump(mode="json"),
                               "permission_mode": requested or checker.effective_mode.value}
                await manager.write_to_task(task.id, arguments.message, agent_options=options)
                return ToolResult(
                    output=f"Sent message to task '{task.id}'. Results will be delivered automatically.",
                    metadata=self._agent_metadata(task.metadata),
                )
            if active:
                await active[0].message_queue.put(TeammateMessage(text=arguments.message, from_agent="coordinator"))
                return ToolResult(output=f"Sent message to agent '{target}'")
        except (ValueError, KeyError, OSError, RuntimeError, QueueShutDown) as exc:
            return ToolResult(output=f"Unable to deliver message to {target!r}: {exc}", is_error=True)
        return ToolResult(output=f"No agent or resumable task found matching {target!r} in the current parent session. Use an exact name or ID returned by Agent.", is_error=True)

    @staticmethod
    def _agent_metadata(task_metadata: dict[str, str]) -> dict[str, str]:
        """回执附带目标 agent 的身份与过程侧车定位键。

        agent_tool_use_id 是目标 agent 发起派发的工具调用 ID：前端据此在
        send_message 结果卡的摘要栏提供「查看过程」入口，打开目标子智能体
        的右栏执行详情；agent_title 与任务列表展示名同源，用作详情标签页
        标题（不能用 send_message 自身的参数摘要，否则标签页显示 to=xxx）。
        """
        metadata: dict[str, str] = {
            "agent_id": str(task_metadata.get("agent_id") or ""),
            "agent_title": str(task_metadata.get("name") or ""),
        }
        source_tool_id = str(task_metadata.get("source_tool_use_id") or "")
        if source_tool_id:
            metadata["agent_tool_use_id"] = source_tool_id
        return metadata
