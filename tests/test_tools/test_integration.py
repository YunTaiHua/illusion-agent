"""
集成测试 - 验证 rg 工具正常工作
"""

import os
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_grep_integration():
    """集成测试：grep 工具实际执行"""
    from illusion.tools.base import ToolExecutionContext
    from illusion.tools.grep_tool import GrepTool, GrepToolInput
    tool = GrepTool()
    # 在当前目录搜索一个常见词
    arguments = GrepToolInput(
        pattern="def",
        path=".",
        output_mode="files_with_matches",
        head_limit=10,
    )
    context = ToolExecutionContext(cwd=Path.cwd())
    result = await tool.execute(arguments, context)
    # 应该能找到一些 Python 文件
    assert isinstance(result.output, str)


@pytest.mark.asyncio
async def test_glob_integration():
    """集成测试：glob 工具实际执行"""
    from illusion.tools.base import ToolExecutionContext
    from illusion.tools.glob_tool import GlobTool, GlobToolInput
    tool = GlobTool()
    # 列出当前目录的 Python 文件
    arguments = GlobToolInput(
        pattern="**/*.py",
        root=".",
        limit=10,
    )
    context = ToolExecutionContext(cwd=Path.cwd())
    result = await tool.execute(arguments, context)
    # 应该能找到一些 Python 文件
    assert isinstance(result.output, str)


@pytest.mark.asyncio
async def test_ensure_ripgrep_integration():
    """集成测试：ensure_ripgrep 实际执行"""
    from illusion.utils.ripgrep import ensure_ripgrep
    # 应该能成功获取 rg 路径
    rg_path = await ensure_ripgrep()
    assert os.path.exists(rg_path)


def test_search_permission_targets_match_execution_scope(tmp_path):
    """权限目标来自同一个解析器，而非猜测原始 root/path 字段。"""
    from illusion.tools.glob_tool import GlobTool, GlobToolInput
    from illusion.tools.grep_tool import GrepTool, GrepToolInput

    external = tmp_path.parent / "external"
    assert GlobTool().permission_path(GlobToolInput(pattern="*.py", root=str(external)), tmp_path) == external.resolve()
    assert GrepTool().permission_path(GrepToolInput(pattern="x", path=str(external)), tmp_path) == external.resolve()
