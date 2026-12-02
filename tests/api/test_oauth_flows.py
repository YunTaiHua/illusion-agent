"""Codex / Copilot OAuth 认证流程测试模块

本模块提供 OAuth 认证流程的单元测试，包括：
- Codex PKCE 生成与浏览器流程状态机
- 设备码 poll_once 非阻塞状态映射
- Copilot 企业域名规范化与端点推导
- Copilot 订阅权益校验（soft fail）与 API 基址优先级
"""

from __future__ import annotations

import base64
import hashlib
import urllib.error
from unittest.mock import patch

import pytest

from illusion.auth.codex_oauth import (
    CodexOAuth,
    _generate_pkce,
)
from illusion.auth.copilot import (
    CopilotAuth,
    copilot_api_headers,
    copilot_extra_headers,
    github_api_host,
    normalize_github_domain,
)


@pytest.fixture(autouse=True)
def _reset_copilot_poll_state():
    """隔离 copilot 模块级设备码轮询状态（_POLL_STATE 为进程级幂等缓存）"""
    from illusion.auth import copilot as copilot_mod

    copilot_mod._POLL_STATE.clear()
    yield
    copilot_mod._POLL_STATE.clear()


class TestCodexPkce:
    """Codex PKCE 生成测试"""

    def test_verifier_length_and_charset(self):
        """verifier 为 43 字符且仅含官方允许字符集"""
        verifier, _ = _generate_pkce()
        assert len(verifier) == 43
        allowed = set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
        )
        assert set(verifier) <= allowed

    def test_challenge_is_s256_of_verifier(self):
        """challenge 为 base64url(sha256(verifier)) 且无 padding"""
        verifier, challenge = _generate_pkce()
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        assert challenge == expected
        assert "=" not in challenge

    def test_two_calls_differ(self):
        """两次生成结果不同（随机性）"""
        v1, c1 = _generate_pkce()
        v2, c2 = _generate_pkce()
        assert (v1, c1) != (v2, c2)


