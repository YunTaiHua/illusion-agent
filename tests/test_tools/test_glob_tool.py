"""Glob 真实路径、排序及可纠正错误测试。"""
from unittest.mock import AsyncMock, patch

import pytest

from illusion.tools.base import ToolExecutionContext
from illusion.tools.glob_tool import GlobTool, GlobToolInput, split_absolute_glob_pattern


async def test_glob_basic_and_no_matches(tmp_path):
    """真实 rg 输出按文件修改时间排序，没有文件时才返回无匹配。"""
    file = tmp_path / "file.py"
    file.write_text("pass", encoding="utf-8")
    context = ToolExecutionContext(cwd=tmp_path)
    result = await GlobTool().execute(GlobToolInput(pattern="*.py"), context)
    assert not result.is_error and result.output == "file.py"
    empty = await GlobTool().execute(GlobToolInput(pattern="*.xyz"), context)
    assert not empty.is_error and empty.output == "(no matches)"


async def test_glob_external_absolute_and_relative_roots(tmp_path):
    """工作区外 root 与绝对 pattern 指向同一真实目标。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "null"
    external.mkdir()
    file = external / "中文 文件.py"
    file.write_text("pass\n", encoding="utf-8")
    context = ToolExecutionContext(cwd=workspace)
    for values in (
        {"pattern": file.as_posix()},
        {"pattern": "*.py", "root": str(external)},
        {"pattern": "*.py", "root": "../null"},
        {"pattern": file.as_posix(), "root": str(external)},
    ):
        result = await GlobTool().execute(GlobToolInput(**values), context)
        assert not result.is_error and str(file) == result.output
    conflict = await GlobTool().execute(GlobToolInput(pattern=file.as_posix(), root=str(workspace)), context)
    assert conflict.is_error and "conflicts" in conflict.output


async def test_glob_sorts_before_limit_and_reports_invalid_root(tmp_path):
    """limit 必须施加在修改时间排序之后；不存在的 root 不是无匹配。"""
    import os

    old, new = tmp_path / "a.py", tmp_path / "z.py"
    old.write_text("old", encoding="utf-8")
    new.write_text("new", encoding="utf-8")
    os.utime(old, (1, 1))
    os.utime(new, (2, 2))
    result = await GlobTool().execute(GlobToolInput(pattern="*.py", limit=1), ToolExecutionContext(cwd=tmp_path))
    assert result.output == "z.py"
    missing = await GlobTool().execute(GlobToolInput(pattern="*", root="missing"), ToolExecutionContext(cwd=tmp_path))
    assert missing.is_error and "not found" in missing.output.lower()


@pytest.mark.parametrize("pattern,root,relative", [
    ("E:/repo/**/*.py", "E:/repo", "**/*.py"),
    ("E:\\repo\\**\\*.py", "E:/repo", "**/*.py"),
    ("/**/*.py", "/", "**/*.py"),
    ("//server/share/**/*.py", "//server/share/", "**/*.py"),
])
def test_glob_preserves_absolute_anchor(pattern, root, relative):
    """纯路径解析可跨平台验证 drive、UNC 与 POSIX 根。"""
    actual_root, actual_pattern = split_absolute_glob_pattern(pattern)
    assert actual_root.replace("\\", "/") == root
    assert actual_pattern == relative


async def test_glob_error_does_not_become_no_matches(tmp_path):
    """rg 执行失败必须保留错误结果。"""
    from illusion.utils.ripgrep import RipgrepFailure, RipgrepFailureCode
    failure = RipgrepFailure.for_code(RipgrepFailureCode.INVALID_GLOB)
    with patch("illusion.tools.glob_tool.run_rg_checked", new_callable=AsyncMock) as run:
        run.return_value = (None, failure)
        result = await GlobTool().execute(GlobToolInput(pattern="["), ToolExecutionContext(cwd=tmp_path))
    assert result.is_error and "glob" in result.output
    assert result.metadata["error"]["field"] == "pattern"
    assert result.metadata["error"]["code"] == "invalid_glob"
    assert "rg:" not in result.output and "error parsing" not in result.output
