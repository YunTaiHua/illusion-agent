"""
Grep 工具
=========

本模块提供基于 ripgrep 的文件内容正则搜索工具。

设计要点：
    - 让 rg 去碰文件系统，Python 只处理结果
    - 强制 ``--with-filename`` 与 ``--color never``：单文件搜索与用户
      rg 配置都不改变输出协议
    - 排除常见 VCS 目录；行长限制 500 列，防止超长行撑爆上下文
    - 分页（offset/head_limit）在 rg 全量输出后于 Python 侧应用
    - 搜索路径解析与权限检查共用 SearchTarget，支持当前目录外的 path

主要组件：
    - GrepToolInput: 搜索参数（模式、范围、过滤、输出模式与分页）
    - GrepTool: 内容搜索工具实现

使用示例：
    >>> from illusion.tools import GrepTool
    >>> tool = GrepTool()
"""

import asyncio
import os
from pathlib import Path
from typing import Literal

from pydantic import Field

from illusion.tools.base import BaseTool, ToolExecutionContext, ToolInput, ToolResult
from illusion.tools.search_paths import resolve_grep_target, search_exclusions
from illusion.utils.ripgrep import run_rg_checked


class GrepToolInput(ToolInput):
    """Grep工具的参数模型

    Attributes:
        pattern: 要搜索的正则表达式
        path: 要搜索的文件或目录
        glob: 文件过滤glob（如 "*.js", "**/*.tsx"）
        output_mode: 输出模式：content显示匹配行，files_with_matches只显示文件路径（默认），count显示匹配计数
        context_before: 匹配前的行数
        context_after: 匹配后的行数
        context: 匹配周围的行数（覆盖-B/-A）
        case_sensitive: 是否区分大小写
        type: rg --type 过滤器（如 "js", "py", "rust"）
        multiline: 启用多行匹配（rg -U --multiline-dotall）
        head_limit: 最大结果数（0=无限制）
        offset: 跳过前N个结果
    """

    pattern: str = Field(description="Regular expression to search for")
    path: str | None = Field(default=None, description="File or directory to search, including outside cwd. Omit or use JSON null for cwd; a string is a literal path.")
    glob: str | None = Field(default=None, description='File filter glob (e.g., "*.js", "**/*.tsx")')
    output_mode: Literal["content", "files_with_matches", "count"] = Field(
        default="files_with_matches",
        description="Output mode: content shows matching lines, files_with_matches shows only file paths (default), count shows match counts",
    )
    context_before: int | None = Field(default=None, ge=0, description="Lines before match")
    context_after: int | None = Field(default=None, ge=0, description="Lines after match")
    context: int | None = Field(default=None, ge=0, description="Lines around match (including 0; overrides -B/-A)")
    case_sensitive: bool = Field(default=True, description="Case sensitive search")
    type: str | None = Field(default=None, description='rg --type filter (e.g., "js", "py", "rust"). Omit or use JSON null for no filter; the string "null" is not an empty value.')
    multiline: bool = Field(default=False, description="Enable multiline matching (rg -U --multiline-dotall)")
    head_limit: int = Field(default=250, ge=0, description="Max results (0 = unlimited)")
    offset: int = Field(default=0, ge=0, description="Skip first N results")


