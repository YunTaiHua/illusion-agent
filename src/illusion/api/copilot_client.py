"""
Copilot 多协议客户端模块
=========================

Copilot API 同时提供三种协议端点，不同模型开放的能力不同：

- **Anthropic Messages**：``{base}/v1/messages``——Claude 系列的原生协议
- **OpenAI Responses**：``{base}/responses``——GPT-5 及之后（gpt-5-mini 除外）、
  Grok、MAI Code 等新模型
- **OpenAI chat/completions**：``{base}/chat/completions``——其余模型

本模块提供组合客户端，按模型声明的 ``supported_endpoints``（``GET {base}/models``，
TTL 缓存）决定协议；列表缺失该字段时按模型名回退推断。``auto`` 模型先在
组合层路由（换取实际模型与 Copilot-Session-Token），再按选中模型分流——
避免把 Claude 选中的 auto 请求发往 OpenAI 兼容端点。

类说明：
    - CopilotApiClient: Copilot 多协议路由客户端（实现 SupportsStreamingMessages）
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import replace

from illusion.api.client import (
    AnthropicApiClient,
    ApiMessageRequest,
    ApiStreamEvent,
)
from illusion.api.errors import RequestFailure
from illusion.api.openai_client import OpenAICompatibleClient
from illusion.auth.copilot import CopilotAuth, _request_json, copilot_extra_headers

log = logging.getLogger(__name__)

# 模型端点清单缓存 TTL（秒）：随会话每次刷新 /models 太频繁，10 分钟足够
# 跟随账号套餐/模型目录的变化
_ENDPOINTS_TTL = 600


class CopilotApiClient:
    """Copilot 多协议路由客户端

    内部持有两个子客户端：Anthropic Messages（Claude 系）与 OpenAI 兼容
    （chat / responses 由 ``force_responses`` 精确控制）。请求模型为
    ``auto`` 时先在组合层路由；路由失败给出带原因的明确错误。

    Attributes:
        _auth: Copilot 认证管理器（auto 路由与 token 获取）
        _openai: OpenAI 兼容子客户端（chat / responses）
        _anthropic: Anthropic Messages 子客户端（Claude 系）
        _endpoints: 模型 → 协议映射（来自 /models 的 supported_endpoints）
        _endpoints_at: 端点清单最近加载时间戳
        _auto_resolver: auto 路由解析器
    """

    def __init__(self, auth: CopilotAuth, base_url: str) -> None:
        self._auth = auth
        self._base_url = base_url.rstrip("/")
        token = auth.get_valid_token()
        # 协议细分由本客户端按模型能力决定（force_responses / messages
        # 分流），故子客户端关闭按名字的 gpt 粗粒度前馈，避免与之冲突
        self._openai = OpenAICompatibleClient(
            api_key=token,
            base_url=self._base_url,
            extra_headers=copilot_extra_headers(),
            gpt_models_use_responses=False,
        )
        self._anthropic = AnthropicApiClient(
            auth_token=token,
            base_url=f"{self._base_url}/v1",
            extra_headers=copilot_extra_headers(),
        )
        self._endpoints: dict[str, str] = {}
        self._endpoints_at = 0.0
        self._auto_resolver = auth.make_auto_resolver()

    # === 协议路由 ===

    @staticmethod
    def _fallback_protocol(model: str) -> str:
        """按模型名推断协议（端点清单缺失 supported_endpoints 时使用）

        Returns:
            str: 'messages' | 'responses' | 'chat'
        """
        m = model.lower()
        if m.startswith("claude"):
            return "messages"
        match = re.match(r"^gpt-(\d+)", m)
        if match is not None and int(match.group(1)) >= 5 and not m.startswith("gpt-5-mini"):
            return "responses"
        if m.startswith(("grok-", "mai-code-")):
            return "responses"
        return "chat"

    def _load_endpoints_sync(self) -> None:
        """拉取 /models 的模型端点能力（同步，供线程执行；失败静默保留旧缓存）"""
        try:
            data = _request_json(
                f"{self._base_url}/models",
                headers={
                    **copilot_extra_headers(),
                    "Authorization": f"Bearer {self._auth.get_valid_token()}",
                },
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001 —— 端点清单仅作路由增强，失败可回退
            log.warning("获取 Copilot 模型端点清单失败（回退按名字推断）: %s", exc)
            return
        endpoints: dict[str, str] = {}
        for item in data.get("data") or []:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id", "") or "")
            supported = item.get("supported_endpoints")
            if not model_id or not isinstance(supported, list):
                continue
            if "/v1/messages" in supported:
                endpoints[model_id] = "messages"
            elif "/responses" in supported:
                endpoints[model_id] = "responses"
            elif "/chat/completions" in supported:
                endpoints[model_id] = "chat"
        if endpoints:
            self._endpoints = endpoints
            self._endpoints_at = time.time()

    async def _resolve_protocol(self, model: str) -> str:
        """解析模型应使用的协议（端点清单 TTL 缓存 + 名字回退）"""
        if time.time() - self._endpoints_at > _ENDPOINTS_TTL:
            await asyncio.to_thread(self._load_endpoints_sync)
        protocol = self._endpoints.get(model)
        if protocol:
            return protocol
        return self._fallback_protocol(model)

    # === 流式入口 ===

    async def stream_message(
        self, request: ApiMessageRequest, *, extra_headers: dict[str, str] | None = None
    ) -> AsyncIterator[ApiStreamEvent]:
        """按模型能力分流到对应协议端点（auto 模型先在组合层路由）"""
        session_headers: dict[str, str] | None = (
            dict(extra_headers) if extra_headers else None
        )
        # auto 路由：先换取实际模型与会话 token，再按选中模型选协议——
        # 选中 Claude 时不会误发到 OpenAI 兼容端点
        if request.model.strip().lower() == "auto":
            try:
                resolved = await self._auto_resolver(request)
            except Exception as exc:
                raise RequestFailure(f"auto 模型解析失败：{exc}") from exc
            if resolved is None:
                raise RequestFailure(
                    "auto 模型解析失败：无法从供应商路由到具体模型，请检查网络后重试，或改用具体模型名"
                )
            effective_model, resolved_headers = resolved
            session_headers = {**(session_headers or {}), **(resolved_headers or {})}
            log.info("Copilot auto 已路由到实际模型: %s", effective_model)
            request = replace(request, model=effective_model)

        protocol = await self._resolve_protocol(request.model)
        if protocol == "messages":
            async for event in self._anthropic.stream_message(
                request, extra_headers=session_headers
            ):
                yield event
            return
        async for event in self._openai.stream_message(
            request,
            extra_headers=session_headers,
            force_responses=(protocol == "responses"),
        ):
            yield event
