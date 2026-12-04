"""Glob 工具：rg 枚举真实搜索范围，按命中文件修改时间排序。

搜索路径解析与权限检查共用 SearchTarget，支持当前目录外的 root 与绝对
模式。文件扫描交给 rg，Python 只读取结果的排序元数据，不遍历整棵目录树。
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
    """文件枚举参数，root 省略或为 JSON null 时从模式推导搜索范围。"""

    pattern: str = Field(min_length=1, description="Glob pattern, relative to cwd/root or absolute (including outside cwd)")
    root: str | None = Field(default=None, description='Optional search root, including outside cwd. Omit or use JSON null to infer it; "null" is a literal directory name.')
    limit: int = Field(default=200, ge=1, le=5000, description="Maximum files after modification-time sorting")


def split_absolute_glob_pattern(pattern: str) -> tuple[str, str]:
    """拆分绝对模式，保留 Windows drive、UNC、POSIX 根及相对通配部分。"""
    return split_glob_pattern(pattern)


def _sorted_matches(stdout: str, target: SearchTarget, limit: int) -> list[str]:
    """按修改时间倒序及稳定路径次序排序，然后应用 limit。"""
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
    """在明确的搜索范围内枚举文件，不把路径错误降级成无匹配。"""

    name = "glob"
    description = """- Fast file pattern matching using ripgrep
- Supports relative patterns like "**/*.js" and absolute patterns on the current platform
- root may point outside the current working directory; paths are subject to permissions
- Returns matching file paths sorted by modification time (newest first), then applies limit
- Omit optional values or use JSON null; the string "null" is not an empty value
- Use for file-name searches; use Grep for content searches"""
    input_model = GlobToolInput

    def permission_path(self, arguments: GlobToolInput, cwd: Path) -> Path:
        """返回与枚举执行一致的真实搜索根，供执行前鉴权。"""
        return resolve_glob_target(cwd, arguments.pattern, arguments.root).path

    def is_read_only(self, arguments: GlobToolInput) -> bool:
        """文件枚举不修改文件系统。"""
        return True

    async def execute(self, arguments: GlobToolInput, context: ToolExecutionContext) -> ToolResult:
        """枚举匹配文件并排序，保留不存在、权限拒绝与无匹配的不同结果。"""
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
