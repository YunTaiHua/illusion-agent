"""Copilot 多协议路由客户端测试模块

Copilot API 提供三种协议端点：Anthropic Messages（``/v1/messages``，
Claude 系原生协议）、OpenAI Responses（``/responses``，gpt-5+ 等新模型）、
OpenAI chat/completions（其余模型）。本模块验证：

- 模型名回退推断规则（端点清单缺失 supported_endpoints 时）
- /models 端点清单（supported_endpoints）优先于名字推断
- 组合客户端按协议分流子客户端
- auto 模型先路由再分流（选中 Claude 时发往 Messages 端点）
- 路由失败携带原因
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from illusion.api.copilot_client import CopilotApiClient
from illusion.api.errors import RequestFailure


class _FakeSubClient:
    """记录调用的子客户端替身（async 生成器）"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def stream_message(self, request, **kwargs):
        self.calls.append({"model": request.model, **kwargs})
        if False:  # pragma: no cover - 空生成器
            yield None


def _make_client(*, auto_resolver=None) -> CopilotApiClient:
    """构造组合客户端并替换子客户端为记录替身（跳过真实网络）"""
    auth = MagicMock()
    auth.get_valid_token.return_value = "copilot-jwt"
    auth.make_auto_resolver.return_value = auto_resolver
    client = CopilotApiClient(auth=auth, base_url="https://api.example.test")
    # 跳过 /models 拉取（端点清单为空 → 名字回退）
    client._endpoints = {}
    client._endpoints_at = time.time()
    fake_openai = _FakeSubClient()
    fake_anthropic = _FakeSubClient()
    client._openai = fake_openai
    client._anthropic = fake_anthropic
    return client, fake_openai, fake_anthropic


class TestFallbackProtocol:
    """模型名回退推断测试（对齐 Copilot 端点能力事实）"""

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("claude-sonnet-4-6", "messages"),
            ("claude-opus-4-6", "messages"),
            ("gpt-6-luna", "responses"),
            ("gpt-5-codex", "responses"),
            ("gpt-5-mini", "chat"),
            ("gpt-4o", "chat"),
            ("grok-4", "responses"),
            ("mai-code-1", "responses"),
            ("gemini-2.5-pro", "chat"),
            ("unknown-model", "chat"),
        ],
    )
    def test_fallback_by_name(self, model, expected):
        assert CopilotApiClient._fallback_protocol(model) == expected


class TestProtocolDispatch:
    """组合客户端协议分流测试"""

    def _consume(self, client, model: str):
        import asyncio

        from illusion.api.client import ApiMessageRequest

        async def run():
            async for _ in client.stream_message(ApiMessageRequest(model=model, messages=[])):
                pass

        asyncio.run(run())

    def test_claude_goes_to_anthropic_messages(self):
        """Claude 模型走 Anthropic Messages 子客户端"""
        client, fake_openai, fake_anthropic = _make_client()
        self._consume(client, "claude-sonnet-4-6")
        assert fake_anthropic.calls and fake_anthropic.calls[0]["model"] == "claude-sonnet-4-6"
        assert fake_openai.calls == []

    def test_gpt5_goes_to_openai_with_force_responses(self):
        """gpt-5+ 走 OpenAI 子客户端并强制 Responses"""
        client, fake_openai, fake_anthropic = _make_client()
        self._consume(client, "gpt-6-luna")
        assert fake_openai.calls
        assert fake_openai.calls[0]["model"] == "gpt-6-luna"
        assert fake_openai.calls[0]["force_responses"] is True
        assert fake_anthropic.calls == []

    def test_legacy_model_uses_chat(self):
        """旧模型（gpt-4o 等）不强制 Responses（走 chat）"""
        client, fake_openai, _ = _make_client()
        self._consume(client, "gpt-4o")
        assert fake_openai.calls
        assert fake_openai.calls[0]["force_responses"] is False

    def test_endpoint_list_overrides_name_fallback(self):
        """/models 的 supported_endpoints 优先于名字推断"""
        client, fake_openai, _ = _make_client()
        client._endpoints = {"gpt-6-luna": "chat"}
        self._consume(client, "gpt-6-luna")
        assert fake_openai.calls[0]["force_responses"] is False

    def test_auto_routing_claude_goes_to_messages(self):
        """auto 选中 Claude：路由后发往 Messages 端点，携带会话 token"""

        async def resolver(request):
            return "claude-opus-4-6", {"Copilot-Session-Token": "sess-1"}

        client, fake_openai, fake_anthropic = _make_client(auto_resolver=resolver)
        self._consume(client, "auto")
        assert fake_anthropic.calls
        assert fake_anthropic.calls[0]["model"] == "claude-opus-4-6"
        assert fake_anthropic.calls[0]["extra_headers"]["Copilot-Session-Token"] == "sess-1"
        assert fake_openai.calls == []

    def test_auto_routing_gpt_goes_to_responses(self):
        """auto 选中 gpt-5+：路由后强制 Responses"""

        async def resolver(request):
            return "gpt-6-luna", {"Copilot-Session-Token": "sess-2"}

        client, fake_openai, fake_anthropic = _make_client(auto_resolver=resolver)
        self._consume(client, "auto")
        assert fake_openai.calls
        assert fake_openai.calls[0]["force_responses"] is True
        assert fake_openai.calls[0]["extra_headers"]["Copilot-Session-Token"] == "sess-2"
        assert fake_anthropic.calls == []

    def test_auto_routing_failure_raises_with_reason(self):
        """auto 路由失败：错误信息携带具体原因"""

        async def resolver(request):
            raise RuntimeError("HTTP 400: invalid apiVersion")

        client, _, _ = _make_client(auto_resolver=resolver)
        with pytest.raises(RequestFailure, match="HTTP 400"):
            self._consume(client, "auto")

    def test_auto_resolver_none_raises_clear_error(self):
        """auto 路由返回 None：明确报错而非把 auto 发给上游"""

        async def resolver(request):
            return None

        client, _, _ = _make_client(auto_resolver=resolver)
        with pytest.raises(RequestFailure, match="auto"):
            self._consume(client, "auto")