class GrepTool(BaseTool[GrepToolInput]):
    """搜索文本文件的正则表达式模式

    使用说明：
    - 始终使用Grep进行搜索任务。永远不要调用Bash命令中的grep或rg。Grep工具已针对正确的权限和访问进行优化
    - 支持完整正则表达式语法（如 "log.*Error", "function\\s+\\w+"）
    - 使用glob参数过滤文件（如 "*.js", "**/*.tsx"）或type参数（如 "js", "py", "rust"）
    - 输出模式："content"显示匹配行，"files_with_matches"只显示文件路径（默认），"count"显示匹配计数
    - 对于需要多轮搜索的开放性搜索使用Agent工具
    - 模式语法：使用ripgrep（不是grep）- 字面大括号需要转义（使用 `interface\\{\\}` 在Go代码中查找 `interface{}`）
    - 多行匹配：默认模式仅在单行内匹配。对于跨行模式如 `struct \\{[\\s\\S]*?field`，使用 `multiline: true`
    """

    name = "grep"
    description = """A powerful search tool built on ripgrep

Usage:
- ALWAYS use Grep for search tasks. NEVER invoke `grep` or `rg` as a Bash command. The Grep tool has been optimized for correct permissions and access.
- Supports full regex syntax (e.g., "log.*Error", "function\\s+\\w+")
- Filter files with glob parameter (e.g., "*.js", "**/*.tsx") or type parameter (e.g., "js", "py", "rust")
- Output modes: "content" shows matching lines, "files_with_matches" shows only file paths (default), "count" shows match counts
- Use Agent tool for open-ended searches requiring multiple rounds
- Pattern syntax: Uses ripgrep (not grep) - literal braces need escaping (use `interface\\{\\}` to find `interface{}` in Go code)
- Multiline matching: By default patterns match within single lines only. For cross-line patterns like `struct \\{[\\s\\S]*?field`, use `multiline: true`"""
    input_model = GrepToolInput

    def permission_path(self, arguments: GrepToolInput, cwd: Path) -> Path:
        """返回与真实执行一致的搜索范围，供权限检查使用。

        Args:
            arguments: 工具输入参数。
            cwd: 当前工作目录。

        Returns:
            Path: 解析后的搜索路径。
        """
        return resolve_grep_target(cwd, arguments.path).path

    def is_read_only(self, arguments: GrepToolInput) -> bool:
        """返回工具是否为只读操作

        Args:
            arguments: 工具输入参数

        Returns:
            bool: 始终返回True，grep是只读操作
        """
        del arguments
        return True

    async def execute(self, arguments: GrepToolInput, context: ToolExecutionContext) -> ToolResult:
        """执行grep搜索

        Args:
            arguments: 工具输入参数
            context: 工具执行上下文

        Returns:
            ToolResult: 搜索结果
        """
        try:
            target = resolve_grep_target(context.cwd, arguments.path)
            excluded = search_exclusions("grep", target, context)
            await asyncio.to_thread(target.validate)
        except (OSError, ValueError) as exc:
            return ToolResult(output=str(exc), is_error=True)

        # 强制输出文件名、禁用颜色，避免单文件搜索和用户 rg 配置改变协议。
        args = ["--no-config", "--hidden", "--with-filename", "--color", "never"]

        # 排除 VCS 目录
        for vcs in [".git", ".svn", ".hg", ".bzr", ".jj", ".sl"]:
            args.extend(["--glob", f"!{vcs}"])

        # 行长限制
        args.extend(["--max-columns", "500"])

        # 大小写
        if not arguments.case_sensitive:
            args.append("-i")

        # 多行模式
        if arguments.multiline:
            args.extend(["-U", "--multiline-dotall"])

        # 输出模式
        if arguments.output_mode == "files_with_matches":
            args.append("-l")
        elif arguments.output_mode == "count":
            args.append("-c")
        else:
            args.append("-n")  # 行号

        # 上下文行
        if arguments.context is not None:
            args.extend(["-C", str(arguments.context)])
        else:
            if arguments.context_before is not None:
                args.extend(["-B", str(arguments.context_before)])
            if arguments.context_after is not None:
                args.extend(["-A", str(arguments.context_after)])

        # 文件类型
        if arguments.type:
            args.extend(["--type", arguments.type])

        # 每个 glob 是完整模式，空格不再被拆成额外的过滤器。
        if arguments.glob is not None:
            args.extend(["--glob", arguments.glob])
        for exclusion in excluded:
            args.extend(["--iglob" if os.name == "nt" else "--glob", exclusion])
        # rg 是唯一正则语法权威；显式分隔模式与路径，避免选项注入。
        args.extend(["-e", arguments.pattern, "--", str(target.path)])
        stdout, failure = await run_rg_checked(args, cwd=str(target.cwd))
        if failure is not None:
            return ToolResult(output=failure.render(), is_error=True, metadata={"error": failure.as_dict()})

        # 退出码 1 表示无匹配（run_rg_checked 返回空字符串）
        if not stdout:
            return ToolResult(output="(no matches)")

        # 解析结果
        lines = stdout.strip().split("\n")
        if not lines or (len(lines) == 1 and not lines[0]):
            return ToolResult(output="(no matches)")

        # 应用分页
        offset = arguments.offset
        head_limit = arguments.head_limit
        if offset > 0:
            lines = lines[offset:]
        if head_limit > 0 and len(lines) > head_limit:
            lines = lines[:head_limit]

        return ToolResult(output="\n".join(lines))
