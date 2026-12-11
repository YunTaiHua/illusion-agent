"""Copilot auto 模型路由测试模块

本模块提供 Copilot auto 模型支持的单元测试，包括：
- /auto 路由请求与响应解析（选中模型 + 会话 token）
- 路由结果缓存与临期重路由
- 响应不完整/网络失败时返回 None（由客户端给出明确错误）
- 消息截图提取（提示文本 + 图片标记）
- OpenAI 客户端 auto 分流（实际模型与会话头注入、非 auto 不触发）
"""

from __future__ import annotations

import asyncio
import time
import urllib.error
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from illusion.auth.copilot import (
    CopilotAuth,
    _extract_auto_prompt,
)
from illusion.engine.messages import ConversationMessage, MediaBlock, TextBlock


def _make_auth(tmp_path) -> CopilotAuth:
    """构造指向临时配置目录的 CopilotAuth 实例"""
    auth = CopilotAuth()
    auth._storage_path = tmp_path / "copilot_auth.json"
    auth._data = auth._load()
    return auth


def _make_authed_auth(tmp_path) -> CopilotAuth:
    """构造已持有有效 Copilot token 的实例（跳过刷新网络请求）"""
    auth = _make_auth(tmp_path)
    auth._data.github_token = "gh-token"
    auth._data.copilot_token = "copilot-jwt"
    auth._data.copilot_token_refresh_at = int(time.time()) + 3600
    return auth


@pytest.fixture(autouse=True)
def _reset_copilot_poll_state():
    """隔离 copilot 模块级设备码轮询状态（_POLL_STATE 为进程级幂等缓存）"""
    from illusion.auth import copilot as copilot_mod

    copilot_mod._POLL_STATE.clear()
    yield
    copilot_mod._POLL_STATE.clear()