class TestCodexPollOnce:
    """Codex 设备码 poll_once 状态映射测试"""

    def _make_auth(self, tmp_path) -> CodexOAuth:
        """构造指向临时配置目录的 CodexOAuth 实例"""
        auth = CodexOAuth()
        auth._storage_path = tmp_path / "codex_oauth_auth.json"
        auth._data = auth._load()
        return auth

    def test_http_403_maps_to_pending(self, tmp_path):
        """403（用户尚未授权）映射为 pending"""
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 403, "Forbidden", None, None)  # type: ignore[arg-type]
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1")
        assert result == {"status": "pending"}

    def test_http_404_maps_to_pending(self, tmp_path):
        """404 映射为 pending"""
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 404, "Not Found", None, None)  # type: ignore[arg-type]
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1")
        assert result["status"] == "pending"

    def test_http_410_maps_to_expired(self, tmp_path):
        """410（设备码过期）映射为 failed"""
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 410, "Gone", None, None)  # type: ignore[arg-type]
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1")
        assert result["status"] == "failed"
        assert result["error"]

    def test_http_5xx_maps_to_pending(self, tmp_path):
        """服务端 5xx 瞬时错误映射为 pending（前端轮询次数兜底）"""
        auth = self._make_auth(tmp_path)
        exc = urllib.error.HTTPError("url", 502, "Bad Gateway", None, None)  # type: ignore[arg-type]
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1")
        assert result["status"] == "pending"

    def test_incomplete_response_is_pending(self, tmp_path):
        """响应缺少 authorization_code 时视为未授权"""
        auth = self._make_auth(tmp_path)
        with patch("illusion.auth.codex_oauth._request_json", return_value={"foo": "bar"}):
            result = auth.poll_once("dev-1")
        assert result["status"] == "pending"

    def test_exchange_failure_maps_to_failed(self, tmp_path):
        """token 交换失败映射为 failed 并携带原因"""
        auth = self._make_auth(tmp_path)
        payload = {"authorization_code": "code", "code_verifier": "verifier"}
        with (
            patch("illusion.auth.codex_oauth._request_json", return_value=payload),
            patch.object(
                auth,
                "_exchange_code_for_tokens",
                side_effect=RuntimeError("Token 交换失败"),
            ),
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "failed"
        assert "Token 交换失败" in result["error"]


class TestCodexBrowserFlow:
    """Codex 浏览器登录流程状态机测试"""

    def test_start_and_cancel(self, tmp_path):
        """启动流程返回 authorize_url/state，取消后状态查询返回 failed"""
        auth = CodexOAuth()
        auth._storage_path = tmp_path / "codex_oauth_auth.json"
        auth._data = auth._load()
        flow = auth.start_browser_flow()
        try:
            assert flow["method"] == "browser"
            assert flow["authorize_url"].startswith("https://auth.openai.com/oauth/authorize?")
            assert "code_challenge_method=S256" in flow["authorize_url"]
            assert flow["state"]
            status = auth.check_browser_flow(flow["state"])
            assert status["status"] == "pending"
        finally:
            auth.cancel_browser_flow(flow["state"])
        status = auth.check_browser_flow(flow["state"])
        assert status["status"] == "failed"

    def test_unknown_state_fails(self, tmp_path):
        """未知 state 返回 failed（不抛异常）"""
        auth = CodexOAuth()
        auth._storage_path = tmp_path / "codex_oauth_auth.json"
        auth._data = auth._load()
        result = auth.check_browser_flow("no-such-state")
        assert result["status"] == "failed"
        assert result["error"]


class TestCopilotDomain:
    """Copilot 企业域名规范化与端点推导测试"""

    def test_normalize_strips_protocol_and_slash(self):
        """剥离 https:// 前缀与尾部斜杠"""
        assert normalize_github_domain("https://company.ghe.com/") == "company.ghe.com"
        assert normalize_github_domain("http://github.company.com") == "github.company.com"
        assert normalize_github_domain("  company.ghe.com  ") == "company.ghe.com"

    def test_normalize_empty(self):
        """空输入返回空串（回落 github.com）"""
        assert normalize_github_domain("") == ""
        assert normalize_github_domain("https://") == ""

    def test_api_host_public(self):
        """github.com 用官方 api.github.com"""
        assert github_api_host("github.com") == "api.github.com"

    def test_api_host_enterprise(self):
        """企业域名推导 api.{domain}"""
        assert github_api_host("company.ghe.com") == "api.company.ghe.com"

    def test_api_host_empty_falls_back_public(self):
        """空域名回落 api.github.com"""
        assert github_api_host("") == "api.github.com"


class TestCopilotPollOnce:
    """Copilot 设备码 poll_once 状态映射测试"""

    def _make_auth(self, tmp_path) -> CopilotAuth:
        """构造指向临时配置目录的 CopilotAuth 实例"""
        auth = CopilotAuth()
        auth._storage_path = tmp_path / "copilot_auth.json"
        auth._data = auth._load()
        return auth

    def test_authorization_pending(self, tmp_path):
        """authorization_pending 映射为 pending"""
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            return_value={"error": "authorization_pending"},
        ):
            result = auth.poll_once("dev-1")
        assert result == {"status": "pending"}

    def test_slow_down_signals_retry_backoff(self, tmp_path):
        """slow_down 映射为 pending 并携带 slow_down 标记（阻塞轮询据此放大间隔）"""
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            return_value={"error": "slow_down"},
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "pending"
        assert result.get("slow_down") is True

    def test_expired_token(self, tmp_path):
        """expired_token 映射为 failed"""
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            return_value={"error": "expired_token"},
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "failed"

    def test_access_denied(self, tmp_path):
        """access_denied 映射为 failed"""
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            return_value={"error": "access_denied"},
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "failed"

    def test_success_completes_auth(self, tmp_path):
        """拿到 access_token 后完成订阅校验与 token 换取"""
        auth = self._make_auth(tmp_path)
        token_payload = {
            "token": "copilot-jwt",
            "expires_at": 9999999999,
            "refresh_in": 1500,
        }
        user_payload = {"login": "octocat", "id": 1}
        copilot_user_payload = {
            "login": "octocat",
            "chat_enabled": True,
            "endpoints": {"api": "https://api.business.githubcopilot.com/"},
        }
        with (
            patch(
                "illusion.auth.copilot._request_json",
                side_effect=[
                    {"access_token": "gh-token"},   # 设备码 token 端点
                    user_payload,                    # /user 用户信息
                    copilot_user_payload,            # copilot_internal/user 权益
                    token_payload,                   # copilot_internal/v2/token
                ],
            ) as mock_request,
        ):
            result = auth.poll_once("dev-1", "company.ghe.com")
        assert result["status"] == "success"
        # 校验端点跟随部署域名：token 交换走 api.company.ghe.com
        token_call = mock_request.call_args_list[3]
        assert "api.company.ghe.com/copilot_internal/v2/token" in token_call.args[0]
        # 权威 API 基址已落盘（尾部斜杠剥离）
        assert auth.get_api_base_url() == "https://api.business.githubcopilot.com"
        # 企业域名已记录
        assert auth._data.enterprise_url == "company.ghe.com"

    def test_entitlement_denied(self, tmp_path):
        """chat_enabled=false 明确拒绝（未订阅）"""
        auth = self._make_auth(tmp_path)
        with patch(
            "illusion.auth.copilot._request_json",
            side_effect=[
                {"access_token": "gh-token"},
                {"login": "octocat"},
                {"login": "octocat", "chat_enabled": False},
            ],
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "failed"
        assert "订阅" in result["error"]

    def test_entitlement_lookup_failure_does_not_block(self, tmp_path):
        """权益查询网络故障不阻断登录（soft fail：查询失败不拒绝登录）"""
        auth = self._make_auth(tmp_path)
        token_payload = {"token": "copilot-jwt", "expires_at": 9999999999, "refresh_in": 1500}
        exc = urllib.error.HTTPError("url", 500, "oops", None, None)  # type: ignore[arg-type]
        with patch(
            "illusion.auth.copilot._request_json",
            side_effect=[
                {"access_token": "gh-token"},
                {"login": "octocat"},
                exc,
                token_payload,
            ],
        ):
            result = auth.poll_once("dev-1")
        assert result["status"] == "success"


class TestCopilotApiBaseUrl:
    """Copilot API 基址优先级测试"""

    def _make_auth(self, tmp_path) -> CopilotAuth:
        """构造指向临时配置目录的 CopilotAuth 实例"""
        auth = CopilotAuth()
        auth._storage_path = tmp_path / "copilot_auth.json"
        auth._data = auth._load()
        return auth

    def test_default_public(self, tmp_path):
        """无企业信息时使用官方默认基址"""
        auth = self._make_auth(tmp_path)
        assert auth.get_api_base_url() == "https://api.githubcopilot.com"

    def test_enterprise_derivation(self, tmp_path):
        """企业域名推导 copilot-api.{domain}"""
        auth = self._make_auth(tmp_path)
        auth._data.enterprise_url = "company.ghe.com"
        assert auth.get_api_base_url() == "https://copilot-api.company.ghe.com"

    def test_authoritative_endpoint_wins(self, tmp_path):
        """endpoints.api 权威端点优先于域名推导"""
        auth = self._make_auth(tmp_path)
        auth._data.enterprise_url = "company.ghe.com"
        auth._data.api_endpoint = "https://special.endpoint.example"
        assert auth.get_api_base_url() == "https://special.endpoint.example"


class TestCopilotHeaders:
    """Copilot 请求头测试（回归保护）"""

    def test_api_headers_include_auth(self):
        """API 请求头包含 Bearer Authorization 与编辑器标识"""
        headers = copilot_api_headers("tok")
        assert headers["Authorization"] == "Bearer tok"
        assert headers["copilot-integration-id"]

    def test_extra_headers_exclude_auth(self):
        """客户端创建用额外请求头不含 Authorization"""
        headers = copilot_extra_headers()
        assert "Authorization" not in headers
        assert headers["editor-version"]


class TestCodexRefreshExpiry:
    """Codex refresh_token 失效映射测试"""

    def test_refresh_401_maps_to_relogin(self, tmp_path):
        """刷新 401 报"登录已过期"，提示重新登录"""
        auth = CodexOAuth()
        auth._storage_path = tmp_path / "codex_oauth_auth.json"
        auth._data = auth._load()
        from illusion.auth.codex_oauth import CodexAccountData

        auth._data.accounts = [
            CodexAccountData(account_id="acc-1", refresh_token="rt-1")
        ]
        exc = urllib.error.HTTPError("url", 401, "Unauthorized", None, None)  # type: ignore[arg-type]
        with (
            patch("illusion.auth.codex_oauth._request_json", side_effect=exc),
            pytest.raises(RuntimeError, match="重新登录"),
        ):
            auth._refresh_token("acc-1")


class TestReadFilePayloadClassification:
    """文件预览载荷分类测试（扩展名优先于 NUL 嗅探）

    回归背景：最小 PDF 头部为纯 ASCII（无 NUL 字节），旧逻辑先做 NUL
    嗅探再分类，导致 PDF 走文本路径、前端拿不到 base64 载荷。
    """

    def test_ascii_pdf_returns_base64_payload(self, tmp_path):
        """无 NUL 字节的 PDF 仍按扩展名走 base64 载荷路径"""
        from illusion.ui.web.ws_web_api import _read_file_payload

        pdf = tmp_path / "sample.pdf"
        pdf.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF")
        payload = _read_file_payload(pdf, "sample.pdf")
        assert payload["kind"] == "pdf"
        assert payload["binary"] is True
        assert payload["mime"] == "application/pdf"
        assert payload["data_b64"]
        assert payload.get("error", True)

    def test_real_binary_png_returns_base64_payload(self, tmp_path):
        """含 NUL 的 PNG 正常走 base64 载荷路径"""
        from illusion.ui.web.ws_web_api import _read_file_payload

        png = tmp_path / "s.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary\x00data")
        payload = _read_file_payload(png, "s.png")
        assert payload["kind"] == "image"
        assert payload["data_b64"]

    def test_unknown_binary_stays_hint_only(self, tmp_path):
        """不可渲染二进制仅返回提示（无载荷）"""
        from illusion.ui.web.ws_web_api import _read_file_payload

        blob = tmp_path / "blob.bin"
        blob.write_bytes(b"\x00\x01\x02unknown")
        payload = _read_file_payload(blob, "blob.bin")
        assert payload["binary"] is True
        assert "data_b64" not in payload
        assert payload["content"] == ""

    def test_text_file_unchanged(self, tmp_path):
        """文本文件保持原有 content 载荷"""
        from illusion.ui.web.ws_web_api import _read_file_payload

        txt = tmp_path / "a.md"
        txt.write_text("# 标题\n正文", encoding="utf-8")
        payload = _read_file_payload(txt, "a.md")
        assert payload["binary"] is False
        assert payload["content"].startswith("# 标题")
        assert payload["kind"] == "markdown"

    def test_oversize_binary_reports_too_large(self, tmp_path, monkeypatch):
        """超过上限的可渲染二进制返回 preview_too_large 且不带载荷"""
        import illusion.ui.web.ws_web_api as api_mod
        from illusion.ui.web.ws_web_api import _read_file_payload

        monkeypatch.setattr(api_mod, "_BINARY_PREVIEW_MAX_BYTES", 4)
        pdf = tmp_path / "big.pdf"
        pdf.write_bytes(b"%PDF-too-large-for-preview-cap")
        payload = _read_file_payload(pdf, "big.pdf")
        assert payload["error"] == "preview_too_large"
        assert "data_b64" not in payload


