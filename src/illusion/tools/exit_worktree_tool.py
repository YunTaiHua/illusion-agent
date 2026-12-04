"""
退出工作树工具
=============

本模块提供离开受管 Git 工作树的能力，可选择保留或删除工作树。

主要组件：
    - ExitWorktreeTool: 将会话切回原始目录，按需保留或安全删除工作树

使用示例：
    >>> from illusion.tools import ExitWorktreeTool
    >>> tool = ExitWorktreeTool()
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from illusion.hooks import HookEvent
from illusion.swarm.worktree import WorktreeManager, session_worktree
from illusion.tools.base import BaseTool, ToolExecutionContext, ToolInput, ToolResult


class ExitWorktreeToolInput(ToolInput):
    """退出工作树参数。

    属性：
        action: keep 保留工作树与分支；remove 在校验后删除
        discard_changes: 仅 remove 有意义；为 True 才允许丢弃改动与新增提交
    """

    action: Literal["keep", "remove"] = Field(
        description='"keep" preserves the worktree and branch for a later enter_worktree; "remove" deletes them after safety checks.'
    )
    discard_changes: bool = Field(
        default=False,
        description="Only after explicit user confirmation: discard uncommitted files and new commits when removing.",
    )


class ExitWorktreeTool(BaseTool[ExitWorktreeToolInput]):
    """离开本会话进入的工作树，切回进入前的原始目录。

    ``keep`` 只释放占用并保留磁盘内容，之后可按同名重新进入；``remove``
    在确认没有未提交/未跟踪文件且 HEAD 未变时才删除目录与分支。
    """

    name = "exit_worktree"
    description = """Return from a worktree entered by this session to its exact original directory.
Call only when the user asks to leave. Outside an active worktree session this is a no-op;
manual worktrees and worktrees owned by other sessions are never touched.

- keep (default choice unless the user wants the worktree gone): restores the original directory and keeps the worktree directory, branch and changes on disk. It can be entered again later with enter_worktree using the same name.
- remove: deletes the directory and branch, but refuses when there are uncommitted or untracked files, or a HEAD that differs from the creation commit. To discard such work, obtain explicit user confirmation first and pass discard_changes=true."""
    input_model = ExitWorktreeToolInput
    changes_directory = True

    def is_read_only(self, arguments: ExitWorktreeToolInput) -> bool:
        """keep 不修改磁盘内容，按只读处理；remove 为破坏性操作。"""
        return arguments.action == "keep"

    async def execute(self, arguments: ExitWorktreeToolInput, context: ToolExecutionContext) -> ToolResult:
        """离开工作树并按 action 保留或删除。

        返回的 metadata 携带 ``new_cwd``（恢复后的原始目录）与空的
        ``worktree_session``，供查询层清理会话级工作树状态。
        """
        try:
            info = session_worktree(context.metadata)
            if info is None:
                return ToolResult(output="No active worktree session found")
            owner = str(context.metadata.get("session_id") or "")
            if info.owner_id != owner:
                return ToolResult(output="Worktree belongs to another session", is_error=True)
            if not info.original_path.is_dir():
                return ToolResult(output=f"Original directory is unavailable: {info.original_path}", is_error=True)
            manager = WorktreeManager(info.path.parent)
            await manager.verify(info)
            async def leave() -> None:
                """环境准备成功后才执行退出动作，准备失败不删除工作树。"""
                if arguments.action == "remove":
                    await manager.remove_worktree(info.slug, discard_changes=arguments.discard_changes, owner_id=owner)
                else:
                    await manager.detach_worktree(info.slug, owner)

            if arguments.action == "remove":
                hooks = context.metadata.get("hook_executor")
                if hooks is not None:
                    await hooks.execute(
                        HookEvent.WORKTREE_REMOVE,
                        {"cwd": str(info.original_path), "worktree_path": str(info.path)},
                    )
            if context.change_directory is not None:
                await context.change_directory(info.original_path, None, leave)
            else:
                await leave()
            context.metadata.pop("worktree_session", None)
            verb = "kept at" if arguments.action == "keep" else "removed:"
            return ToolResult(
                output=f"Worktree {verb} {info.path}\nReturned to: {info.original_path}",
                metadata={"new_cwd": str(info.original_path), "worktree_session": None},
            )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return ToolResult(output=str(exc), is_error=True)