class TestResolveAuto:
    """resolve_auto 路由测试"""

    def test_success_returns_model_and_token(self, tmp_path):
        """/auto 成功：返回选中模型与会话 token，请求带 Bearer 与 JSON body"""
        auth = _make_authed_auth(tmp_path)
        auth._data.api_endpoint = "https://api.example.test"
        response = {
            "session_token": "sess-1",
            "expires_at": int(time.time()) + 1500,
            "selected_model": {"id": "gpt-5.2"},
        }
        with patch(
            "illusion.auth.copilot._request_json", return_value=response
        ) as mock_request:
            result = auth.resolve_auto("hello", has_image=True)
        assert result == ("gpt-5.2", "sess-1")
        kwargs = mock_request.call_args.kwargs
        assert mock_request.call_args.args[0] == "https://api.example.test/auto"
        assert kwargs["json_data"] == {"prompt": "hello", "has_image": True}
        assert kwargs["headers"]["Authorization"] == "Bearer copilot-jwt"
        # Copilot API 要求集成头（缺省会被拒绝），auto 端点使用专用版本头
        assert kwargs["headers"]["copilot-integration-id"]
        assert kwargs["headers"]["X-GitHub-Api-Version"] == "2026-08-01"

    def test_invalid_api_version_retried_without_header(self, tmp_path):
        """auto 端点拒绝 API 版本（invalid apiVersion）时去头重试一次"""
        import io

        auth = _make_authed_auth(tmp_path)
        rejected = urllib.error.HTTPError(
            "url", 404, "bad request", None, io.BytesIO(b"bad request: error: invalid apiVersion")
        )  # type: ignore[arg-type]
        response = {
            "session_token": "sess-1",
            "expires_at": int(time.time()) + 1500,
            "selected_model": {"id": "gpt-5.2"},
        }
        with patch(
            "illusion.auth.copilot._request_json", side_effect=[rejected, response]
        ) as mock_request:
            result = auth.resolve_auto("hello")
        assert result == ("gpt-5.2", "sess-1")
        assert mock_request.call_count == 2
        # 重试请求不再携带 API 版本头（任何大小写形式）
        retry_headers = mock_request.call_args_list[1].kwargs["headers"]
        assert not any(k.lower() == "x-github-api-version" for k in retry_headers)

    def test_non_version_error_not_retried(self, tmp_path):
        """非版本类错误不重试，失败原因带响应体"""
        import io

        auth = _make_authed_auth(tmp_path)
        rejected = urllib.error.HTTPError(
            "url", 400, "bad request", None, io.BytesIO(b"prompt is required")
        )  # type: ignore[arg-type]
        with patch(
            "illusion.auth.copilot._request_json", side_effect=rejected
        ) as mock_request:
            assert auth.resolve_auto("") is None
        assert mock_request.call_count == 1
        assert "prompt is required" in (auth._auto_route_error or "")

    def test_cached_result_reused(self, tmp_path):
        """缓存有效期内不重复请求 /auto"""
        auth = _make_authed_auth(tmp_path)
        response = {
            "session_token": "sess-1",
            "expires_at": int(time.time()) + 1500,
            "selected_model": {"id": "gpt-5.2"},
        }
        with patch(
            "illusion.auth.copilot._request_json", return_value=response
        ) as mock_request:
            assert auth.resolve_auto("a") == ("gpt-5.2", "sess-1")
            assert auth.resolve_auto("b") == ("gpt-5.2", "sess-1")
        assert mock_request.call_count == 1

    def test_expired_route_refreshed(self, tmp_path):
        """缓存到期后重新路由（expires_at 已过 → 再次请求）"""
        auth = _make_authed_auth(tmp_path)
        first = {
            "session_token": "sess-1",
            "expires_at": int(time.time()) - 10,
            "selected_model": {"id": "gpt-5.2"},
        }
        second = {
            "session_token": "sess-2",
            "expires_at": int(time.time()) + 1500,
            "selected_model": {"id": "gpt-5.3"},
        }
        with patch(
            "illusion.auth.copilot._request_json", side_effect=[first, second]
        ) as mock_request:
            assert auth.resolve_auto("a") == ("gpt-5.2", "sess-1")
            assert auth.resolve_auto("a") == ("gpt-5.3", "sess-2")
        assert mock_request.call_count == 2

    def test_incomplete_response_returns_none(self, tmp_path):
        """响应缺字段返回 None（不缓存）"""
        auth = _make_authed_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json", return_value={"session_token": ""}
        ):
            assert auth.resolve_auto("a") is None
        assert auth._auto_route is None

    def test_network_failure_returns_none(self, tmp_path):
        """网络异常返回 None（不抛出）"""
        auth = _make_authed_auth(tmp_path)
        exc = urllib.error.URLError("boom")
        with patch("illusion.auth.copilot._request_json", side_effect=exc):
            assert auth.resolve_auto("a") is None

    def test_make_auto_resolver_returns_headers(self, tmp_path):
        """resolver 从请求消息提取提示并返回会话头"""
        auth = _make_auth(tmp_path)
        with patch.object(auth, "resolve_auto", return_value=("gpt-5.2", "sess-1")) as mock_resolve:
            request = MagicMock()
            request.messages = [
                ConversationMessage(
                    role="user",
                    content=[
                        TextBlock(text="描述这张图"),
                        MediaBlock(
                            file_path="/tmp/a.png",
                            media_type="image/png",
                            data="aGVsbG8=",
                        ),
                    ],
                )
            ]
            resolved = asyncio.run(auth.make_auto_resolver()(request))
        assert resolved == ("gpt-5.2", {"Copilot-Session-Token": "sess-1"})
        mock_resolve.assert_called_once_with("描述这张图", True)

    def test_make_auto_resolver_raises_with_reason(self, tmp_path):
        """路由失败时 resolver 抛出带原因的异常（客户端转 RequestFailure 透出）"""
        auth = _make_auth(tmp_path)
        with patch.object(auth, "resolve_auto", return_value=None):
            auth._auto_route_error = "HTTP 400: bad request body"
            request = MagicMock()
            request.messages = []
            with pytest.raises(RuntimeError, match="HTTP 400"):
                asyncio.run(auth.make_auto_resolver()(request))


