"""
代理工具模块
============

本模块提供子代理派发工具。

主要组件：
    - AgentTool: 启动子代理的工具
    - AgentToolInput: 工具输入参数模型

使用示例：
    >>> from illusion.tools import AgentTool
    >>> tool = AgentTool()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import BeforeValidator, Field

from illusion.coordinator.agent_definitions import AgentIsolation
from illusion.permissions.modes import PermissionMode
from illusion.swarm.worktree import WorktreeInfo, WorktreeManager, generate_worktree_slug
from illusion.tools.base import BaseTool, ToolExecutionContext, ToolInput, ToolResult

logger = logging.getLogger(__name__)


def _permission_mode(value: object) -> PermissionMode | None:
    """使用实际权限枚举校验模式；JSON null 表示继承，字符串不得占位。"""
    return None if value is None else PermissionMode(value)


class AgentToolInput(ToolInput):
    """代理工具输入参数。

    属性：
        description: 任务的简短描述（3-5 个词）
        prompt: 代理要执行的完整任务
        subagent_type: 代理类型（如 'general-purpose', 'explore', 'verification'）
        model: 可选的模型覆盖
        run_in_background: 是否在后台运行
        name: 代理名称，用于通过 SendMessage 寻址
        mode: 权限模式覆盖
        isolation: 隔离模式（'worktree'）
        cwd: 工作目录覆盖
    """

    description: str = Field(description="A short (3-5 word) description of the task")
    prompt: str = Field(description="The task for the agent to perform")
    subagent_type: str | None = Field(
        default=None,
        description="The type of specialized agent to use for this task",
    )
    model: str | None = Field(
        default=None,
        description='Configured model reference env_N.model_M, or inherit. Omit or use JSON null to inherit; "null" is not a model reference.',
    )
    run_in_background: bool = Field(
        default=False,
        description="Set to true to run this agent in the background",
    )
    name: str | None = Field(
        default=None,
        description="Name for the spawned agent. Makes it addressable via SendMessage",
    )
    mode: Annotated[PermissionMode | None, BeforeValidator(_permission_mode)] = Field(
        default=None,
        description="Permission mode for the agent (default/plan/full_auto/yolo); omit or use JSON null to inherit",
    )
    isolation: AgentIsolation | None = Field(
        default=None,
        description='Use "worktree" for an isolated Git worktree. Omit or use JSON null for the definition default; the string "null" is invalid. Outputs are preserved.',
    )
    cwd: str | None = Field(
        default=None,
        description="Existing working directory, absolute or relative to the current tool context. Omit or use JSON null to inherit.",
    )


@dataclass
class _WorktreeOwnership:
    """派发期间持有隔离资源；成功交接后由后台执行体或任务管理器收尾。"""

    info: WorktreeInfo | None = None
    manager: WorktreeManager | None = None
    transferred: bool = False
    _cleanup: asyncio.Task[str] | None = field(default=None, init=False)

    async def finish(self) -> str:
        """启动且只启动一次收尾；等待者取消不取消实际资源清理。"""
        if self.info is None or self.manager is None:
            return ""
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self.manager.finish_worktree(self.info))
        return await asyncio.shield(self._cleanup)


def _parent_cancel_requested() -> bool:
    """当前任务是否已收到取消请求（Python 3.10 无 cancelling() 时退化为 False）。

    用于区分"父轮次被取消"与"子 agent 被外部停止"：前者必须继续传播，
    后者应转为 error 工具结果让父轮次继续运行。
    """
    current = asyncio.current_task()
    cancelling = getattr(current, "cancelling", None)
    return bool(cancelling and cancelling())


class AgentTool(BaseTool[AgentToolInput]):
    """启动子代理处理复杂、多步骤任务。

    用于启动专门的代理来自动处理复杂任务。每个代理类型都有特定的能力和工具。
    agent 列表通过 ``description`` 属性动态生成，每次访问都从
    ``get_all_agent_definitions()`` 读取最新定义，确保自定义 agent
    无需重启即可被 LLM 感知。
    """

    name = "agent"

    def __init__(self, cwd: str | None = None) -> None:
        # 工具注册表按工作区构建，描述需按该工作区解析启用映射
        # （项目级 enabled_agents 只对所属目录生效）
        self._cwd = cwd

    @property
    def description(self) -> str:  # type: ignore[override]
        """动态生成工具描述，包含当前所有可用 agent 类型。"""
        from illusion.coordinator.agent_definitions import (
            get_agent_enabled_preferences,
            get_all_agent_definitions,
            is_agent_enabled,
        )

        preferences = get_agent_enabled_preferences(self._cwd)
        lines = [
            "Launch a new agent to handle complex, multi-step tasks autonomously.",
            "",
            "The Agent tool launches specialized agents that autonomously handle complex tasks. Each agent type has specific capabilities and tools available to it.",
            "",
            "Available agent types and the tools they have access to:",
        ]
        for agent_def in get_all_agent_definitions(cwd=self._cwd):
            if not is_agent_enabled(agent_def.name, preferences=preferences):
                continue
            tools_field = agent_def.tools
            if tools_field is None or tools_field == ["*"]:
                tools_desc = "All tools available"
            else:
                tools_desc = f"Tools: {', '.join(tools_field)}"
            desc = (agent_def.description or "").split("\n", 1)[0]
            lines.append(f"- {agent_def.name}: {desc} ({tools_desc}).")
        lines.extend([
            "",
            "When using the Agent tool, specify a subagent_type parameter to select which agent type to use. If omitted, the general-purpose agent is used.",
            "",
            "When NOT to use the Agent tool:",
            "- If you want to read a specific file path, use the Read tool or the Glob tool instead",
            "- If you are searching for a specific class definition, use the Glob tool instead",
            "- If you are searching for code within a specific file or set of 2-3 files, use the Read tool instead",
            "",
            "Usage notes:",
            "- Always include a short description (3-5 words) summarizing what the agent will do",
            "- Launch multiple agents concurrently whenever possible, to maximize performance; to do that, use a single message with multiple tool uses",
            "- When the agent is done, it will return a single message back to you. The result returned by the agent is not visible to the user. To show the user the result, you should send a text message back to the user with a concise summary of the result.",
            "- You can optionally run agents in the background using the run_in_background parameter. When an agent runs in the background, you will be automatically notified when it completes — do NOT sleep, poll, or proactively check on its progress. Continue with other work or respond to the user instead.",
            "- **Foreground vs background**: Use foreground (default) when you need the agent's results before you can proceed. Use background when you have genuinely independent work to do in parallel.",
            "- Use SendMessage with the agent ID or exact name to queue a follow-up or resume a completed agent. Follow-ups run in the background with the agent's conversation history preserved for this parent runtime; results arrive as task notifications. Duplicate names require an ID.",
            "- The agent's outputs should generally be trusted",
            "- Clearly tell the agent whether you expect it to write code or just to do research (search, file reads, web fetches, etc.), since it is not aware of the user's intent",
            "- If the user specifies that they want you to run agents \"in parallel\", you MUST send a single message with multiple Agent tool use content blocks.",
            "- Use `isolation=\"worktree\"` to run the agent in an isolated git worktree directory. This prevents the agent from affecting the main workspace. Only clean worktrees with their original HEAD are automatically removed. Changed files and commits are preserved, with the path and branch reported in the result.",
            "",
            "## Writing the prompt",
            "",
            "When spawning a fresh agent (with a `subagent_type`), it starts with zero context. Brief the agent like a smart colleague who just walked into the room — it hasn't seen this conversation, doesn't know what you've tried, doesn't understand why this task matters.",
            "- Explain what you're trying to accomplish and why.",
            "- Describe what you've already learned or ruled out.",
            "- Give enough context about the surrounding problem that the agent can make judgment calls rather than just following a narrow instruction.",
            "- If you need a short response, say so (\"report in under 200 words\").",
            "- Lookups: hand over the exact command. Investigations: hand over the question — prescribed steps become dead weight when the premise is wrong.",
            "",
            "Terse command-style prompts produce shallow, generic work.",
            "",
            "**Never delegate understanding.** Don't write \"based on your findings, fix the bug\" or \"based on the research, implement it.\" Those phrases push synthesis onto the agent instead of doing it yourself. Write prompts that prove you understood: include file paths, line numbers, what specifically to change.",
        ])
        return "\n".join(lines)

    input_model = AgentToolInput

    async def execute(self, arguments: AgentToolInput, context: ToolExecutionContext) -> ToolResult:
        """保护派发前后所有失败窗口，清理尚未成功交接的隔离资源。"""
        ownership = _WorktreeOwnership()
        note = ""
        try:
            try:
                result = await self._dispatch(arguments, context, ownership)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
                result = ToolResult(output=f"Agent execution failed: {exc}", is_error=True)
        finally:
            if not ownership.transferred:
                note = await ownership.finish()
        if note and note not in result.output:
            return ToolResult(output=f"{result.output}\n\n{note}", is_error=result.is_error, metadata=result.metadata)
        return result

    async def _dispatch(
        self, arguments: AgentToolInput, context: ToolExecutionContext, ownership: _WorktreeOwnership,
    ) -> ToolResult:
        """校验参数后构建派发配置并选择执行路径。

        有父引擎时登记到会话管理器：前台同步等待本轮结果，后台立即返回
        并经 task-notification 自动通知；无父引擎时回退子进程执行。

        Args:
            arguments: 工具输入参数。
            context: 工具执行上下文。
            ownership: 本次创建的隔离资源和收尾责任。

        Returns:
            ToolResult: 执行结果或启动回执（附 agent_id 元数据）。
        """
        # 延迟导入以避免循环依赖
        from illusion.coordinator.agent_definitions import (
            get_agent_definition,
            get_agent_enabled_preferences,
            get_all_agent_definitions,
            is_agent_enabled,
        )
        from illusion.swarm.agent_executor import (
            AgentSpawnConfig,
            run_agent_subprocess,
        )

        # 所有显式参数在创建隔离目录或后台任务前校验，避免失败后留下资源。
        cwd_path = Path(arguments.cwd).expanduser() if arguments.cwd is not None else context.cwd
        cwd_path = (cwd_path if cwd_path.is_absolute() else context.cwd / cwd_path).resolve()
        if not await asyncio.to_thread(cwd_path.is_dir):
            return ToolResult(output=f"Agent working directory not found: {cwd_path}", is_error=True)
        if arguments.model is not None:
            from illusion.config.settings import load_settings
            settings = await asyncio.to_thread(load_settings)
            try:
                settings.validate_agent_model_spec(arguments.model)
            except ValueError as exc:
                return ToolResult(output=str(exc), is_error=True)
        cwd = str(cwd_path)

        # 解析代理定义
        agent_def = None
        if arguments.subagent_type:
            agent_def = get_agent_definition(arguments.subagent_type, cwd=cwd)
            if agent_def is None:
                preferences = get_agent_enabled_preferences(cwd)
                available = [
                    a.name for a in get_all_agent_definitions(cwd=cwd)
                    if is_agent_enabled(a.name, preferences=preferences)
                ]
                return ToolResult(
                    output=f"Agent type '{arguments.subagent_type}' not found. Available agents: {', '.join(available)}",
                    is_error=True,
                )
        else:
            # subagent_type 省略时，默认使用 general-purpose 代理定义
            agent_def = get_agent_definition("general-purpose", cwd=cwd)

        parent_registry = context.metadata.get("tool_registry")
        if parent_registry is None:
            return ToolResult(output="Tool registry not available in execution context", is_error=True)
        if agent_def is None:
            return ToolResult(output="The default general-purpose agent is unavailable or disabled.", is_error=True)
        from illusion.permissions.checker import PermissionChecker
        parent_checker = context.metadata.get("permission_checker")
        if parent_checker is None:
            engine = context.metadata.get("query_engine")
            parent_checker = getattr(engine, "_permission_checker", None)
        parent_mode = parent_checker.effective_mode if isinstance(parent_checker, PermissionChecker) else None
        requested_mode = arguments.mode
        if requested_mode is None and agent_def.permission_mode is not None:
            try:
                requested_mode = PermissionMode(agent_def.permission_mode)
            except ValueError:
                return ToolResult(output=f"Invalid agent definition permission mode: {agent_def.permission_mode}", is_error=True)
        if parent_mode == PermissionMode.PLAN and requested_mode not in (None, PermissionMode.PLAN):
            return ToolResult(output="An agent cannot leave the parent's plan permission mode.", is_error=True)
        worktree_manager = None
        worktree_info = None
        isolation = arguments.isolation if arguments.isolation is not None else agent_def.isolation
        if isolation not in (None, "worktree"):
            return ToolResult(output=f"Unsupported agent isolation mode: {isolation}", is_error=True)

        if isolation == "worktree":
            worktree_manager = WorktreeManager()
            slug = generate_worktree_slug(arguments.name or arguments.subagent_type or "agent")

            try:
                # 所有者标记为 agent:<slug>，与子代理任务的生命周期绑定。
                worktree_info = await worktree_manager.create_worktree(
                    repo_path=Path(cwd),
                    slug=slug,
                    agent_id=slug,
                    owner_id=f"agent:{slug}",
                )
                ownership.info = worktree_info
                ownership.manager = worktree_manager
                cwd = str(worktree_info.path)
                logger.info(
                    "[AgentTool] Created worktree for agent at: %s", worktree_info.path
                )
            except (OSError, RuntimeError, ValueError) as exc:
                return ToolResult(
                    output=f"Failed to create isolated worktree: {exc}",
                    is_error=True,
                )

        # 构建生成配置
        config = AgentSpawnConfig(
            name=arguments.name or arguments.subagent_type or "agent",
            prompt=arguments.prompt,
            cwd=cwd,
            agent_definition=agent_def,
            model=arguments.model,
            permission_mode=requested_mode.value if requested_mode is not None else None,
            parent_session_id=str(context.metadata.get("session_id") or ""),
            worktree=worktree_info.to_dict() if worktree_info is not None else None,
            permissions=parent_checker.agent_policy() if isinstance(parent_checker, PermissionChecker) else None,
        )

        query_engine = context.metadata.get("query_engine")
        if query_engine is None:
            # 无父引擎（如命令行直连）：回退子进程，不具备进程内续聊能力。
            result = await run_agent_subprocess(config)
            if not result.success:
                return ToolResult(output=result.error or "Failed to spawn agent", is_error=True)
            ownership.transferred = True
            return ToolResult(output=f"Agent '{config.name}' launched as subprocess (agent_id={result.agent_id}).")

        # 进程内路径：会话由父引擎持有，执行结束后仍可按名称/ID 续聊。
        sessions = query_engine.agent_sessions
        source_tool_id = context.metadata.get("tool_use_id")
        session = sessions.create(config, arguments.description, config.parent_session_id,
                                  worktree_info, str(source_tool_id) if source_tool_id else None)
        # 前后台都接收进度：后台 agent 的思考、工具与命令输出同样进入
        # 右栏实时过程；终端仍按原有进度消息渲染。
        execution, outcome = sessions.start(session, arguments.prompt, background=arguments.run_in_background,
                                            on_progress=context.on_progress)
        ownership.transferred = True
        agent_id = session.record.id
        identity = f"Agent '{config.name}' (agent_id={agent_id})"
        if arguments.run_in_background:
            return ToolResult(
                output=f"{identity} launched in background (task_id={agent_id}).\n"
                       "You will be automatically notified when it completes — do NOT sleep, poll, "
                       "or call task_output to check its progress. Continue with other work or respond to the user instead.",
                metadata={"agent_id": agent_id, "background_launch": True},
            )
        # 前台等待本轮结束；结果文本已含保留工作树说明（如有）。
        try:
            await execution
        except asyncio.CancelledError:
            # 父轮次自身被取消必须继续传播；子 agent 被 task_stop/会话关闭
            # 停止时转为 error 工具结果，父轮次继续运行。
            if _parent_cancel_requested():
                raise
            # 让完成回调登记 settlement，等待终态与资源收尾落定。
            for _ in range(5):
                if session.settlement is not None:
                    break
                await asyncio.sleep(0)
            if session.settlement is not None:
                await asyncio.shield(session.settlement)
            from illusion.tasks.types import task_status_text

            return ToolResult(
                output=f"{identity}\n\n{task_status_text(session.record)}",
                is_error=True,
                metadata={"agent_id": agent_id, "status": session.record.status,
                          "termination_reason": session.record.termination_reason},
            )
        result = outcome.result()
        output = result.result_text if result.success else result.error or "Agent execution failed"
        return ToolResult(output=f"{identity}\n\n{output or ''}", is_error=not result.success,
                          metadata={"agent_id": agent_id})
