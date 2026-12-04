"""rg 的执行失败必须转为可恢复的诊断对象，不把 stderr 当工具输出。"""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from illusion.utils.ripgrep import (
    RipgrepError,
    RipgrepFailure,
    RipgrepFailureCode,
    RipgrepNotFoundError,
    run_rg_checked,
)


@pytest.mark.parametrize("code,stdout,expected", [(0, "line1\nline2\n", "line1\nline2\n"), (1, "", "")])
async def test_success_and_no_match(code, stdout, expected):
    """没有匹配是成功的空结果，不是执行失败。"""
    with patch("illusion.utils.ripgrep.run_rg", new_callable=AsyncMock, return_value=(stdout, "", code)):
        output, failure = await run_rg_checked(["--files"])
    assert output == expected and failure is None


@pytest.mark.parametrize("stderr,code,field", [
    ('rg: the literal "\\n" is not allowed in a regex\nConsider enabling multiline', 'multiline_required', 'pattern'),
    ('rg: unrecognized file type: null', 'invalid_type', 'type'),
    ('regex parse error:\n[\nerror: unclosed character class', 'invalid_pattern', 'pattern'),
    ("error parsing glob '[': unclosed character class", 'invalid_glob', 'glob'),
    ('access is denied (os error 5)', 'permission_denied', None),
    ('No such file or directory (os error 2)', 'path_not_found', None),
    ('private-backend-diagnostic', 'execution_failed', None),
])
async def test_rg_diagnostic_is_logged_not_returned(stderr, code, field, caplog):
    """已知错误分类、未知错误安全兜底；内部日志仍保留原诊断。"""
    caplog.set_level(logging.DEBUG, logger="illusion.utils.ripgrep")
    with patch("illusion.utils.ripgrep.run_rg", new_callable=AsyncMock, return_value=("partial results", stderr, 2)):
        output, failure = await run_rg_checked(["-e", "pattern"])
    assert output is None and isinstance(failure, RipgrepFailure)
    assert failure.code.value == code and failure.field == field
    assert stderr not in failure.message and stderr not in failure.hint
    assert stderr in caplog.text


@pytest.mark.parametrize("error,code", [
    (RipgrepError("private diagnostic"), RipgrepFailureCode.EXECUTION_FAILED),
    (RipgrepError("private timeout", code=RipgrepFailureCode.TIMEOUT), RipgrepFailureCode.TIMEOUT),
    (RipgrepNotFoundError("private path"), RipgrepFailureCode.UNAVAILABLE),
    (PermissionError("private path"), RipgrepFailureCode.PERMISSION_DENIED),
    (FileNotFoundError("private path"), RipgrepFailureCode.PATH_NOT_FOUND),
    (OSError("private path"), RipgrepFailureCode.EXECUTION_FAILED),
    (ValueError("embedded null byte"), RipgrepFailureCode.INVALID_INPUT),
])
async def test_exceptions_become_typed_failures(error, code):
    """异常不逃逸单工具执行路径，也不拼入给模型的结果。"""
    with patch("illusion.utils.ripgrep.run_rg", new_callable=AsyncMock, side_effect=error):
        output, failure = await run_rg_checked(["pattern"])
    assert output is None and failure.code == code
    assert "private" not in failure.message + failure.hint


async def test_cancellation_is_not_converted_to_search_error():
    """取消仍传播给查询层，不伪装成可重试的搜索失败。"""
    with patch("illusion.utils.ripgrep.run_rg", new_callable=AsyncMock, side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await run_rg_checked(["pattern"])