class TestCodexPollOnceBadRequest:
    """poll_once 对 400 响应的分流测试

    回归背景：前端轮询曾漏传 user_code，OpenAI 端点返回 400 并直接
    中断登录流程；现 400 响应体会被读取用于诊断，且带 pending 语义
    的 400（个别网关）按继续等待处理。
    """

    def _make_auth(self, tmp_path) -> CodexOAuth:
        auth = CodexOAuth()
        auth._storage_path = tmp_path / "codex_oauth_auth.json"
        auth._data = auth._load()
        return auth

    def _http_error(self, code: int, body: bytes) -> urllib.error.HTTPError:
        import io

        return urllib.error.HTTPError("url", code, "err", None, io.BytesIO(body))  # type: ignore[arg-type]

    def test_400_with_pending_body_stays_pending(self, tmp_path):
        """400 + pending 语义按继续等待处理"""
        auth = self._make_auth(tmp_path)
        exc = self._http_error(400, b'{"error": "authorization_pending"}')
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1", "ABCD")
        assert result["status"] == "pending"

    def test_400_with_detail_reports_body(self, tmp_path):
        """400 普通错误：失败信息携带响应体摘要，便于诊断"""
        auth = self._make_auth(tmp_path)
        exc = self._http_error(400, b'{"error": "invalid_user_code"}')
        with patch("illusion.auth.codex_oauth._request_json", side_effect=exc):
            result = auth.poll_once("dev-1", "ABCD")
        assert result["status"] == "failed"
        assert "400" in result["error"]
        assert "invalid_user_code" in result["error"]


