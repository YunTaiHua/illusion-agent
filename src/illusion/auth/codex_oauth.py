"""
OpenAI Codex OAuth 认证模块
============================

本模块提供 OpenAI ChatGPT Plus/Pro 订阅的 OAuth 认证流程，支持两种登录方式：

1. **浏览器登录**（browser）：本地启动回调服务器（127.0.0.1:1455，备用 1457），
   生成 PKCE 与 state 后构造授权 URL，用户在浏览器完成授权后回调携带
   authorization_code，自动换取 tokens。
2. **设备码登录**（device code）：请求 device_auth_id + user_code，用户在
   任意设备浏览器访问 https://auth.openai.com/codex/device 输入代码授权，
   本地轮询换取 tokens（适用于后端与浏览器不同机的远程部署）。

认证流程（browser）：
    1. start_browser_flow() → 返回 authorize_url，同时本地回调服务器开始监听
    2. 用户在浏览器完成 ChatGPT 授权，回调携带 code + state
    3. 回调线程校验 state 并换取 access_token + refresh_token + id_token
    4. check_browser_flow(state) 轮询获取最终状态

认证流程（device code）：
    1. start_device_flow() → 返回 device_auth_id 与 user_code
    2. 用户完成授权后，poll_once() 单次非阻塞检查授权结果
    3. 获取 authorization_code + code_verifier 后换取 tokens

Token 生命周期：
    - access_token 仅内存缓存（CodexOAuthData.access_tokens），到期前 60 秒自动
      用 refresh_token 刷新；refresh_token 持久化，服务端轮换时落盘更新。
    - refresh_token 失效（invalid_grant）时报"登录已过期"，需要重新登录。

存储格式：
    ~/.illusion/codex_oauth_auth.json

使用示例：
    >>> from illusion.auth.codex_oauth import CodexOAuth
    >>> auth = CodexOAuth()
    >>> # 设备码流程
    >>> flow = auth.start_device_flow()
    >>> print(f"请在浏览器中访问: {flow['verification_uri']}")
    >>> print(f"输入代码: {flow['user_code']}")
    >>> status = auth.poll_once(flow['device_code'], flow['user_code'])
    >>> # 浏览器流程
    >>> flow = auth.start_browser_flow()
    >>> webbrowser.open(flow['authorize_url'])
    >>> status = auth.check_browser_flow(flow['state'])
    >>> token = auth.get_valid_token()
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import platform
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from illusion.config.paths import get_config_dir

# 模块级日志记录器
log = logging.getLogger(__name__)

# OpenAI Codex OAuth 客户端 ID
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

# OpenAI 端点
_DEVICE_AUTH_USERCODE_URL = "https://auth.openai.com/api/accounts/deviceauth/usercode"
_DEVICE_AUTH_TOKEN_URL = "https://auth.openai.com/api/accounts/deviceauth/token"
_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
_OAUTH_AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
_DEVICE_VERIFICATION_URL = "https://auth.openai.com/codex/device"
_DEVICE_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"

# 浏览器登录：本地回调端口（1455 主端口，1457 备用）
_BROWSER_CALLBACK_PORTS = (1455, 1457)
# 浏览器登录流程有效期（秒）：超时后流程作废，需重新发起
_BROWSER_FLOW_TTL = 600

# JWT 声明路径
JWT_CLAIM_PATH = "https://api.openai.com/auth"

# Token 刷新提前量（秒）
_TOKEN_REFRESH_BUFFER = 60

# 轮询默认间隔和超时
_POLL_INTERVAL = 5
_POLL_TIMEOUT = 900  # 15 分钟

# User-Agent
_CODEX_USER_AGENT = f"illusion-agent ({platform.system().lower()} {platform.machine() or 'unknown'})"

# 授权 scope（offline_access 用于换取 refresh_token）
_OAUTH_SCOPE = "openid profile email offline_access"

# 跨线程共享状态锁：回调服务器线程与轮询/刷新线程并发读写账号数据与落盘
_STATE_LOCK = threading.RLock()


# 模块级 SSL 上下文缓存：优先系统证书库（兼容代理/工具注入的中间人证书），
# 证书加载只做一次
_SSL_CONTEXT: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    """返回（并缓存）复用同一套证书兼容逻辑的 SSL 上下文"""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        try:
            from illusion.utils.http import create_trusted_ssl_context

            _SSL_CONTEXT = create_trusted_ssl_context()
        except (ImportError, OSError):
            _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _request_json(
    url: str,
    *,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    json_data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    retries: int = 2,
) -> dict[str, Any]:
    """发送 HTTP 请求并返回 JSON 响应

    瞬态 TLS/网络错误（如 ``SSL: UNEXPECTED_EOF_WHILE_READING``、连接重置）
    常见于网络抖动与代理/工具拦截，自动重试（0.5s/1s 退避）即可恢复；
    HTTP 状态错误（4xx/5xx）不重试，交由调用方按状态码分流。

    Args:
        url: 请求 URL
        method: HTTP 方法
        data: 表单数据
        json_data: JSON 数据
        headers: 请求头
        timeout: 超时时间（秒）
        retries: 瞬态错误重试次数

    Returns:
        dict[str, Any]: JSON 响应
    """
    req_headers = {
        "Accept": "application/json",
        "User-Agent": _CODEX_USER_AGENT,
    }
    if headers:
        req_headers.update(headers)

    body = None
    if json_data:
        body = json.dumps(json_data).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    elif data:
        body = urllib.parse.urlencode(data).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            with urllib.request.urlopen(
                request, timeout=timeout, context=_ssl_context()
            ) as response:
                result: dict[str, Any] = json.loads(response.read().decode("utf-8"))
                return result
        except urllib.error.HTTPError:
            # 状态码错误不重试（HTTPError 是 URLError 子类，须先捕获）
            raise
        except OSError as exc:
            # URLError / SSLError / TimeoutError 均属 OSError：按瞬态错误退避重试
            last_exc = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
    raise last_exc or RuntimeError("请求失败")


def _generate_pkce() -> tuple[str, str]:
    """生成 PKCE code_verifier 与 code_challenge（S256）

    verifier 从官方允许的字符集随机取 43 个字符（约 256 bit 熵），
    challenge 为 base64url(sha256(verifier))。

    Returns:
        tuple[str, str]: (code_verifier, code_challenge)
    """
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    verifier = "".join(secrets.choice(chars) for _ in range(43))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _build_authorize_url(redirect_uri: str, code_challenge: str, state: str) -> str:
    """构造 OAuth 授权 URL

    Args:
        redirect_uri: 本地回调地址
        code_challenge: PKCE challenge
        state: 防 CSRF 随机 state

    Returns:
        str: 完整授权 URL
    """
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": CODEX_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": _OAUTH_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "state": state,
        "originator": "illusion-agent",
    })
    return f"{_OAUTH_AUTHORIZE_URL}?{params}"


def _callback_page(title: str, body: str, success: bool) -> bytes:
    """生成回调完成页 HTML（用户在浏览器中看到的落地页）

    Args:
        title: 页面标题
        body: 提示正文
        success: 是否成功（决定配色与是否自动关闭）

    Returns:
        bytes: HTML 字节
    """
    color = "#0d8a5f" if success else "#c0392b"
    close_script = (
        "<script>setTimeout(function(){window.close()},2500)</script>" if success else ""
    )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>{title}</title></head>
<body style="font-family:system-ui,sans-serif;display:flex;align-items:center;
justify-content:center;min-height:100vh;margin:0;background:#f6f7f9">
<div style="text-align:center;padding:40px 56px;background:#fff;border-radius:12px;
box-shadow:0 4px 24px rgba(0,0,0,.08)">
<h2 style="color:{color};margin:0 0 12px">{title}</h2>
<p style="color:#555;margin:0">{body}</p>
</div>
</body>{close_script}
</html>"""
    return html.encode("utf-8")


