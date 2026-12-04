"""
工具输入契约测试模块
====================

验证搜索、代理与工作树工具的参数声明、运行时校验和提供商 schema 转换
保持一致，不通过字符串归一化或放宽枚举掩盖非法输入。

覆盖范围：
    - OpenAI、Responses 与 Codex 转换保留 required、nullable 和枚举约束
    - 省略参数、JSON null 与字面字符串 "null" 保持不同语义
    - 参数错误提供字段级纠正提示，不回显无关任务内容
"""
import pytest
from pydantic import ValidationError

from illusion.api.codex_client import _convert_tools_to_codex
from illusion.api.openai_client import _convert_tools_to_openai
from illusion.api.responses_client import _convert_tools_to_responses
from illusion.tools.agent_tool import AgentTool, AgentToolInput
from illusion.tools.base import format_input_error
from illusion.tools.enter_worktree_tool import EnterWorktreeTool, EnterWorktreeToolInput
from illusion.tools.exit_worktree_tool import ExitWorktreeTool
from illusion.tools.glob_tool import GlobTool, GlobToolInput
from illusion.tools.grep_tool import GrepTool, GrepToolInput


@pytest.mark.parametrize("tool", [GrepTool(), GlobTool(), AgentTool(), EnterWorktreeTool(), ExitWorktreeTool()])
def test_provider_conversion_preserves_input_schema(tool):
    """不修补没有损坏的 API 转换；nullable、required 和 enum 原样透传。"""
    schema = tool.to_api_schema()
    expected = schema["input_schema"]
    assert expected["additionalProperties"] is False
    assert _convert_tools_to_openai([schema])[0]["function"]["parameters"] == expected
    assert _convert_tools_to_responses([schema])[0]["parameters"] == expected
    assert _convert_tools_to_codex([schema])[0]["parameters"] == expected


@pytest.mark.parametrize("model,required,optional", [
    (GrepToolInput, {"pattern": "null"}, "path"),
    (GlobToolInput, {"pattern": "null"}, "root"),
    (AgentToolInput, {"description": "review", "prompt": "review"}, "name"),
    (EnterWorktreeToolInput, {}, "name"),
])
def test_omitted_json_null_and_string_null_are_distinct(model, required, optional):
    """名称和路径域保留字面 null，而非全局清洗。"""
    assert getattr(model.model_validate(required), optional) is None
    assert getattr(model.model_validate({**required, optional: None}), optional) is None
    assert getattr(model.model_validate({**required, optional: "null"}), optional) == "null"


def test_validation_error_is_actionable_without_repeating_prompt():
    """非法隔离字段返回纠正方式，不回显其它字段中的任务与敏感内容。"""
    with pytest.raises(ValidationError) as caught:
        AgentToolInput.model_validate({"description": "review", "prompt": "private long prompt", "isolation": "null"})
    result = format_input_error("agent", AgentToolInput, caught.value)
    assert "isolation" in result and "JSON null" in result and "private long prompt" not in result
    schema = AgentToolInput.model_json_schema()
    assert "isolation" not in schema["required"]
    assert {"type": "null"} in schema["properties"]["isolation"]["anyOf"]
    assert any(part.get("const") == "worktree" for part in schema["properties"]["isolation"]["anyOf"])