class TestExtractAutoPrompt:
    """auto 路由提示提取测试"""

    def test_uses_last_user_message(self):
        """取最后一条 user 消息的文本与图片标记"""
        messages = [
            ConversationMessage(role="user", content=[TextBlock(text="旧消息")]),
            ConversationMessage(role="assistant", content=[TextBlock(text="回复")]),
            ConversationMessage(
                role="user",
                content=[
                    TextBlock(text="第一行"),
                    TextBlock(text="第二行"),
                    MediaBlock(file_path="/tmp/x.png", media_type="image/png", data="aGk="),
                ],
            ),
        ]
        prompt, has_image = _extract_auto_prompt(messages)
        assert prompt == "第一行\n第二行"
        assert has_image is True

    def test_no_user_message(self):
        """无用户消息时返回空提示（服务端按默认策略选模型）"""
        assert _extract_auto_prompt([]) == ("", False)
        messages = [ConversationMessage(role="assistant", content=[TextBlock(text="x")])]
        assert _extract_auto_prompt(messages) == ("", False)

    def test_non_image_media_not_marked(self):
        """非图片媒体不计入 has_image"""
        messages = [
            ConversationMessage(
                role="user",
                content=[
                    MediaBlock(file_path="/tmp/x.mp4", media_type="video/mp4", data="aGk="),
                ],
            )
        ]
        _, has_image = _extract_auto_prompt(messages)
        assert has_image is False


class TestClientAutoDispatch:
    """OpenAI 客户端 auto 模型分流测试"""

    def _make_client(self, resolver):
        from illusion.api.openai_client import OpenAICompatibleClient

        return OpenAICompatibleClient(
            api_key="copilot-jwt",
            base_url="https://api.example.test",
            model_resolver=resolver,
        )

    def test_auto_model_resolved_before_request(self, monkeypatch):
        """model=auto：解析为实际模型并注入会话头，SDK 收到替换后的模型"""
        from illusion.api.client import ApiMessageRequest

        captured: dict[str, Any] = {}

        async def fake_stream_once(self, request, *, extra_headers=None, force_responses=False, **kwargs):
            captured["model"] = request.model
            captured["extra_headers"] = extra_headers
            if False:  # pragma: no cover - 空生成器
                yield None

        from illusion.api.openai_client import OpenAICompatibleClient

        monkeypatch.setattr(OpenAICompatibleClient, "_stream_once", fake_stream_once)

        async def resolver(request):
            return "gpt-5.2", {"Copilot-Session-Token": "sess-1"}

        client = self._make_client(resolver)
        request = ApiMessageRequest(
            model="auto",
            messages=[ConversationMessage(role="user", content=[TextBlock(text="hi")])],
        )

        async def run():
            async for _ in client.stream_message(request):
                pass

        asyncio.run(run())
        assert captured["model"] == "gpt-5.2"
        assert captured["extra_headers"] == {"Copilot-Session-Token": "sess-1"}

    def test_auto_resolution_failure_raises_clear_error(self, monkeypatch):
        """路由失败：抛出明确错误而非把 auto 原样发送"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.errors import RequestFailure

        async def resolver(request):
            return None

        client = self._make_client(resolver)
        request = ApiMessageRequest(model="auto", messages=[])
        with pytest.raises(RequestFailure, match="auto"):
            asyncio.run(_consume(client.stream_message(request)))

    def test_auto_resolver_exception_becomes_request_failure(self, monkeypatch):
        """resolver 抛出的具体原因（如 HTTP 400 响应体）透传到请求错误"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.errors import RequestFailure

        async def resolver(request):
            raise RuntimeError("HTTP 400: unsupported api version")

        client = self._make_client(resolver)
        request = ApiMessageRequest(model="auto", messages=[])
        with pytest.raises(RequestFailure, match="HTTP 400"):
            asyncio.run(_consume(client.stream_message(request)))

    def test_concrete_model_skips_resolver(self, monkeypatch):
        """具体模型名不触发 resolver，header 保持为空"""
        from illusion.api.client import ApiMessageRequest

        called = {"n": 0}
        captured: dict[str, Any] = {}

        async def resolver(request):
            called["n"] += 1
            return "unexpected", {}

        async def fake_stream_once(self, request, *, extra_headers=None, force_responses=False, **kwargs):
            captured["model"] = request.model
            captured["extra_headers"] = extra_headers
            if False:  # pragma: no cover
                yield None

        from illusion.api.openai_client import OpenAICompatibleClient

        monkeypatch.setattr(OpenAICompatibleClient, "_stream_once", fake_stream_once)
        client = self._make_client(resolver)
        request = ApiMessageRequest(model="gpt-5.2", messages=[])
        asyncio.run(_consume(client.stream_message(request)))
        assert called["n"] == 0
        assert captured["model"] == "gpt-5.2"
        assert captured["extra_headers"] is None


async def _consume(agen) -> None:
    """消费异步生成器至结束"""
    async for _ in agen:
        pass