@dataclass
class _BrowserFlow:
    """浏览器登录流程运行时状态（模块级注册表按 state 索引）

    Attributes:
        state: 防 CSRF 随机 state（同时作为注册表键）
        verifier: PKCE code_verifier
        redirect_uri: 本地回调地址
        authorize_url: 完整授权 URL
        server: 本地回调 HTTP 服务器（完成/失败后关闭）
        owner: 发起流程的 CodexOAuth 实例（回调线程经它换取并持久化 tokens）
        status: pending / success / failed
        error: 失败原因（status=failed 时非空）
        created_at: 流程创建时间戳（秒）
    """

    state: str
    verifier: str
    redirect_uri: str
    authorize_url: str
    server: http.server.HTTPServer | None = None
    owner: CodexOAuth | None = None
    status: str = "pending"
    error: str | None = None
    created_at: float = 0.0


# 浏览器登录流程注册表：Web 路由每次请求都会新建 CodexOAuth 实例，
# 流程状态必须挂在模块级才能跨请求检索
_BROWSER_FLOWS: dict[str, _BrowserFlow] = {}


def _finish_browser_flow(flow: _BrowserFlow, status: str, error: str | None = None) -> None:
    """结束浏览器登录流程：记录状态并关闭回调服务器

    Args:
        flow: 流程状态
        status: success / failed
        error: 失败原因
    """
    flow.status = status
    flow.error = error
    server = flow.server
    if server is not None:
        flow.server = None
        # shutdown() 必须在非 serve_forever 线程调用，单独起线程避免死锁
        threading.Thread(target=server.shutdown, daemon=True).start()


