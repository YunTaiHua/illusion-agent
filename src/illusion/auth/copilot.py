"""
GitHub Copilot OAuth 认证模块
============================

本模块提供 GitHub Copilot OAuth 设备码认证流程，支持两种部署形态：

1. **GitHub.com**（公有云）：默认端点 github.com / api.github.com。
2. **GitHub Enterprise**（企业版，含数据驻留域如 company.ghe.com 或自建
   GHES）：传入企业域名后，设备码授权、用户信息与 Copilot token 交换
   全部走该企业域名（api.{domain}）；Copilot API 基址优先使用
   copilot_internal/user 返回的 endpoints.api（GitHub 权威下发），
   回退推导 https://copilot-api.{domain}。

认证流程：
    1. 启动设备码流程，获取 device_code 和 user_code
    2. 用户在浏览器中完成 GitHub 授权
    3. poll_once() 单次非阻塞轮询获取 GitHub access_token
    4. 校验 Copilot 订阅权益并换取 Copilot token
    5. 自动刷新 Copilot token（到期前刷新）

阻塞式 poll_for_token 仅供 CLI 使用（基于 poll_once 循环）；Web 端必须用
poll_once 由前端按自身节奏轮询，避免轮询请求在服务端长时间挂起。

存储格式：
    ~/.illusion/copilot_auth.json

使用示例：
    >>> from illusion.auth.copilot import CopilotAuth
    >>> auth = CopilotAuth()
    >>> flow = auth.start_device_flow()                # github.com
    >>> flow = auth.start_device_flow("company.ghe.com")  # enterprise
    >>> print(f"请在浏览器中访问: {flow['verification_uri']}")
    >>> print(f"输入代码: {flow['user_code']}")
    >>> status = auth.poll_once(flow['device_code'], flow['domain'])
    >>> token = auth.get_valid_token()
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from illusion.config.paths import get_config_dir

# 模块级日志记录器
log = logging.getLogger(__name__)

# GitHub Copilot OAuth 公开客户端 ID
GITHUB_CLIENT_ID = "Iv1.b507a08c87ecfe98"

# Copilot API 常量
COPILOT_API_BASE = "https://api.githubcopilot.com"
COPILOT_EDITOR_VERSION = "vscode/1.110.1"
COPILOT_PLUGIN_VERSION = "copilot-chat/0.38.2"
COPILOT_USER_AGENT = "GitHubCopilotChat/0.38.2"
COPILOT_API_VERSION = "2025-10-01"
COPILOT_INTEGRATION_ID = "vscode-chat"

# 默认（github.com）端点
_GITHUB_DOMAIN = "github.com"
_GITHUB_API_HOST = "api.github.com"

# Token 刷新提前量（秒）：在 refresh_in 推荐间隔前提前刷新，留出缓冲
_TOKEN_REFRESH_BUFFER = 60
# auto 路由端点的 API 版本：该端点对 X-GitHub-Api-Version 校验严格，
# 较旧版本返回 invalid apiVersion（普通对话端点向后兼容旧版本）
_AUTO_API_VERSION = "2026-08-01"
# auto 路由会话 token 重路由提前量（秒）：避免 token 在请求中途过期
_AUTO_ROUTE_REFRESH_BUFFER = 300

# 轮询默认间隔和超时
_POLL_INTERVAL = 5
_POLL_TIMEOUT = 900  # 15 分钟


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
    data: dict[str, str] | None = None,
    json_data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
    retries: int = 2,
) -> dict[str, Any]:
    """发送 HTTP 请求并返回 JSON 响应

    瞬态 TLS/网络错误（SSL EOF、连接重置等）出现在网络抖动与代理/工具
    拦截场景，自动重试（0.5s/1s 退避）即可恢复；HTTP 状态错误不重试，
    交由调用方按状态码分流。

    Args:
        url: 请求 URL
        method: HTTP 方法
        data: 表单数据
        json_data: JSON 数据（与 data 互斥，json 优先）
        headers: 请求头
        timeout: 超时时间（秒）
        retries: 瞬态错误重试次数

    Returns:
        dict[str, Any]: JSON 响应
    """
    req_headers = {
        "Accept": "application/json",
        "User-Agent": COPILOT_USER_AGENT,
    }
    if headers:
        req_headers.update(headers)

    body = None
    if json_data is not None:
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


def _read_http_error_body(exc: urllib.error.HTTPError, limit: int = 300) -> str:
    """读取 HTTP 错误响应体摘要（诊断用；读取失败返回空串）"""
    try:
        return exc.read().decode("utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def _extract_auto_prompt(messages: list[Any]) -> tuple[str, bool]:
    """提取最后一条 user 消息的文本与是否含图片（auto 路由参考信息）

    auto 路由服务端按提示词内容与是否带图选择实际模型；无用户消息时
    返回空提示（服务端按默认策略选择）。

    Args:
        messages: 会话消息列表（ConversationMessage）

    Returns:
        tuple[str, bool]: (提示文本, 是否含图片)
    """
    for msg in reversed(messages or []):
        if getattr(msg, "role", "") != "user":
            continue
        texts: list[str] = []
        has_image = False
        for block in getattr(msg, "content", None) or []:
            block_type = getattr(block, "type", "")
            if block_type == "text":
                texts.append(str(getattr(block, "text", "") or ""))
            elif block_type == "media":
                media_type = str(getattr(block, "media_type", "") or "")
                if media_type.startswith("image/"):
                    has_image = True
        return "\n".join(texts), has_image
    return "", False


class _CopilotTokenRejected(RuntimeError):
    """Copilot token 交换被明确拒绝（凭据无效/未订阅）

    与网络/服务端瞬时异常区分：明确拒绝意味着授权不可用，须让登录
    流程失败；瞬时异常在授权事实（GitHub token 到手）已成立时只记录
    警告，token 于首次请求前重试获取。
    """


# 设备码轮询状态（模块级）：GitHub device code 为一次性凭据——授权成功
# 后再次轮询会返回错误码，前端 interval 间隔内也可能因换取耗时叠加并发
# 查询。按 device_code 记忆终态：进行中返回 pending（不重复消费），
# 完成（success/failed）幂等返回同一结果
_POLL_STATE_LOCK = threading.Lock()
_POLL_STATE: dict[str, dict[str, Any]] = {}
# 进行中状态 TTL（秒）：换取线程异常退出时兜底允许重新查询
_POLL_INFLIGHT_TTL = 120


def normalize_github_domain(url: str) -> str:
    """规范化 GitHub 域名：剥离协议前缀与尾部斜杠

    企业用户可能输入 "company.ghe.com"、"https://company.ghe.com" 或
    "https://company.ghe.com/"，统一归一为裸域名。

    Args:
        url: 域名或完整 URL

    Returns:
        str: 规范化后的裸域名，空输入返回空串
    """
    return url.strip().removeprefix("https://").removeprefix("http://").rstrip("/")


def github_api_host(domain: str) -> str:
    """返回指定部署形态的 GitHub API 主机名

    github.com 用官方 api.github.com；企业域名推导为 api.{domain}
    （数据驻留域 company.ghe.com 的 API 主机即 api.company.ghe.com）。

    Args:
        domain: 规范化后的裸域名

    Returns:
        str: API 主机名
    """
    if not domain or domain == _GITHUB_DOMAIN:
        return _GITHUB_API_HOST
    return f"api.{domain}"


def copilot_api_headers(token: str) -> dict[str, str]:
    """返回 Copilot API 请求所需的特殊请求头

    Args:
        token: Copilot token

    Returns:
        dict[str, str]: 请求头字典
    """
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "copilot-integration-id": COPILOT_INTEGRATION_ID,
        "editor-version": COPILOT_EDITOR_VERSION,
        "editor-plugin-version": COPILOT_PLUGIN_VERSION,
        "user-agent": COPILOT_USER_AGENT,
        "x-github-api-version": COPILOT_API_VERSION,
    }


def copilot_extra_headers() -> dict[str, str]:
    """返回创建 OpenAI 客户端时需注入的额外请求头（不含 Authorization）

    Returns:
        dict[str, str]: 额外请求头字典
    """
    return {
        "copilot-integration-id": COPILOT_INTEGRATION_ID,
        "editor-version": COPILOT_EDITOR_VERSION,
        "editor-plugin-version": COPILOT_PLUGIN_VERSION,
        "user-agent": COPILOT_USER_AGENT,
        "x-github-api-version": COPILOT_API_VERSION,
    }


@dataclass
class CopilotAuthData:
    """Copilot 认证数据

    Attributes:
        github_token: GitHub OAuth access token
        copilot_token: Copilot token（JWT）
        copilot_token_expires_at: Copilot token 过期时间（Unix 秒）
        copilot_token_refresh_at: Copilot token 推荐刷新时间点（Unix 秒）
        user_login: GitHub 用户名
        user_id: GitHub 用户 ID
        authenticated_at: 认证时间戳
        enterprise_url: 企业部署域名（github.com 部署为空串）
        api_endpoint: copilot_internal/user 下发的 Copilot API 基址
            （权威端点，随订阅套餐变化；每次刷新 token 时重新读取）
    """

    github_token: str = ""
    copilot_token: str = ""
    copilot_token_expires_at: int = 0
    copilot_token_refresh_at: int = 0
    user_login: str = ""
    user_id: int = 0
    authenticated_at: int = 0
    enterprise_url: str = ""
    api_endpoint: str = ""


class CopilotAuth:
    """GitHub Copilot OAuth 认证管理器

    管理 GitHub OAuth 设备码流程（github.com / enterprise）和 Copilot
    token 的获取、刷新、持久化。
    """

    def __init__(self) -> None:
        self._storage_path = get_config_dir() / "copilot_auth.json"
        self._data = self._load()
        # auto 路由缓存：(selected_model, session_token, until_ts)
        self._auto_route: tuple[str, str, float] | None = None
        # 最近一次 auto 路由失败原因（供客户端错误信息透出）
        self._auto_route_error: str | None = None

    @property
    def storage_path(self) -> Path:
        """返回存储文件路径"""
        return self._storage_path

    def _load(self) -> CopilotAuthData:
        """从磁盘加载认证数据

        Returns:
            CopilotAuthData: 认证数据
        """
        if not self._storage_path.exists():
            return CopilotAuthData()
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
            return CopilotAuthData(
                github_token=raw.get("github_token", ""),
                copilot_token=raw.get("copilot_token", ""),
                copilot_token_expires_at=raw.get("copilot_token_expires_at", 0),
                copilot_token_refresh_at=raw.get("copilot_token_refresh_at", 0),
                user_login=raw.get("user_login", ""),
                user_id=raw.get("user_id", 0),
                authenticated_at=raw.get("authenticated_at", 0),
                enterprise_url=raw.get("enterprise_url", ""),
                api_endpoint=raw.get("api_endpoint", ""),
            )
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("加载 Copilot 认证数据失败: %s", exc)
            return CopilotAuthData()

    def _save(self) -> None:
        """保存认证数据到磁盘"""
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(self._data)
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
        return bool(self._data.github_token)

    def get_status(self) -> dict[str, Any]:
        """获取认证状态

        Returns:
            dict[str, Any]: 认证状态信息
        """
        return {
            "authenticated": self.is_authenticated(),
            "username": self._data.user_login or None,
            "expires_at": self._data.copilot_token_expires_at or None,
            "enterprise_url": self._data.enterprise_url or None,
            "api_endpoint": self._data.api_endpoint or None,
        }

    def get_api_base_url(self) -> str:
        """返回当前账号应使用的 Copilot API 基址

        优先级：copilot_internal/user 下发的 endpoints.api（权威，随套餐
        变化，每次刷新 token 时重新读取）> 企业域名推导 https://
        copilot-api.{domain} > 官方默认 api.githubcopilot.com。

        Returns:
            str: API 基址（无尾部斜杠）
        """
        if self._data.api_endpoint:
            return self._data.api_endpoint.rstrip("/")
        if self._data.enterprise_url and self._data.enterprise_url != _GITHUB_DOMAIN:
            return f"https://copilot-api.{normalize_github_domain(self._data.enterprise_url)}"
        return COPILOT_API_BASE

    def start_device_flow(self, enterprise_url: str | None = None) -> dict[str, Any]:
        """启动 GitHub OAuth 设备码流程（支持 github.com / 企业域名）

        Args:
            enterprise_url: 企业部署域名（如 company.ghe.com 或完整 URL），
                None 表示 github.com 公有云

        Returns:
            dict[str, Any]: 包含 device_code、user_code、verification_uri、
                domain 的字典

        Raises:
            RuntimeError: 设备码请求失败
        """
        domain = normalize_github_domain(enterprise_url or "") or _GITHUB_DOMAIN
        device_url = f"https://{domain}/login/device/code"
        log.info("启动 Copilot 设备码流程（domain=%s）", domain)
        data = _request_json(
            device_url,
            method="POST",
            data={
                "client_id": GITHUB_CLIENT_ID,
                "scope": "read:user",
            },
        )
        log.info("获取设备码成功，user_code: %s", data.get("user_code"))
        return {
            "device_code": data["device_code"],
            "user_code": data["user_code"],
            "verification_uri": data["verification_uri"],
            "expires_in": data.get("expires_in", 900),
            "interval": data.get("interval", 5),
            "domain": domain,
        }

    def poll_once(self, device_code: str, domain: str = _GITHUB_DOMAIN) -> dict[str, Any]:
        """单次非阻塞检查设备码授权状态（Web 轮询专用，幂等）

        只做一次 token 端点查询立即返回，由前端按自身节奏轮询——避免
        Web 轮询请求在服务端挂起最长 15 分钟导致"流程进行一半卡死"。
        成功时自动完成订阅校验与信息持久化。

        GitHub device code 为一次性凭据且换取凭据耗时可能超过前端
        轮询间隔，故按 device_code 记忆状态：进行中重复查询返回
        pending（不二次消费），终态（success/failed）幂等返回。

        Args:
            device_code: 设备码
            domain: 设备码所属部署域名（github.com 或企业域名）

        Returns:
            dict[str, Any]: {status: pending|success|failed, error?: str}
        """
        now = time.time()
        with _POLL_STATE_LOCK:
            state = _POLL_STATE.get(device_code)
            if state is not None:
                if state.get("status") == "inflight":
                    # 进行中：换取凭据的线程尚未结束（或异常退出后未到期）
                    if now - float(state.get("started_at", 0)) < _POLL_INFLIGHT_TTL:
                        return {"status": "pending"}
                else:
                    # 终态：幂等返回（避免 device code 重复消费得到错误码）
                    return dict(state)
            _POLL_STATE[device_code] = {"status": "inflight", "started_at": now}

        try:
            result = self._poll_device_once(device_code, domain)
        except Exception as exc:  # noqa: BLE001 —— 兜底：任何异常不得让前端无限等待
            log.warning("设备码轮询异常: %s", exc)
            result = {"status": "failed", "error": f"授权查询异常: {exc}"}

        with _POLL_STATE_LOCK:
            if result.get("status") == "pending":
                # 正常等待/网络抖动：保留可重试（不缓存 pending）
                _POLL_STATE.pop(device_code, None)
            else:
                _POLL_STATE[device_code] = dict(result)
        return result

    def _poll_device_once(self, device_code: str, domain: str) -> dict[str, Any]:
        """执行一次设备码状态查询（内部方法，由 poll_once 包裹状态管理）"""
        token_url = f"https://{domain}/login/oauth/access_token"
        try:
            data = _request_json(
                token_url,
                method="POST",
                data={
                    "client_id": GITHUB_CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("轮询请求失败: %s", exc)
            return {"status": "pending"}

        error = data.get("error")
        if error == "authorization_pending":
            return {"status": "pending"}
        if error == "slow_down":
            return {"status": "pending", "slow_down": True}
        if error == "expired_token":
            return {"status": "failed", "error": "设备码已过期，请重新发起登录"}
        if error == "access_denied":
            return {"status": "failed", "error": "授权被拒绝"}
        if error:
            return {"status": "failed", "error": f"OAuth 错误: {error}"}

        access_token = data.get("access_token", "")
        if not access_token:
            return {"status": "pending"}

        try:
            self._complete_auth(access_token, domain)
        except RuntimeError as exc:
            return {"status": "failed", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 —— 结果处理异常须转为失败而非 500
            log.warning("授权结果处理异常: %s", exc)
            return {"status": "failed", "error": f"授权结果处理异常: {exc}"}
        return {"status": "success"}

    def poll_for_token(
        self,
        device_code: str,
        domain: str = _GITHUB_DOMAIN,
        interval: int = _POLL_INTERVAL,
    ) -> bool:
        """轮询 GitHub OAuth Token，等待用户完成授权（阻塞式，CLI 专用）

        基于非阻塞 poll_once 循环实现；slow_down 时按服务端指示放大间隔。

        Args:
            device_code: 设备码
            domain: 设备码所属部署域名
            interval: 初始轮询间隔（秒）

        Returns:
            bool: 是否授权成功

        Raises:
            RuntimeError: 授权被拒绝或设备码过期
        """
        log.info("开始轮询 OAuth Token")
        start_time = time.time()
        wait = max(interval, 1)

        while time.time() - start_time < _POLL_TIMEOUT:
            result = self.poll_once(device_code, domain)
            if result["status"] == "success":
                return True
            if result["status"] == "failed":
                raise RuntimeError(result.get("error") or "授权失败")
            # slow_down：GitHub 要求放大轮询间隔（+5s 下限保护）
            if result.get("slow_down"):
                wait = wait + 5
            time.sleep(wait)

        raise RuntimeError("设备码轮询超时")

    def _complete_auth(self, github_token: str, domain: str = _GITHUB_DOMAIN) -> None:
        """使用 GitHub token 完成认证流程

        **授权事实以 GitHub token 到手为准**：用户资料、订阅权益与
        Copilot 短期 token 都是增强信息——其查询失败（GitHub API 风控/
        网络抖动常见）只记录警告，不得让登录流程"看起来没完成"（前端
        会一直停留在等待授权）。明确拒绝（chat_enabled=false、凭据
        无效）仍然失败。

        失败语义：
        - ``_CopilotTokenRejected``（凭据无效/未订阅）→ 抛出让登录失败
        - 其他瞬时异常 → 授权保留，短期 token 于首次请求前由
          ``get_valid_token`` 重试获取

        Args:
            github_token: GitHub OAuth access token
            domain: 部署域名（github.com 或企业域名）

        Raises:
            RuntimeError: 订阅校验拒绝或 Copilot 凭据被明确拒绝
        """
        api_host = github_api_host(domain)

        # 获取用户信息（企业部署走 api.{domain}）：失败不影响授权
        user_data: dict[str, Any] = {}
        try:
            user_data = _request_json(
                f"https://{api_host}/user",
                headers={
                    "Authorization": f"token {github_token}",
                    "Editor-Version": COPILOT_EDITOR_VERSION,
                    "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
                },
            )
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("获取 GitHub 用户信息失败（不影响授权）: %s", exc)

        # Copilot 订阅权益校验：OAuth 对任何 GitHub 账号都能成功，
        # chat_enabled 是唯一可靠的订阅信号（soft fail：查询失败不阻断）
        copilot_user = self._fetch_copilot_user(github_token, api_host)
        if copilot_user is not None and copilot_user.get("chat_enabled") is False:
            raise RuntimeError("未订阅 GitHub Copilot，请先在 GitHub 上订阅")

        # 换取 Copilot 短期 token：明确拒绝 → 失败；瞬时异常 → 仅告警，
        # 首次请求前由 get_valid_token 重试
        try:
            self._fetch_copilot_token(github_token, domain)
        except _CopilotTokenRejected:
            raise
        except RuntimeError as exc:
            log.warning(
                "Copilot token 预取失败（授权保留，将在首次请求时重试）: %s", exc
            )

        self._data.github_token = github_token
        self._data.user_login = str(user_data.get("login", "") or "")
        try:
            self._data.user_id = int(user_data.get("id", 0) or 0)
        except (TypeError, ValueError):
            self._data.user_id = 0
        self._data.authenticated_at = int(time.time())
        # 企业部署记录域名（github.com 归一为空串，保持存储向后兼容）
        self._data.enterprise_url = "" if domain == _GITHUB_DOMAIN else domain
        # endpoints.api 为 GitHub 权威下发的 Copilot API 基址
        endpoints = copilot_user.get("endpoints") if isinstance(copilot_user, dict) else None
        if isinstance(endpoints, dict) and endpoints.get("api"):
            self._data.api_endpoint = str(endpoints["api"]).rstrip("/")
        self._save()
        log.info("Copilot 认证完成，用户: %s（domain=%s）", self._data.user_login, domain)

    def _fetch_copilot_user(self, github_token: str, api_host: str) -> dict[str, Any] | None:
        """查询 copilot_internal/user（订阅权益 + 权威 API 端点）

        Args:
            github_token: GitHub OAuth access token
            api_host: GitHub API 主机名

        Returns:
            dict[str, Any] | None: 用户权益信息；查询失败返回 None（不阻断登录）
        """
        try:
            return _request_json(
                f"https://{api_host}/copilot_internal/user",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {github_token}",
                    "User-Agent": COPILOT_USER_AGENT,
                    "Editor-Version": COPILOT_EDITOR_VERSION,
                    "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
                    "X-GitHub-Api-Version": "2025-04-01",
                },
            )
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("Copilot 权益查询失败（不阻断登录）: %s", exc)
            return None

    def _fetch_copilot_token(
        self, github_token: str | None = None, domain: str | None = None
    ) -> str:
        """使用 GitHub token 获取 Copilot token

        token 交换端点跟随部署形态：github.com 用 api.github.com，企业
        部署用 api.{domain}。每次成功换取都会重新记录 api_endpoint
        之外还会按部署域名回填（兼容旧数据升级）。

        Args:
            github_token: GitHub token，默认使用已存储的
            domain: 部署域名，默认读取已存储的 enterprise_url

        Returns:
            str: Copilot token

        Raises:
            RuntimeError: 获取失败（401 视为 GitHub 登录过期，提示重新登录）
        """
        token = github_token or self._data.github_token
        if not token:
            raise RuntimeError("无 GitHub token")

        effective_domain = normalize_github_domain(
            domain if domain is not None else (self._data.enterprise_url or _GITHUB_DOMAIN)
        ) or _GITHUB_DOMAIN
        api_host = github_api_host(effective_domain)

        try:
            data = _request_json(
                f"https://{api_host}/copilot_internal/v2/token",
                headers={
                    "Authorization": f"token {token}",
                    "User-Agent": COPILOT_USER_AGENT,
                    "Editor-Version": COPILOT_EDITOR_VERSION,
                    "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise _CopilotTokenRejected(
                    "GitHub 登录已过期，请重新运行登录"
                ) from exc
            if exc.code == 403:
                raise _CopilotTokenRejected("未订阅 GitHub Copilot，请先在 GitHub 上订阅") from exc
            raise RuntimeError(f"获取 Copilot token 失败: {exc}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # 网络/TLS 瞬态异常：包装为普通 RuntimeError，由调用方按
            # "授权事实已成立、token 首次请求前重试"处理
            raise RuntimeError(f"获取 Copilot token 失败: {exc}") from exc

        copilot_token = data.get("token", "")
        expires_at = data.get("expires_at", 0)
        refresh_in = data.get("refresh_in", 0)
        if not copilot_token or not expires_at or refresh_in <= 0:
            raise RuntimeError("Copilot token 响应字段不完整")

        # 在 refresh_in 推荐间隔前提前刷新，留出缓冲
        refresh_at = int(time.time()) + refresh_in - _TOKEN_REFRESH_BUFFER

        self._data.copilot_token = copilot_token
        self._data.copilot_token_expires_at = expires_at
        self._data.copilot_token_refresh_at = refresh_at
        if github_token:
            self._data.github_token = github_token
        # 旧数据升级：企业域名在 token 刷新时回填
        if effective_domain != _GITHUB_DOMAIN:
            self._data.enterprise_url = effective_domain
        self._save()
        log.info(
            "Copilot Token 获取成功，过期时间: %s，刷新时间: %s",
            expires_at,
            refresh_at,
        )
        return str(copilot_token)

    # === auto 模型路由 ===

    def resolve_auto(self, prompt: str = "", has_image: bool = False) -> tuple[str, str] | None:
        """请求 Copilot auto 路由，换取实际模型与会话 token

        ``POST {api_base}/auto`` 返回 {session_token, expires_at,
        selected_model:{id}}：请求需改用 selected_model 并在头部携带
        ``Copilot-Session-Token``。结果缓存至过期前 5 分钟（避免会话
        token 在请求中途失效），随后自动重新路由。

        Args:
            prompt: 最后一条用户消息文本（服务端据此选择模型）
            has_image: 消息是否含图片

        Returns:
            tuple[str, str] | None: (selected_model, session_token)；
                路由失败（网络异常/响应不完整）返回 None
        """
        now = time.time()
        cached = self._auto_route
        if cached is not None and now < cached[2]:
            return cached[0], cached[1]

        try:
            token = self.get_valid_token()
        except RuntimeError as exc:
            log.warning("Copilot auto 路由跳过（无有效 token）: %s", exc)
            return None

        # prompt 仅作路由参考：截断避免超长请求体（服务端对超大 body 拒绝）
        body: dict[str, Any] = {"prompt": prompt[:2000]}
        if has_image:
            body["has_image"] = True
        # 请求头与普通对话请求一致：Copilot API 要求集成头
        # （copilot-integration-id / editor-version / editor-plugin-version）
        # 才会受理，仅 Bearer + UA 会被拒绝
        base_headers = {
            k: v for k, v in copilot_extra_headers().items()
            if k.lower() != "x-github-api-version"
        }
        base_headers["Authorization"] = f"Bearer {token}"
        auto_url = f"{self.get_api_base_url()}/auto"
        try:
            try:
                data = _request_json(
                    auto_url,
                    method="POST",
                    json_data=body,
                    headers={**base_headers, "X-GitHub-Api-Version": _AUTO_API_VERSION},
                    timeout=10,
                )
            except urllib.error.HTTPError as exc:
                detail = _read_http_error_body(exc)
                if "apiversion" not in detail.lower():
                    # 响应流已被读取消费：附带到异常上供外层记录诊断
                    exc._illusion_body = detail  # type: ignore[attr-defined]
                    raise
                # auto 端点拒绝该 API 版本（invalid apiVersion）：退化为
                # 不携带版本头重试一次（服务端缺省版本向后兼容）
                log.info("auto 路由拒绝 API 版本 %s，去掉版本头重试", _AUTO_API_VERSION)
                data = _request_json(
                    auto_url,
                    method="POST",
                    json_data=body,
                    headers=base_headers,
                    timeout=10,
                )
        except urllib.error.HTTPError as exc:
            detail = getattr(exc, "_illusion_body", "") or _read_http_error_body(exc)
            message = f"HTTP {exc.code}" + (f": {detail}" if detail else "")
            self._auto_route_error = message
            log.warning("Copilot auto 路由失败（%s）", message)
            return None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._auto_route_error = str(exc)
            log.warning("Copilot auto 路由失败: %s", exc)
            return None

        session_token = str(data.get("session_token", "") or "")
        selected = data.get("selected_model")
        model = str(selected.get("id", "") or "") if isinstance(selected, dict) else ""
        if not session_token or not model:
            log.warning("Copilot auto 路由响应字段不完整: %s", list(data))
            return None

        try:
            expires_at = int(data.get("expires_at", 0) or 0)
        except (TypeError, ValueError):
            expires_at = 0
        # 仅"缺失/非法"有效期按 25 分钟估算（路由 token 典型寿命）；
        # 显式给出但已过期的 expires_at（服务端时钟偏差等）不抬高缓存——
        # until 落在过去即触发下一次请求立即重路由，避免把陈旧 token
        # 当作长效使用
        if expires_at <= 0:
            expires_at = int(now) + 1500
        until = expires_at - _AUTO_ROUTE_REFRESH_BUFFER
        self._auto_route = (model, session_token, until)
        self._auto_route_error = None
        log.info("Copilot auto 路由选中模型: %s（会话 token 缓存至 %s）", model, int(until))
        return model, session_token

    def make_auto_resolver(self) -> Any:
        """创建 OpenAI 客户端的「auto 模型」解析回调（async）

        供 OpenAICompatibleClient 在请求模型名为 auto 时调用：从请求消息
        提取提示文本与图片标记 → 换取实际模型与会话 token → 返回
        (实际模型, {"Copilot-Session-Token": token})；路由失败返回 None，
        由客户端给出明确错误。

        Returns:
            Callable: async resolver(request) -> (model, extra_headers) | None
        """
        import asyncio

        async def resolver(request: Any) -> tuple[str, dict[str, str]] | None:
            prompt, has_image = _extract_auto_prompt(getattr(request, "messages", []) or [])
            # 路由为同步网络调用：放入线程执行，避免阻塞事件循环
            result = await asyncio.to_thread(self.resolve_auto, prompt, has_image)
            if result is None:
                # 携带具体原因（HTTP 状态 + 响应体摘要），客户端转 RequestFailure
                raise RuntimeError(self._auto_route_error or "auto 路由失败")
            model, session_token = result
            return model, {"Copilot-Session-Token": session_token}

        return resolver

    def get_valid_token(self) -> str:
        """获取有效的 Copilot token，自动刷新

        基于 refresh_at 推荐刷新时间点判断是否需要刷新：
        - 无 copilot_token 或已到 refresh_at，触发刷新
        - 未到 refresh_at，返回缓存 token（滚动续期，token 始终远离过期）

        Returns:
            str: 有效的 Copilot token

        Raises:
            RuntimeError: 未认证或刷新失败
        """
        if not self._data.github_token:
            raise RuntimeError("未认证，请先运行 'illusion auth login' 选择 GitHub Copilot")

        now = int(time.time())
        if self._data.copilot_token and now < self._data.copilot_token_refresh_at:
            return self._data.copilot_token

        log.info("Copilot Token 需要刷新")
        return self._fetch_copilot_token()

    def clear_auth(self) -> None:
        """清除所有认证数据"""
        self._data = CopilotAuthData()
        if self._storage_path.exists():
            try:
                self._storage_path.unlink()
            except OSError:
                pass
        log.info("Copilot 认证已清除")