class TestPollOnceResilience:
    """poll_once 授权完成链路鲁棒性测试

    回归背景：GitHub token 到手后的增强信息查询（/user、权益、短期
    token）遇到网络/风控异常时，旧实现让异常冒出 poll 请求（前端 500
    后静默继续轮询），界面永远停留在"正在等待授权完成"。
    """

    def _make_auth(self, tmp_path) -> CopilotAuth:
        auth = CopilotAuth()
        auth._storage_path = tmp_path / "copilot_auth.json"
        auth._data = auth._load()
        return auth

    def _reset_poll_state(self):
        from illusion.auth import copilot as copilot_mod

        copilot_mod._POLL_STATE.clear()

    def test_user_lookup_failure_does_not_block_success(self, tmp_path):
        """/user 查询失败（风控/网络）不阻断授权成功"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 403, "rate limited", None, None)  # type: ignore[arg-type]

        def fake_request(url, **kwargs):
            if url.endswith("/login/oauth/access_token"):
                return {"access_token": "gho_x"}
            if url.endswith("/user"):
                raise exc
            if url.endswith("/copilot_internal/user"):
                return {"chat_enabled": True}
            if url.endswith("/copilot_internal/v2/token"):
                return {"token": "copilot-jwt", "expires_at": int(time.time()) + 1500, "refresh_in": 1500}
            raise AssertionError(f"unexpected url: {url}")

        with patch("illusion.auth.copilot._request_json", side_effect=fake_request):
            result = auth.poll_once("dev-x", "github.com")
        assert result["status"] == "success"
        assert auth._data.github_token == "gho_x"
        assert auth._data.user_login == ""
        copilot_mod._POLL_STATE.clear()

    def test_copilot_token_network_error_does_not_block_success(self, tmp_path):
        """短期 token 换取网络异常：授权保留（首次请求前重试）"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)

        def fake_request(url, **kwargs):
            if url.endswith("/login/oauth/access_token"):
                return {"access_token": "gho_x"}
            if url.endswith("/user"):
                return {"login": "octocat", "id": 1}
            if url.endswith("/copilot_internal/user"):
                return {"chat_enabled": True}
            if url.endswith("/copilot_internal/v2/token"):
                raise urllib.error.URLError("boom")
            raise AssertionError(f"unexpected url: {url}")

        with patch("illusion.auth.copilot._request_json", side_effect=fake_request):
            result = auth.poll_once("dev-y", "github.com")
        assert result["status"] == "success"
        assert auth._data.github_token == "gho_x"
        assert auth._data.copilot_token == ""
        copilot_mod._POLL_STATE.clear()

    def test_token_rejected_still_fails(self, tmp_path):
        """明确拒绝（401）仍让授权失败"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 401, "bad credentials", None, None)  # type: ignore[arg-type]

        def fake_request(url, **kwargs):
            if url.endswith("/login/oauth/access_token"):
                return {"access_token": "gho_x"}
            if url.endswith("/user"):
                return {"login": "octocat"}
            if url.endswith("/copilot_internal/user"):
                return {"chat_enabled": True}
            if url.endswith("/copilot_internal/v2/token"):
                raise exc
            raise AssertionError(f"unexpected url: {url}")

        with patch("illusion.auth.copilot._request_json", side_effect=fake_request):
            result = auth.poll_once("dev-z", "github.com")
        assert result["status"] == "failed"
        copilot_mod._POLL_STATE.clear()

    def test_terminal_result_is_idempotent(self, tmp_path):
        """终态缓存：重复查询同一 device code 幂等返回，不再请求 GitHub"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)
        calls = {"n": 0}

        def fake_request(url, **kwargs):
            calls["n"] += 1
            if url.endswith("/login/oauth/access_token"):
                return {"access_token": "gho_x"}
            if url.endswith("/user"):
                return {"login": "octocat"}
            if url.endswith("/copilot_internal/user"):
                return {"chat_enabled": True}
            if url.endswith("/copilot_internal/v2/token"):
                return {"token": "t", "expires_at": int(time.time()) + 1500, "refresh_in": 1500}
            raise AssertionError(f"unexpected url: {url}")

        with patch("illusion.auth.copilot._request_json", side_effect=fake_request):
            first = auth.poll_once("dev-idem", "github.com")
            second = auth.poll_once("dev-idem", "github.com")
        assert first["status"] == "success"
        assert second["status"] == "success"
        # 第二次不再产生任何网络调用（幂等缓存）
        assert calls["n"] == 4  # token + user + copilot_user + v2/token
        copilot_mod._POLL_STATE.clear()

    def test_inflight_returns_pending(self, tmp_path):
        """进行中（并发查询）返回 pending，不重复消费 device code"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)
        copilot_mod._POLL_STATE["dev-inflight"] = {"status": "inflight", "started_at": time.time()}
        with patch("illusion.auth.copilot._request_json") as mock_request:
            result = auth.poll_once("dev-inflight", "github.com")
        assert result["status"] == "pending"
        assert mock_request.call_count == 0
        copilot_mod._POLL_STATE.clear()

    def test_pending_not_cached(self, tmp_path):
        """authorization_pending 不缓存：后续查询继续请求 GitHub"""
        from illusion.auth import copilot as copilot_mod

        self._reset_poll_state()
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            return_value={"error": "authorization_pending"},
        ) as mock_request:
            assert auth.poll_once("dev-p", "github.com")["status"] == "pending"
            assert auth.poll_once("dev-p", "github.com")["status"] == "pending"
        assert mock_request.call_count == 2
        assert "dev-p" not in copilot_mod._POLL_STATE


class TestResponsesOnlyModelFallback:
    """模型仅开放 Responses API 时的自动回退测试

    回归背景：Copilot auto 路由可能选中仅开放 Responses API 的新模型
    （如 gpt-6-luna），以 chat/completions 调用返回 400
    unsupported_api_for_model，需自动回退 Responses 路径并记忆该模型。
    """

    def _make_client(self):
        from illusion.api.openai_client import OpenAICompatibleClient

        return OpenAICompatibleClient(api_key="copilot-jwt", base_url="https://api.example.test")

    def _install_fake_chat(self, client, exc: Exception):
        from types import SimpleNamespace

        class _FakeCompletions:
            def __init__(self):
                self.calls = 0

            async def create(self, **kwargs):
                self.calls += 1
                raise exc

        fake = _FakeCompletions()
        client._client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
        return fake

    def test_chat_unsupported_falls_back_to_responses(self, monkeypatch):
        """chat/completions 400 unsupported_api_for_model → 回退 Responses"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.openai_client import OpenAICompatibleClient

        responses_calls: list[str] = []

        async def fake_responses(self, request, openai_messages, openai_tools, *, extra_headers=None, **kwargs):
            responses_calls.append(request.model)
            if False:  # pragma: no cover
                yield None

        monkeypatch.setattr(
            OpenAICompatibleClient, "_stream_via_responses_api", fake_responses
        )
        client = self._make_client()
        err = RuntimeError(
            'Error code: 400 - {"error": {"message": \'model "gpt-6-luna" is not '
            'accessible via the /chat/completions endpoint\', "code": '
            '"unsupported_api_for_model"}}'
        )
        fake_chat = self._install_fake_chat(client, err)

        request = ApiMessageRequest(model="gpt-6-luna", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        asyncio.run(run())
        assert fake_chat.calls == 1
        assert responses_calls == ["gpt-6-luna"]
        assert "gpt-6-luna" in client._responses_only_models

        # 第二次请求同模型：直接走 Responses，不再尝试 chat/completions
        asyncio.run(run())
        assert fake_chat.calls == 1
        assert responses_calls == ["gpt-6-luna", "gpt-6-luna"]

    def test_other_bad_request_not_falling_back(self, monkeypatch):
        """普通 400 不触发 Responses 回退"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.openai_client import OpenAICompatibleClient

        responses_calls: list[str] = []

        async def fake_responses(self, request, openai_messages, openai_tools, *, extra_headers=None, **kwargs):
            responses_calls.append(request.model)
            if False:  # pragma: no cover
                yield None

        monkeypatch.setattr(
            OpenAICompatibleClient, "_stream_via_responses_api", fake_responses
        )
        client = self._make_client()
        self._install_fake_chat(client, RuntimeError("Error code: 400 - invalid api key"))

        request = ApiMessageRequest(model="gpt-5.2", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        from illusion.api.errors import RequestFailure

        with pytest.raises(RequestFailure):
            asyncio.run(run())
        assert responses_calls == []
        assert client._responses_only_models == set()


class TestGptNameDispatch:
    """gpt 模型名直接走 Responses API 的分流测试

    Copilot 的 gpt 新模型仅在 Responses 端点开放；构建方以
    gpt_models_use_responses 开关启用按名字前馈，避免"先试 chat 再回退"
    的固定延迟。普通 OpenAI 兼容端点不启用该开关，gpt 模型仍走 chat。
    """

    def _install_fakes(self, client, monkeypatch):
        from types import SimpleNamespace

        responses_calls: list[str] = []

        async def fake_responses(self, request, openai_messages, openai_tools, *, extra_headers=None, **kwargs):
            responses_calls.append(request.model)
            if False:  # pragma: no cover
                yield None

        monkeypatch.setattr(type(client), "_stream_via_responses_api", fake_responses)

        class _FakeCompletions:
            def __init__(self):
                self.calls = 0

            async def create(self, **kwargs):
                self.calls += 1
                raise RuntimeError("chat/completions should not be used")

        completions = _FakeCompletions()
        client._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        return responses_calls, completions

    def test_enabled_gpt_model_goes_straight_to_responses(self, monkeypatch):
        """启用开关：gpt 模型直接 Responses，chat 一次都不调用"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.openai_client import OpenAICompatibleClient

        client = OpenAICompatibleClient(
            api_key="k", base_url="https://api.example.test", gpt_models_use_responses=True
        )
        responses_calls, completions = self._install_fakes(client, monkeypatch)
        request = ApiMessageRequest(model="gpt-6-luna", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        asyncio.run(run())
        assert completions.calls == 0
        assert responses_calls == ["gpt-6-luna"]

    def test_enabled_non_gpt_model_keeps_chat(self, monkeypatch):
        """启用开关：非 gpt 模型仍走 chat/completions"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.errors import RequestFailure
        from illusion.api.openai_client import OpenAICompatibleClient

        client = OpenAICompatibleClient(
            api_key="k", base_url="https://api.example.test", gpt_models_use_responses=True
        )
        responses_calls, completions = self._install_fakes(client, monkeypatch)
        request = ApiMessageRequest(model="claude-sonnet-4-6", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        with pytest.raises(RequestFailure):
            asyncio.run(run())
        assert completions.calls == 1
        assert responses_calls == []

    def test_plain_openai_env_gpt_model_keeps_chat(self, monkeypatch):
        """默认关闭开关（普通 OpenAI 兼容 env）：gpt 模型仍走 chat"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.errors import RequestFailure
        from illusion.api.openai_client import OpenAICompatibleClient

        client = OpenAICompatibleClient(api_key="k", base_url="https://api.example.test")
        responses_calls, completions = self._install_fakes(client, monkeypatch)
        request = ApiMessageRequest(model="gpt-4o", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        with pytest.raises(RequestFailure):
            asyncio.run(run())
        assert completions.calls == 1
        assert responses_calls == []

    def test_codex_name_covered_by_switch(self, monkeypatch):
        """开关启用时 codex 命名的 gpt 模型（gpt-5-codex）同样走 Responses"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.openai_client import OpenAICompatibleClient

        client = OpenAICompatibleClient(
            api_key="k", base_url="https://api.example.test", gpt_models_use_responses=True
        )
        responses_calls, completions = self._install_fakes(client, monkeypatch)
        request = ApiMessageRequest(model="gpt-5-codex", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        asyncio.run(run())
        assert completions.calls == 0
        assert responses_calls == ["gpt-5-codex"]

    def test_codex_name_without_switch_uses_chat(self, monkeypatch):
        """默认关闭开关：codex 名字不再无条件走 Responses（专用 CodexApiClient
        承担 codex 认证，本客户端不做无依据的按名特判）"""
        from illusion.api.client import ApiMessageRequest
        from illusion.api.errors import RequestFailure
        from illusion.api.openai_client import OpenAICompatibleClient

        client = OpenAICompatibleClient(api_key="k", base_url="https://api.example.test")
        responses_calls, completions = self._install_fakes(client, monkeypatch)
        request = ApiMessageRequest(model="codex-mini", messages=[])

        async def run():
            async for _ in client.stream_message(request):
                pass

        with pytest.raises(RequestFailure):
            asyncio.run(run())
        assert completions.calls == 1
        assert responses_calls == []