def _cleanup_expired_flows() -> None:
    """清理超时失效的浏览器登录流程（过期流程标记失败并关闭服务器）"""
    now = time.time()
    expired = [s for s, f in _BROWSER_FLOWS.items() if now - f.created_at > _BROWSER_FLOW_TTL]
    for state in expired:
        flow = _BROWSER_FLOWS.pop(state, None)
        if flow and flow.status == "pending":
            _finish_browser_flow(flow, "failed", "登录流程已超时，请重新发起")


def _make_callback_handler(
    flow: _BrowserFlow, log_failure: Callable[[str], None] | None = None
) -> type[http.server.BaseHTTPRequestHandler]:
    """为指定流程构造回调请求处理器类

    Args:
        flow: 流程状态（处理器经闭包捕获）
        log_failure: 失败日志回调（可选）

    Returns:
        type[http.server.BaseHTTPRequestHandler]: 处理器类
    """

    class _Handler(http.server.BaseHTTPRequestHandler):
        """本地 OAuth 回调处理器：校验 state 并换取 tokens"""

        def do_GET(self) -> None:  # 命名沿用 BaseHTTPRequestHandler 约定（do_GET 大写）
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/auth/callback":
                self._respond(404, _callback_page("Not Found", "未知回调路径", success=False))
                return
            query = urllib.parse.parse_qs(parsed.query)
            # 授权端点错误直达（用户拒绝授权等）
            error = (query.get("error") or [""])[0]
            if error:
                desc = (query.get("error_description") or [""])[0]
                message = f"{error}: {desc}" if desc else error
                _finish_browser_flow(flow, "failed", message)
                self._respond(200, _callback_page("授权失败", message, success=False))
                return
            code = (query.get("code") or [""])[0]
            state = (query.get("state") or [""])[0]
            if not code:
                _finish_browser_flow(flow, "failed", "回调缺少 authorization_code")
                self._respond(400, _callback_page("授权失败", "回调缺少授权码", success=False))
                return
            if not secrets.compare_digest(state, flow.state):
                # state 不匹配：可能来自其他应用的回调劫持，直接拒绝
                _finish_browser_flow(flow, "failed", "回调 state 校验失败")
                self._respond(400, _callback_page("授权失败", "state 校验失败，请重新发起登录", success=False))
                return
            owner = flow.owner
            if owner is None:
                _finish_browser_flow(flow, "failed", "流程所有者已释放")
                self._respond(500, _callback_page("授权失败", "内部错误，请重新发起登录", success=False))
                return
            try:
                owner._exchange_code_for_tokens(  # 同模块内部协作，直接调用
                    code, flow.verifier, redirect_uri=flow.redirect_uri
                )
            except RuntimeError as exc:
                message = str(exc)
                if log_failure:
                    log_failure(message)
                _finish_browser_flow(flow, "failed", message)
                self._respond(200, _callback_page("授权失败", message, success=False))
                return
            _finish_browser_flow(flow, "success")
            self._respond(200, _callback_page("授权成功", "登录完成，请返回应用继续", success=True))

        def _respond(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            # 静默默认访问日志（每次回调一行 stdout 会污染桌面端 stdout 解析）
            return

    return _Handler


def _extract_account_id(token: str) -> str:
    """从 JWT token 中提取 chatgpt_account_id

    Args:
        token: JWT 访问令牌

    Returns:
        str: 账户 ID，提取失败时返回空字符串
    """
    parts = token.split(".")
    if len(parts) != 3:
        return ""
    try:
        encoded = parts[1]
        padded = encoded + "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ""
    auth = payload.get(JWT_CLAIM_PATH)
    if isinstance(auth, dict):
        return str(auth.get("chatgpt_account_id", "") or "")
    return ""


def _extract_identity_from_tokens(
    access_token: str,
    id_token: str | None = None,
) -> tuple[str | None, str | None]:
    """从 token 中提取 (account_id, email)

    Args:
        access_token: 访问令牌
        id_token: ID 令牌（可选）

    Returns:
        tuple[str | None, str | None]: (account_id, email)
    """
    account_id: str | None = None
    email: str | None = None

    # 优先从 id_token 提取
    if id_token:
        parts = id_token.split(".")
        if len(parts) == 3:
            try:
                encoded = parts[1]
                padded = encoded + "=" * (-len(encoded) % 4)
                payload = json.loads(
                    base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
                )
                # 尝试多种路径获取 account_id
                account_id = (
                    payload.get("chatgpt_account_id")
                    or (payload.get("https://api.openai.com/auth") or {}).get(
                        "chatgpt_account_id"
                    )
                    or (payload.get("organizations", [{}])[0].get("id") if payload.get("organizations") else None)
                )
                email = payload.get("email")
            except (ValueError, UnicodeDecodeError) as exc:
                log.debug("解析 id_token 失败: %s", exc)

    # 回退到 access_token
    if not account_id:
        account_id = _extract_account_id(access_token)

    return account_id, email


@dataclass
class CodexAccountData:
    """Codex 账号数据

    Attributes:
        account_id: chatgpt_account_id
        email: 账号邮箱（如果可获取）
        refresh_token: Refresh Token（持久化）
        authenticated_at: 认证时间戳（秒）
    """

    account_id: str = ""
    email: str | None = None
    refresh_token: str = ""
    authenticated_at: int = 0


@dataclass
class CodexOAuthData:
    """Codex OAuth 认证数据

    Attributes:
        accounts: 账号列表
        default_account_id: 默认账号 ID
        access_tokens: 内存缓存的 access_token（不持久化）
    """

    accounts: list[CodexAccountData] = field(default_factory=list[Any])
    default_account_id: str | None = None
    # 运行时缓存，不持久化
    access_tokens: dict[str, tuple[str, float]] = field(default_factory=dict[str, Any])


class CodexOAuth:
    """OpenAI Codex OAuth 认证管理器

    管理 OpenAI 浏览器/设备码两种登录流程和 access_token 的获取、刷新、持久化。
    """

    def __init__(self) -> None:
        self._storage_path = get_config_dir() / "codex_oauth_auth.json"
        self._data = self._load()

    @property
    def storage_path(self) -> Path:
        """返回存储文件路径"""
        return self._storage_path

    def _load(self) -> CodexOAuthData:
        """从磁盘加载认证数据

        Returns:
            CodexOAuthData: 认证数据
        """
        if not self._storage_path.exists():
            return CodexOAuthData()
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
            accounts = [
                CodexAccountData(
                    account_id=a.get("account_id", ""),
                    email=a.get("email"),
                    refresh_token=a.get("refresh_token", ""),
                    authenticated_at=a.get("authenticated_at", 0),
                )
                for a in raw.get("accounts", [])
            ]
            return CodexOAuthData(
                accounts=accounts,
                default_account_id=raw.get("default_account_id"),
            )
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("加载 Codex OAuth 认证数据失败: %s", exc)
            return CodexOAuthData()

    def _save(self) -> None:
        """保存认证数据到磁盘（跨线程调用，经模块级锁串行化）"""
        with _STATE_LOCK:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "version": 1,
                "accounts": [
                    {
                        "account_id": a.account_id,
                        "email": a.email,
                        "refresh_token": a.refresh_token,
                        "authenticated_at": a.authenticated_at,
                    }
                    for a in self._data.accounts
                ],
                "default_account_id": self._data.default_account_id,
            }
            self._storage_path.write_text(
                json.dumps(data, indent=2) + "\n",
                encoding="utf-8",
            )
            try:
                self._storage_path.chmod(0o600)
            except OSError:
                pass

    def is_authenticated(self) -> bool:
        """检查是否已认证

        Returns:
            bool: 是否已认证
        """
        return len(self._data.accounts) > 0

    def get_status(self) -> dict[str, Any]:
        """获取认证状态

        Returns:
            dict[str, Any]: 认证状态信息
        """
        accounts = []
        for a in self._data.accounts:
            accounts.append({
                "id": a.account_id,
                "login": a.email or f"ChatGPT ({a.account_id[:8]}...)",
                "authenticated_at": a.authenticated_at,
            })
        return {
            "authenticated": self.is_authenticated(),
            "username": self._get_username(),
            "default_account_id": self._data.default_account_id,
            "accounts": accounts,
        }

    def _get_username(self) -> str | None:
        """获取默认账号的用户名

        Returns:
            str | None: 用户名
        """
        if not self._data.accounts:
            return None
        # 优先返回默认账号
        if self._data.default_account_id:
            for a in self._data.accounts:
                if a.account_id == self._data.default_account_id:
                    return a.email or f"ChatGPT ({a.account_id[:8]}...)"
        # 回退到第一个账号
        first = self._data.accounts[0]
        return first.email or f"ChatGPT ({first.account_id[:8]}...)"

    # === 浏览器登录流程（PKCE + 本地回调） ===

    def start_browser_flow(self) -> dict[str, Any]:
        """启动浏览器登录流程：本地回调服务器 + PKCE 授权 URL

        依次尝试 1455/1457 端口绑定本地回调服务器，
        全部占用时报错提示（此时可改用设备码流程）。

        Returns:
            dict[str, Any]: {method, authorize_url, state}

        Raises:
            RuntimeError: 本地回调端口绑定失败
        """
        _cleanup_expired_flows()
        verifier, challenge = _generate_pkce()
        state = secrets.token_urlsafe(24)

        # flow 先建后补：处理器闭包在回调请求到达时才读取 redirect_uri /
        # authorize_url，因此可以先起服务器探测可用端口，再回填两者
        flow = _BrowserFlow(
            state=state,
            verifier=verifier,
            redirect_uri="",
            authorize_url="",
            owner=self,
            created_at=time.time(),
        )

        server: http.server.HTTPServer | None = None
        last_exc: Exception | None = None
        for port in _BROWSER_CALLBACK_PORTS:
            handler_cls = _make_callback_handler(flow)
            try:
                server = http.server.HTTPServer(("127.0.0.1", port), handler_cls)
                flow.redirect_uri = f"http://localhost:{port}/auth/callback"
                break
            except OSError as exc:
                last_exc = exc
                log.warning("回调端口 %d 绑定失败: %s", port, exc)
        if server is None:
            raise RuntimeError(
                f"无法绑定本地回调端口 {_BROWSER_CALLBACK_PORTS}（可能被其他进程占用），"
                f"请释放端口或改用设备码登录: {last_exc}"
            )

        flow.authorize_url = _build_authorize_url(flow.redirect_uri, challenge, state)

        with _STATE_LOCK:
            _BROWSER_FLOWS[state] = flow
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        log.info("Codex 浏览器登录流程已启动（回调 %s）", flow.redirect_uri)
        return {
            "method": "browser",
            "authorize_url": flow.authorize_url,
            "state": state,
        }

    def check_browser_flow(self, state: str) -> dict[str, Any]:
        """查询浏览器登录流程状态（非阻塞）

        Args:
            state: start_browser_flow 返回的 state

        Returns:
            dict[str, Any]: {status: pending|success|failed, error?: str}；
                流程不存在或已过期返回 failed
        """
        flow = _BROWSER_FLOWS.get(state)
        if flow is None:
            return {"status": "failed", "error": "登录流程不存在或已过期，请重新发起"}
        if flow.status == "pending" and time.time() - flow.created_at > _BROWSER_FLOW_TTL:
            _finish_browser_flow(flow, "failed", "登录流程已超时，请重新发起")
        result: dict[str, Any] = {"status": flow.status}
        if flow.error:
            result["error"] = flow.error
        if flow.status != "pending":
            _BROWSER_FLOWS.pop(state, None)
        return result

    def cancel_browser_flow(self, state: str) -> None:
        """取消浏览器登录流程（关闭回调服务器并移除注册）"""
        flow = _BROWSER_FLOWS.pop(state, None)
        if flow:
            _finish_browser_flow(flow, "failed", "已取消")

    # === 设备码登录流程 ===

    def start_device_flow(self) -> dict[str, Any]:
        """启动 OpenAI Device Code 流程

        Returns:
            dict[str, Any]: 包含 device_code、user_code、verification_uri 的字典

        Raises:
            RuntimeError: 设备码请求失败
        """
        log.info("启动 Codex Device Code 流程")
        try:
            data = _request_json(
                _DEVICE_AUTH_USERCODE_URL,
                method="POST",
                json_data={"client_id": CODEX_CLIENT_ID},
            )
        except Exception as exc:
            log.error("Device Code 请求失败: %s", exc)
            raise RuntimeError(f"Device Code 请求失败: {exc}") from exc

        device_auth_id = data.get("device_auth_id", "")
        user_code = data.get("user_code", "")
        expires_in = int(data.get("expires_in", 900))
        interval = int(data.get("interval", 5))

        log.info("获取 Device Code 成功，user_code: %s", user_code)

        return {
            "device_code": device_auth_id,
            "user_code": user_code,
            "verification_uri": _DEVICE_VERIFICATION_URL,
            "expires_in": expires_in,
            "interval": interval + 3,  # 添加安全余量
        }

    def poll_once(self, device_code: str, user_code: str = "") -> dict[str, Any]:
        """单次非阻塞检查设备码授权状态（Web 轮询专用）

        与阻塞式 poll_for_token 不同，本方法只做一次状态检查立即返回，
        由前端按自身节奏轮询——避免 Web 轮询请求在服务端挂起最长 15 分钟
        导致"流程进行一半卡死"。

        Args:
            device_code: device_auth_id
            user_code: 用户代码（与服务端关联授权请求）

        Returns:
            dict[str, Any]: {status: pending|success|failed, error?: str}
        """
        try:
            data = _request_json(
                _DEVICE_AUTH_TOKEN_URL,
                method="POST",
                json_data={
                    "device_auth_id": device_code,
                    "user_code": user_code,
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                # 用户尚未完成授权，继续等待
                return {"status": "pending"}
            if exc.code == 410:
                return {"status": "failed", "error": "设备码已过期，请重新发起登录"}
            if exc.code >= 500:
                # 服务端瞬时故障：按继续等待处理（前端有轮询次数上限兜底）
                log.warning("轮询请求服务端错误: %s", exc)
                return {"status": "pending"}
            # 4xx 文本错误（含 400）：读取响应体辅助诊断；个别网关以
            # 400 + pending 语义表示"授权尚未完成"，按继续等待处理
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except OSError:
                pass
            if "authorization_pending" in body or '"pending"' in body:
                return {"status": "pending"}
            detail = f"HTTP {exc.code}"
            if body:
                detail += f": {body}"
            return {"status": "failed", "error": f"授权查询失败（{detail}）"}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("轮询请求失败: %s", exc)
            return {"status": "pending"}

        authorization_code = data.get("authorization_code")
        code_verifier = data.get("code_verifier")
        if authorization_code and code_verifier:
            try:
                self._exchange_code_for_tokens(
                    authorization_code, code_verifier, redirect_uri=_DEVICE_REDIRECT_URI
                )
            except RuntimeError as exc:
                return {"status": "failed", "error": str(exc)}
            return {"status": "success"}
        return {"status": "pending"}

    def poll_for_token(self, device_code: str, user_code: str = "") -> bool:
        """轮询 Device Code 状态，等待用户完成授权（阻塞式，CLI 专用）

        基于非阻塞 poll_once 循环实现，语义与 Web 端单次检查完全一致。

        Args:
            device_code: device_auth_id
            user_code: 用户代码

        Returns:
            bool: 是否授权成功

        Raises:
            RuntimeError: 授权被拒绝或设备码过期
        """
        log.info("开始轮询 Codex Device Code")
        start_time = time.time()

        while time.time() - start_time < _POLL_TIMEOUT:
            result = self.poll_once(device_code, user_code)
            if result["status"] == "success":
                return True
            if result["status"] == "failed":
                raise RuntimeError(result.get("error") or "授权失败")
            time.sleep(_POLL_INTERVAL)

        raise RuntimeError("设备码轮询超时")

    def _exchange_code_for_tokens(
        self, code: str, code_verifier: str, *, redirect_uri: str = _DEVICE_REDIRECT_URI
    ) -> None:
        """用 authorization_code + code_verifier 换取 tokens

        Args:
            code: 授权码
            code_verifier: 代码验证器
            redirect_uri: 换取 tokens 时回传的回调地址（浏览器流程为本地回调，
                设备码流程为官方 deviceauth/callback）

        Raises:
            RuntimeError: Token 交换失败
        """
        try:
            data = _request_json(
                _OAUTH_TOKEN_URL,
                method="POST",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": CODEX_CLIENT_ID,
                    "code_verifier": code_verifier,
                },
            )
        except Exception as exc:
            raise RuntimeError(f"Token 交换失败: {exc}") from exc

        access_token = data.get("access_token", "")
        refresh_token = data.get("refresh_token", "")
        id_token = data.get("id_token")

        if not access_token:
            raise RuntimeError("Token 响应中缺少 access_token")

        # 提取账号信息
        account_id, email = _extract_identity_from_tokens(access_token, id_token)
        if not account_id:
            raise RuntimeError("无法从 token 中提取 account_id")

        # 计算过期时间
        expires_in = int(data.get("expires_in", 3600))
        expires_at = time.time() + expires_in

        with _STATE_LOCK:
            # 缓存 access_token
            self._data.access_tokens[account_id] = (access_token, expires_at)
            # 添加或更新账号
            self._add_account(account_id, refresh_token, email)

        log.info("Codex OAuth 认证完成，账号: %s", account_id)

    def _add_account(self, account_id: str, refresh_token: str, email: str | None = None) -> None:
        """添加或更新账号（调用方需持有 _STATE_LOCK）

        Args:
            account_id: 账号 ID
            refresh_token: 刷新令牌
            email: 邮箱
        """
        now = int(time.time())

        # 查找现有账号
        for i, a in enumerate(self._data.accounts):
            if a.account_id == account_id:
                # 更新现有账号
                self._data.accounts[i] = CodexAccountData(
                    account_id=account_id,
                    email=email or a.email,
                    refresh_token=refresh_token or a.refresh_token,
                    authenticated_at=now,
                )
                break
        else:
            # 添加新账号
            self._data.accounts.append(
                CodexAccountData(
                    account_id=account_id,
                    email=email,
                    refresh_token=refresh_token,
                    authenticated_at=now,
                )
            )

        # 设置默认账号
        if not self._data.default_account_id:
            self._data.default_account_id = account_id

        self._save()

    def _refresh_token(self, account_id: str) -> str:
        """用 refresh_token 刷新 access_token

        Args:
            account_id: 账号 ID

        Returns:
            str: 新的 access_token

        Raises:
            RuntimeError: 刷新失败（refresh_token 失效时报"登录已过期"）
        """
        # 查找账号
        account = None
        for a in self._data.accounts:
            if a.account_id == account_id:
                account = a
                break

        if not account or not account.refresh_token:
            raise RuntimeError(f"账号 {account_id} 无 refresh_token")

        log.info("刷新账号 %s 的 access_token", account_id)

        try:
            data = _request_json(
                _OAUTH_TOKEN_URL,
                method="POST",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": account.refresh_token,
                    "client_id": CODEX_CLIENT_ID,
                    "scope": "openid profile email",
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403):
                # invalid_grant：refresh_token 已被吊销/轮换失效，只能重新登录。
                # 不自动清除账号数据（用户可能离线多日回来，重新登录即可恢复）。
                raise RuntimeError(
                    "Codex 登录已过期（refresh token 失效），请重新登录"
                ) from exc
            raise RuntimeError(f"Refresh Token 失败: {exc}") from exc
        except Exception as exc:
            raise RuntimeError(f"Refresh Token 失败: {exc}") from exc

        access_token = data.get("access_token", "")
        new_refresh_token = data.get("refresh_token", "")
        expires_in = int(data.get("expires_in", 3600))

        if not access_token:
            raise RuntimeError("Refresh 响应中缺少 access_token")

        with _STATE_LOCK:
            # 更新 refresh_token（如果服务端返回了新的）
            if new_refresh_token and new_refresh_token != account.refresh_token:
                account.refresh_token = new_refresh_token
                self._save()

            # 缓存 access_token
            expires_at = time.time() + expires_in
            self._data.access_tokens[account_id] = (access_token, expires_at)

        return str(access_token)

    def get_valid_token(self, account_id: str | None = None) -> str:
        """获取有效的 access_token，自动刷新

        Args:
            account_id: 账号 ID，默认使用默认账号

        Returns:
            str: 有效的 access_token

        Raises:
            RuntimeError: 未认证或刷新失败
        """
        with _STATE_LOCK:
            if not self._data.accounts:
                raise RuntimeError("未认证，请先运行 'illusion auth login' 选择 Codex")

            # 确定账号 ID
            if not account_id:
                account_id = self._data.default_account_id
            if not account_id:
                account_id = self._data.accounts[0].account_id

            # 检查缓存
            cached = self._data.access_tokens.get(account_id)
            if cached:
                token, expires_at = cached
                if expires_at - time.time() > _TOKEN_REFRESH_BUFFER:
                    return token

        # 刷新 token（锁外执行网络请求，避免长时间占用共享锁）
        return self._refresh_token(account_id)

    def remove_account(self, account_id: str) -> None:
        """移除账号

        Args:
            account_id: 账号 ID
        """
        with _STATE_LOCK:
            self._data.accounts = [a for a in self._data.accounts if a.account_id != account_id]
            self._data.access_tokens.pop(account_id, None)

            # 更新默认账号
            if self._data.default_account_id == account_id:
                self._data.default_account_id = (
                    self._data.accounts[0].account_id if self._data.accounts else None
                )

            self._save()
        log.info("已移除账号: %s", account_id)

    def set_default_account(self, account_id: str) -> None:
        """设置默认账号

        Args:
            account_id: 账号 ID

        Raises:
            ValueError: 账号不存在
        """
        with _STATE_LOCK:
            for a in self._data.accounts:
                if a.account_id == account_id:
                    self._data.default_account_id = account_id
                    self._save()
                    return
        raise ValueError(f"账号不存在: {account_id}")

    def clear_auth(self) -> None:
        """清除所有认证数据"""
        with _STATE_LOCK:
            self._data = CodexOAuthData()
            if self._storage_path.exists():
                try:
                    self._storage_path.unlink()
                except OSError:
                    pass
        log.info("Codex OAuth 认证已清除")
