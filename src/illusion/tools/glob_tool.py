"""
Glob 工具
=========

本模块提供基于 ripgrep ``--files`` 的快速文件名匹配工具。

设计要点：
    - 搜索路径解析与权限检查共用 SearchTarget，支持当前目录外的 root
      与绝对模式
    - 文件扫描交给 rg，Python 只读取结果的排序元数据，不遍历整棵目录树
    - 结果按修改时间倒序（新者优先）排列后再应用 limit
    - 路径不存在、权限拒绝与无匹配返回不同结果，不互相降级

主要组件：
    - GlobToolInput: 文件枚举参数
    - split_absolute_glob_pattern: 拆分绝对模式的 glob 前缀与通配部分
    - GlobTool: 枚举匹配文件的工具实现

使用示例：
    >>> from illusion.tools import GlobTool
    >>> tool = GlobTool()
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from pydantic import Field

from illusion.tools.base import BaseTool, ToolExecutionContext, ToolInput, ToolResult
from illusion.tools.search_paths import (
    SearchTarget,
    resolve_glob_target,
    search_exclusions,
    split_glob_pattern,
)
from illusion.utils.ripgrep import run_rg_checked


class GlobToolInput(ToolInput):
    """文件枚举参数。

    Attributes:
        pattern: glob 模式，相对 cwd/root 或绝对路径（可指向当前目录外）
        root: 可选搜索根目录；省略或 JSON null 时从模式推导，
            字符串 "null" 是字面目录名而非空值
        limit: 按修改时间排序后返回的最大文件数（1-5000，默认 200）
    """

    pattern: str = Field(min_length=1, description="Glob pattern, relative to cwd/root or absolute (including outside cwd)")
    root: str | None = Field(default=None, description='Optional search root, including outside cwd. Omit or use JSON null to infer it; "null" is a literal directory name.')
    limit: int = Field(default=200, ge=1, le=5000, description="Maximum files after modification-time sorting")


def split_absolute_glob_pattern(pattern: str) -> tuple[str, str]:
    """拆分绝对模式，保留 Windows drive、UNC、POSIX 根及相对通配部分。

    Args:
        pattern: 用户输入的 glob 模式。

    Returns:
        tuple: (模式前缀, 相对通配部分)。
    """
    return split_glob_pattern(pattern)


def _sorted_matches(stdout: str, target: SearchTarget, limit: int) -> list[str]:
    """按修改时间倒序及稳定路径次序排序 rg 结果，然后应用 limit。

    Args:
        stdout: rg ``--files --null`` 的输出（NUL 分隔的路径列表）。
        target: 已解析的搜索目标（提供 cwd 与展示规则）。
        limit: 返回的最大条数。

    Returns:
        list[str]: 展示路径列表；rg 枚举后已被删除的文件会被跳过。
    """
    matches = []
    for name in stdout.split("\0"):
        if not name:
            continue
        path = Path(name)
        absolute = path if path.is_absolute() else target.cwd / path
        try:
            timestamp = absolute.stat().st_mtime_ns
        except FileNotFoundError:
            continue  # rg 枚举后文件被删除，不返回失效条目。
        matches.append((timestamp, str(absolute), target.display(absolute)))
    matches.sort(key=lambda item: (-item[0], item[1]))
    return [display for _, _, display in matches[:limit]]


class GlobTool(BaseTool[GlobToolInput]):
    """在明确的搜索范围内枚举文件，不把路径错误降级成无匹配。

    使用说明：
        - 基于 ripgrep 的快速文件名匹配，适合按名称/模式找文件
        - 支持相对模式（如 ``**/*.js``）与当前平台风格的绝对模式
        - root 可指向当前工作目录之外（受权限检查约束）
        - 结果按修改时间倒序排列后再应用 limit；内容搜索请用 Grep
    """

    name = "glob"
    description = """- Fast file pattern matching using ripgrep
- Supports relative patterns like "**/*.js" and absolute patterns on the current platform
- root may point outside the current working directory; paths are subject to permissions
- Returns matching file paths sorted by modification time (newest first), then applies limit
- Omit optional values or use JSON null; the string "null" is not an empty value
- Use for file-name searches; use Grep for content searches"""
    input_model = GlobToolInput

    def permission_path(self, arguments: GlobToolInput, cwd: Path) -> Path:
        """返回与枚举执行一致的真实搜索根，供执行前鉴权。

        Args:
            arguments: 工具输入参数。
            cwd: 当前工作目录。

        Returns:
            Path: 解析后的搜索根目录。
        """
        return resolve_glob_target(cwd, arguments.pattern, arguments.root).path

    def is_read_only(self, arguments: GlobToolInput) -> bool:
        """文件枚举不修改文件系统。

        Args:
            arguments: 工具输入参数。

        Returns:
            bool: 始终返回 True。
        """
        return True

    async def execute(self, arguments: GlobToolInput, context: ToolExecutionContext) -> ToolResult:
        """枚举匹配文件并按修改时间排序。

        Args:
            arguments: 工具输入参数。
            context: 工具执行上下文。

        Returns:
            ToolResult: 匹配文件路径列表（每行一个）；无匹配返回
                "(no matches)"，路径错误/权限拒绝返回错误结果。
        """
        try:
            target = resolve_glob_target(context.cwd, arguments.pattern, arguments.root)
            excluded = search_exclusions(self.name, target, context)
            await asyncio.to_thread(target.validate)
            args = ["--no-config", "--files", "--null", "--hidden", "--no-ignore", "--glob", target.pattern or "*"]
            for vcs in (".git", ".svn", ".hg", ".bzr", ".jj", ".sl"):
                args.extend(["--glob", f"!{vcs}"])
            for exclusion in excluded:
                args.extend(["--iglob" if os.name == "nt" else "--glob", exclusion])
            args.extend(["--", "."])
            stdout, failure = await run_rg_checked(args, cwd=str(target.cwd))
            if failure is not None:
                field = "pattern" if failure.field == "glob" else None
                return ToolResult(output=failure.render(field=field), is_error=True,
                                  metadata={"error": failure.as_dict(field=field)})
            matches = await asyncio.to_thread(_sorted_matches, stdout or "", target, arguments.limit)
            return ToolResult(output="\n".join(matches) if matches else "(no matches)")
        except (OSError, ValueError) as exc:
            return ToolResult(output=str(exc), is_error=True)
