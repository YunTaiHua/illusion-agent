"""
搜索目标解析模块
================

本模块统一 Grep、Glob 的搜索范围、权限目标与结果路径。用户明确指定的
路径可以位于工作目录之外，访问策略仍由权限检查器决定。

主要组件：
    - SearchTarget: 真实搜索目标、rg 执行目录与结果展示锚点

函数说明：
    - split_glob_pattern: 拆分模式，保留盘符、UNC 与根目录锚点
    - resolve_grep_target: 解析目录或单文件内容搜索范围
    - resolve_glob_target: 解析文件枚举模式与显式 root 的范围关系
    - search_exclusions: 在扫描前生成禁止读取范围的排除项

核心约定：
    不修改进程工作目录，不将不存在或互相冲突的目标降级为当前目录，
    执行与权限检查始终使用相同的路径解析结果。

使用示例：
    >>> target = resolve_glob_target(Path.cwd(), "src/**/*.py", None)
    >>> target.validate()
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from illusion.permissions.checker import PermissionChecker
from illusion.tools.base import ToolExecutionContext

_GLOB_MARKERS = "*?[{"


def split_glob_pattern(pattern: str) -> tuple[str, str]:
    """按首个通配符之前的完整目录拆分模式，保留 drive、UNC 和根锚点。"""
    windows = PureWindowsPath(pattern)
    value = pattern.replace("\\", "/") if windows.drive or os.name == "nt" else pattern
    pure = PureWindowsPath(value) if windows.drive else PurePosixPath(value)
    first = min((value.index(char) for char in _GLOB_MARKERS if char in value), default=len(value))
    separator = value.rfind("/", 0, first)
    if separator < 0:
        return ".", value
    root = value[:separator + 1]
    if root.rstrip("/") != pure.anchor.replace("\\", "/").rstrip("/"):
        root = root.rstrip("/")
    return root, value[separator + 1:]


def _path(cwd: Path, value: str) -> Path:
    """以工具 cwd 解析本平台路径，拒绝不能在本平台表达的盘符路径。"""
    if not value:
        raise ValueError("Search path must not be empty; omit it or use JSON null for the current directory")
    windows = PureWindowsPath(value)
    if windows.drive and not windows.is_absolute():
        raise ValueError(f"Drive-relative search paths are ambiguous; use an absolute path: {value}")
    if windows.drive and os.name != "nt":
        raise ValueError(f"Windows search path is unavailable on this platform: {value}")
    path = Path(value).expanduser()
    return (path if path.is_absolute() else cwd / path).resolve()


@dataclass(frozen=True)
class SearchTarget:
    """真实搜索范围及输出锚点。

    Attributes:
        path: 搜索目录或单文件的绝对路径（权限检查目标）。
        cwd: rg 的执行目录；glob 始终相对于此目录解释。
        pattern: 文件枚举模式，内容搜索时为 None。
        display_root: 相对结果的展示锚点；None 表示输出绝对路径。
    """

    path: Path
    cwd: Path
    pattern: str | None
    display_root: Path | None

    def validate(self) -> None:
        """确认目标真实存在且可以搜索，错误不得伪装为无匹配。"""
        if not self.path.exists():
            raise FileNotFoundError(f"Search path not found: {self.path}")
        if self.pattern is not None and not self.path.is_dir():
            raise NotADirectoryError(f"Search root is not a directory: {self.path}")
        if not self.path.is_dir() and not self.path.is_file():
            raise ValueError(f"Search path is not a file or directory: {self.path}")

    def display(self, path: Path) -> str:
        """将 rg 返回路径按请求的搜索范围展示，不误拼主会话目录。"""
        absolute = path if path.is_absolute() else self.cwd / path
        if self.display_root is not None:
            return str(absolute.relative_to(self.display_root))
        return str(absolute)


def resolve_grep_target(cwd: Path, path: str | None) -> SearchTarget:
    """解析 Grep 的目录或单文件；显式路径输出绝对文件名。"""
    target = cwd.resolve() if path is None else _path(cwd, path)
    return SearchTarget(target, target if target.is_dir() else target.parent, None,
                        cwd.resolve() if path is None or path == "." else None)


def resolve_glob_target(cwd: Path, pattern: str, root: str | None) -> SearchTarget:
    """解析 Glob 模式与 root，拒绝互相冲突的绝对范围。"""
    if not pattern:
        raise ValueError("Glob pattern must not be empty")
    fixed, relative = split_glob_pattern(pattern)
    absolute = Path(pattern).is_absolute() or PureWindowsPath(pattern).is_absolute()
    if root is not None:
        base = _path(cwd, root)
        if absolute:
            fixed_path = _path(cwd, fixed)
            try:
                prefix = fixed_path.relative_to(base)
            except ValueError as exc:
                raise ValueError("Absolute glob pattern conflicts with the supplied root") from exc
            relative = (prefix / relative).as_posix()
        else:
            if not _path(base, fixed).is_relative_to(base):
                raise ValueError("Glob pattern escapes the supplied root; choose that external directory as root")
            relative = pattern.replace("\\", "/") if os.name == "nt" else pattern
        return SearchTarget(base, base, relative, None)
    base = _path(cwd, fixed)
    display = cwd.resolve() if not absolute and base.is_relative_to(cwd.resolve()) else None
    return SearchTarget(base, base, relative, display)


def search_exclusions(tool_name: str, target: SearchTarget, context: ToolExecutionContext) -> list[str]:
    """从真实范围生成预扫描排除项；不连接权限系统的单元调用不附加规则。"""
    checker = context.metadata.get("permission_checker")
    if not isinstance(checker, PermissionChecker):
        return []
    return checker.search_exclusions(tool_name, target.path)
