"""
原生子代理工作进程模块
======================

本模块通过 JSONL 标准输入接收派发配置，复用共享运行时与代理执行器完成
子进程任务。模型与权限覆盖仅作用于本次执行，不修改用户全局配置。

主要组件：
    - WorkerRequest: 派发参数与父会话权限快照

函数说明：
    - execute_request: 恢复任务历史、执行代理并关闭运行时资源
    - main: 读取 UTF-8 请求，输出执行结果并返回退出码

生命周期约定：
    - 对话历史保存在任务专属目录，续聊重启时恢复
    - 工作树的占用与回收由父任务管理，子进程不接管父会话目录

使用方式：
    由 BackgroundTaskManager 以 ``python -m illusion.swarm.worker`` 启动，
    并通过标准输入传入一条 JSONL 请求。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from illusion.coordinator.agent_definitions import AgentDefinition, get_agent_definition
from illusion.engine.messages import ConversationMessage
from illusion.permissions.checker import AgentPermissionPolicy, PermissionChecker
from illusion.permissions.modes import PermissionMode
from illusion.services.checkpoint_store import CheckpointStore
from illusion.swarm.agent_executor import AgentSpawnConfig, run_agent_in_process
from illusion.ui.runtime import build_runtime, close_runtime


class WorkerRequest(BaseModel):
    """可信父进程派发参数；字符串 null 保留字面值，未知字段拒绝。"""

    model_config = ConfigDict(extra="forbid")
    name: str
    prompt: str
    cwd: str
    session_dir: str
    model: str | None = None
    permission_mode: PermissionMode | None = None
    permissions: AgentPermissionPolicy
    agent_definition: AgentDefinition | None = None
    system_prompt: str | None = None


async def execute_request(request: WorkerRequest) -> int:
    """构建独立运行时、恢复对话并执行代理；所有资源在退出前关闭。"""
    cwd = Path(request.cwd).resolve()
    if not cwd.is_dir():
        raise ValueError(f"Agent working directory not found: {cwd}")
    # 先验证父权限快照，再加载插件或创建 API 客户端。
    checker = PermissionChecker.from_agent_policy(request.permissions, cwd, request.permission_mode)
    requested_model = request.model if request.model and request.model.strip().lower() != "inherit" else None
    bundle = await build_runtime(cwd=str(cwd), model=requested_model, permission_mode=checker.effective_mode.value)
    messages: list[ConversationMessage] = []
    store = CheckpointStore(Path(request.session_dir), Path(request.session_dir).name)
    try:
        restored = await store.restore()
        messages.extend(restored.messages)
        definition = request.agent_definition or get_agent_definition("general-purpose", cwd=str(cwd))
        if definition is None:
            raise ValueError("The default general-purpose agent is unavailable or disabled")
        context = bundle.engine._build_query_context()
        context.permission_checker = checker
        config = AgentSpawnConfig(
            name=request.name, prompt=request.prompt, cwd=str(cwd), agent_definition=definition,
            model=request.model, permission_mode=checker.effective_mode.value,
            system_prompt=request.system_prompt,
        )
        result = await run_agent_in_process(config, context, bundle.tool_registry, conversation=messages)
        if messages:
            await store.rebuild_after_compact(messages)
        if result.result_text:
            print(result.result_text, flush=True)
        if result.error:
            print(result.error, file=sys.stderr, flush=True)
        return 0 if result.success else 1
    finally:
        try:
            await bundle.engine.aclose()
        finally:
            await close_runtime(bundle)


def main() -> int:
    """读取一个 UTF-8 JSONL 请求，错误使用非零退出码，不静默回退。"""
    try:
        line = sys.stdin.buffer.readline()
        request = WorkerRequest.model_validate(json.loads(line.decode("utf-8")))
        return asyncio.run(execute_request(request))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        logging.getLogger(__name__).debug("Agent worker initialization failed", exc_info=True)
        print(f"Agent worker failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