class TestRequestJsonRetry:
    """_request_json 瞬态网络错误重试测试"""

    def test_ssl_eof_retried_and_recovers(self, monkeypatch):
        """SSL EOF（URLError）自动重试后成功"""
        import ssl
        from unittest.mock import MagicMock

        from illusion.auth.codex_oauth import _request_json

        monkeypatch.setattr("time.sleep", lambda _s: None)
        ok_response = MagicMock()
        ok_response.read.return_value = b'{"ok": true}'
        ok_response.__enter__ = lambda self: ok_response
        ok_response.__exit__ = lambda self, *a: False

        calls = {"n": 0}

        def fake_urlopen(req, timeout=30, context=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise urllib.error.URLError(
                    ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
                )
            return ok_response

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        result = _request_json("https://example.invalid/api")
        assert result == {"ok": True}
        assert calls["n"] == 3

    def test_http_error_not_retried(self, monkeypatch):
        """HTTP 状态错误不重试，直接抛给调用方分流"""
        from illusion.auth.codex_oauth import _request_json

        calls = {"n": 0}

        def fake_urlopen(req, timeout=30, context=None):
            calls["n"] += 1
            raise urllib.error.HTTPError("url", 400, "Bad Request", None, None)  # type: ignore[arg-type]

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        with pytest.raises(urllib.error.HTTPError):
            _request_json("https://example.invalid/api")
        assert calls["n"] == 1
