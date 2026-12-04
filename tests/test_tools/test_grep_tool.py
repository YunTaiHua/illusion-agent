"""Grep 参数、rg 正则语义与跨目录权限回归。"""
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from illusion.tools.base import ToolExecutionContext
from illusion.tools.grep_tool import GrepTool, GrepToolInput


@pytest.mark.parametrize("mode,output", [
    ("files_with_matches", "file1.py\nfile2.py\n"),
    ("content", "file1.py:1:test line\nfile2.py:2:another test\n"),
    ("count", "file1.py:5\nfile2.py:3\n"),
])
async def test_grep_modes(tmp_path, mode, output):
    """输出协议不因目录解析改变。"""
    with patch("illusion.tools.grep_tool.run_rg_checked", new_callable=AsyncMock) as run:
        run.return_value = (output, None)
        result = await GrepTool().execute(GrepToolInput(pattern="test", output_mode=mode), ToolExecutionContext(cwd=tmp_path))
    assert not result.is_error and result.output == output.strip()


async def test_grep_context_zero_overrides_before_and_glob_keeps_spaces(tmp_path):
    """零上下文是显式覆盖，不把含空格过滤器拆开。"""
    with patch("illusion.tools.grep_tool.run_rg_checked", new_callable=AsyncMock) as run:
        run.return_value = ("", None)
        result = await GrepTool().execute(
            GrepToolInput(pattern="-text", glob="space name.txt", context=0, context_before=4),
            ToolExecutionContext(cwd=tmp_path),
        )
    args = run.await_args.args[0]
    assert args[args.index("-C") + 1] == "0" and "-B" not in args
    assert "space name.txt" in args and "-e" in args and "--" in args
    assert not result.is_error and result.output == "(no matches)"


async def test_grep_rg_unicode_and_explicit_multiline(tmp_path):
    """rg 是正则语法权威；跨行需求必须显式开启 multiline。"""
    (tmp_path / "样例.txt").write_bytes("中文\nsecond\n\\n\n".encode("utf-8"))
    context = ToolExecutionContext(cwd=tmp_path)
    unicode_result = await GrepTool().execute(GrepToolInput(pattern=r"\p{L}+"), context)
    assert not unicode_result.is_error and "样例.txt" in unicode_result.output
    invalid = await GrepTool().execute(GrepToolInput(pattern=r"中文\nsecond"), context)
    assert invalid.is_error and "multiline=true" in invalid.output
    assert invalid.metadata["error"]["code"] == "multiline_required"
    assert "rg:" not in invalid.output and "退出码" not in invalid.output
    assert "Consider enabling" not in invalid.output
    valid = await GrepTool().execute(GrepToolInput(pattern=r"中文\nsecond", multiline=True), context)
    assert not valid.is_error and "样例.txt" in valid.output
    literal = await GrepTool().execute(GrepToolInput(pattern=r"\\n"), context)
    assert not literal.is_error and "样例.txt" in literal.output
    broken = await GrepTool().execute(GrepToolInput(pattern="["), context)
    assert broken.is_error and broken.output != "(no matches)"


async def test_grep_external_path_and_null_literal(tmp_path):
    """绝对和 ../ 外部路径均可搜索；null 是合法目录名和内容。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "null"
    external.mkdir()
    file = external / "space name.txt"
    file.write_text("null\n", encoding="utf-8")
    context = ToolExecutionContext(cwd=workspace)
    for path in (str(external), "../null", str(file)):
        result = await GrepTool().execute(GrepToolInput(pattern="null", path=path, glob="space name.txt"), context)
        assert not result.is_error and str(file) in result.output
    invalid = await GrepTool().execute(GrepToolInput(pattern="null", type="null"), context)
    assert invalid.is_error and "type" in invalid.output and "JSON null" in invalid.output
    assert invalid.metadata["error"]["code"] == "invalid_type"
    assert "unrecognized file type" not in invalid.output and "退出码" not in invalid.output
    missing = await GrepTool().execute(GrepToolInput(pattern="null", path="missing"), context)
    assert missing.is_error and "not found" in missing.output


@pytest.mark.parametrize("values", [{"context": -1}, {"multiline": "false"}, {"unknown": None}])
def test_grep_rejects_invalid_fields(values):
    """不忽略错误字段或隐式强制转换。"""
    with pytest.raises(ValidationError):
        GrepToolInput.model_validate({"pattern": "null", **values})


@pytest.mark.parametrize("tool_name", ["grep", "glob"])
async def test_external_search_excludes_denied_subtree_before_scanning(tmp_path, tool_name):
    """允许外部读取不等于允许扫描显式 deny 子树。"""
    from illusion.config.settings import PermissionSettings, SandboxSettings
    from illusion.permissions import PermissionChecker
    from illusion.tools.glob_tool import GlobTool, GlobToolInput

    workspace, external = tmp_path / "workspace", tmp_path / "external"
    workspace.mkdir()
    (external / "private").mkdir(parents=True)
    (external / "public.txt").write_text("needle", encoding="utf-8")
    (external / "private" / "secret.txt").write_text("needle secret", encoding="utf-8")
    checker = PermissionChecker(PermissionSettings())
    sandbox = SandboxSettings()
    sandbox.filesystem.deny_read = [str(external / "private")]
    checker.sync_sandbox_restrictions(sandbox, working_directory=workspace)
    context = ToolExecutionContext(cwd=workspace, metadata={"permission_checker": checker})
    tool, args = (GrepTool(), GrepToolInput(pattern="needle", path=str(external), output_mode="content")) if tool_name == "grep" else (GlobTool(), GlobToolInput(pattern="**/*", root=str(external)))
    result = await tool.execute(args, context)
    assert not result.is_error and "public.txt" in result.output
    assert "secret" not in result.output and "private" not in result.output
    denied_args = GrepToolInput(pattern="needle", path=str(external / "private")) if tool_name == "grep" else GlobToolInput(pattern="*", root=str(external / "private"))
    denied = await tool.execute(denied_args, context)
    assert denied.is_error and "Permission denied" in denied.output


@pytest.mark.parametrize("tool_name", ["grep", "glob"])
async def test_allowlisted_search_cannot_bypass_explicit_deny(tmp_path, tool_name):
    """搜索特许列表不应取消根目录或子树的显式拒绝。"""
    from illusion.config.settings import PermissionSettings, PathRuleConfig
    from illusion.permissions import PermissionChecker
    from illusion.tools.glob_tool import GlobTool, GlobToolInput
    private = tmp_path / 'PRIVATE'
    private.mkdir()
    (private / 'secret.txt').write_text('needle secret', encoding='utf-8')
    (tmp_path / 'public.txt').write_text('needle', encoding='utf-8')
    checker = PermissionChecker(PermissionSettings(
        allowed_tools=[tool_name], path_rules=[PathRuleConfig(pattern=str(private), allow=False)],
    ))
    context = ToolExecutionContext(cwd=tmp_path, metadata={'permission_checker': checker})
    tool, args = (GrepTool(), GrepToolInput(pattern='needle')) if tool_name == 'grep' else (GlobTool(), GlobToolInput(pattern='**/*.txt'))
    result = await tool.execute(args, context)
    assert not result.is_error and 'public.txt' in result.output and 'secret' not in result.output
    denied_args = GrepToolInput(pattern='needle', path=str(private)) if tool_name == 'grep' else GlobToolInput(pattern='*', root=str(private))
    denied = await tool.execute(denied_args, context)
    assert denied.is_error and 'Permission denied' in denied.output
