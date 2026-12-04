"""
进入工作树工具
=============

本模块提供创建或重新进入受管 Git 工作树的能力，用于隔离开发环境。

主要组件：
    - EnterWorktreeTool: 创建新工作树，或按名称重新进入已保留的工作树

使用示例：
    >>> from illusion.tools import EnterWorktreeTool
    >>> tool = EnterWorktreeTool()
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from illusion.hooks import HookEvent
from illusion.swarm.worktree import (
    WorktreeManager,
    generate_worktree_slug,
    git_output,
    inside_worktree,
    release_worktree,
    session_worktree,
    validate_worktree_slug,
)
from illusion.tools.base import BaseTool, ToolExecutionContext, ToolInput, ToolResult


class EnterWorktreeToolInput(ToolInput):
    """进入工作树参数。

    属性：
        name: 工作树名称；省略时生成随机名称
    """

    name: str | None = Field(
        default=None,
        description="Worktree name (letters, digits, dots, underscores and dashes). Omit for a random name.",
    )


class EnterWorktreeTool(BaseTool[EnterWorktreeToolInput]):
    """创建或重新进入受管 Git 工作树，并把本会话的执行目录切过去。

    只接受本工具创建并保留的工作树；已有同名目录但没有所有权记录时拒绝
    接管，被其他会话占用时也拒绝进入。原始目录与会话存储不随之移动。
    """

    name = "enter_worktree"
    description = """Create an isolated Git worktree, or re-enter a preserved one, and switch this session's execution directory into it.
Use only when the user explicitly requests a worktree. Requires a Git repository with at least one commit.

- New name: creates <repo>/.illusion/worktrees/<name> on a new branch worktree-<name> based on HEAD.
- Name of a preserved managed worktree: re-enters it, takes ownership, and re-checks its branch and repository first.
- A directory without an ownership record is never touched.
- A worktree currently in use by another session is refused for that session.

The original workspace and conversation storage do not move, and other sessions are unaffected.
Use exit_worktree to return to the original directory. Work is preserved on exit; nothing is discarded automatically."""
    input_model = EnterWorktreeToolInput
    changes_directory = True

    async def execute(self, arguments: EnterWorktreeToolInput, context: ToolExecutionContext) -> ToolResult:
        """为当前会话创建或重新进入工作树。

        返回的 metadata 携带 ``new_cwd``（切过去后的执行目录）与
        ``worktree_session``（会话持有状态）；后续工具调用据此判定归属。
        """
        info = None
        try:
            if session_worktree(context.metadata) is not None:
                return ToolResult(output="Already in a worktree session. Use exit_worktree first.", is_error=True)
            if inside_worktree(context.cwd):
                return ToolResult(
                    output="Already inside a worktree. Use exit_worktree before entering another one.",
                    is_error=True,
                )
            owner = str(context.metadata.get("session_id") or "")
            if not owner:
                return ToolResult(output="A session ID is required to own a worktree.", is_error=True)
            slug = arguments.name if arguments.name is not None else generate_worktree_slug()
            validate_worktree_slug(slug)
            root = Path(await git_output(context.cwd, "rev-parse", "--show-toplevel")).resolve()
            manager = WorktreeManager(root / ".illusion" / "worktrees")
            existing = await manager.find_worktree(slug)
            if existing is not None:
                info = await manager.attach_worktree(slug, owner, original_path=context.cwd)
                raw = info.to_dict()
                if context.change_directory is not None:
                    await context.change_directory(info.path, raw, None)
                context.metadata["worktree_session"] = raw
                return ToolResult(
                    output=f"Re-entered worktree on branch {info.branch}\nPath: {info.path}",
                    metadata={"new_cwd": str(info.path), "worktree_session": raw},
                )
            if manager.path_for(slug).exists():
                return ToolResult(
                    output=f"{manager.path_for(slug)} already exists but is not managed by this tool; use a different name.",
                    is_error=True,
                )
            info = await manager.create_worktree(context.cwd, slug, owner_id=owner)
            hooks = context.metadata.get("hook_executor")
            if hooks is not None:
                await hooks.execute(
                    HookEvent.WORKTREE_CREATE,
                    {"cwd": str(context.cwd), "worktree_path": str(info.path), "name": slug},
                )
            raw = info.to_dict()
            if context.change_directory is not None:
                await context.change_directory(info.path, raw, None)
            context.metadata["worktree_session"] = raw
            return ToolResult(
                output=f"Created worktree on branch {info.branch}\nPath: {info.path}",
                metadata={"new_cwd": str(info.path), "worktree_session": raw},
            )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return ToolResult(output=str(exc), is_error=True)
        finally:
            if info is not None and "worktree_session" not in context.metadata:
                release_worktree(info.path, info.owner_id)
