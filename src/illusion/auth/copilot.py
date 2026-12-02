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

# 轮询默认间隔和超时
_POLL_INTERVAL = 5
_POLL_TIMEOUT = 900  # 15 分钟


def _request_json(
    url: str,
    *,
    method: str = "GET",
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """发送 HTTP 请求并返回 JSON 响应

    Args:
        url: 请求 URL
        method: HTTP 方法
        data: 表单数据
        headers: 请求头
        timeout: 超时时间（秒）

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
    if data:
        body = urllib.parse.urlencode(data).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"

    request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result: dict[str, Any] = json.loads(response.read().decode("utf-8"))
        return result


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
        """单次非阻塞检查设备码授权状态（Web 轮询专用）

        只做一次 token 端点查询立即返回，由前端按自身节奏轮询——避免
        Web 轮询请求在服务端挂起最长 15 分钟导致"流程进行一半卡死"。
        成功时自动完成订阅校验与 Copilot token 换取。

        Args:
            device_code: 设备码
            domain: 设备码所属部署域名（github.com 或企业域名）

        Returns:
            dict[str, Any]: {status: pending|success|failed, error?: str}
        """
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

        获取用户信息 → 校验 Copilot 订阅权益（entitlement）→ 换取 Copilot
        token → 持久化（含部署域名与权威 API 基址）。

        权益查询失败不阻断登录：只有明确返回
        chat_enabled=false 才判定无 Copilot 订阅，查询网络故障交给后续
        token 换取环节自然报错。

        Args:
            github_token: GitHub OAuth access token
            domain: 部署域名（github.com 或企业域名）

        Raises:
            RuntimeError: 订阅校验拒绝或 Copilot token 获取失败
        """
        api_host = github_api_host(domain)

        # 获取用户信息（企业部署走 api.{domain}）
        user_data = _request_json(
            f"https://{api_host}/user",
            headers={
                "Authorization": f"token {github_token}",
                "Editor-Version": COPILOT_EDITOR_VERSION,
                "Editor-Plugin-Version": COPILOT_PLUGIN_VERSION,
            },
        )

        # Copilot 订阅权益校验：OAuth 对任何 GitHub 账号都能成功，
        # chat_enabled 是唯一可靠的订阅信号（soft fail：查询失败不阻断）
        copilot_user = self._fetch_copilot_user(github_token, api_host)
        if copilot_user is not None and copilot_user.get("chat_enabled") is False:
            raise RuntimeError("未订阅 GitHub Copilot，请先在 GitHub 上订阅")

        # 获取 Copilot token（同时持久化）
        self._fetch_copilot_token(github_token, domain)

        self._data.github_token = github_token
        self._data.user_login = user_data.get("login", "")
        self._data.user_id = user_data.get("id", 0)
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
                raise RuntimeError(
                    "GitHub 登录已过期，请重新运行登录"
                ) from exc
            if exc.code == 403:
                raise RuntimeError("未订阅 GitHub Copilot，请先在 GitHub 上订阅") from exc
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
