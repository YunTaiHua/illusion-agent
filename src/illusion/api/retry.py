"""
API 请求重试策略模块
====================

本模块统一管理各 API 客户端的瞬态错误重试策略与流式空闲超时守卫。

主要功能：
    - 统一重试参数：最多 10 次重试，指数退避（带抖动），单次等待上限 60 秒
    - Retry-After 响应头优先的等待时长计算
    - 瞬态失败判定（超时/连接/网络类错误文本）
    - 流式空闲超时：单个流事件等待超过上限视为连接停滞，交由上层重试

使用示例：
    >>> from illusion.api.retry import get_retry_delay, with_stream_idle_timeout
    >>> delay = get_retry_delay(0, exc)
    >>> async for event in with_stream_idle_timeout(stream, 600.0):
    ...     print(event)
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from typing import TypeVar

import httpx

from illusion.api.errors import IllusionAgentApiError, RateLimitFailure

# 最大重试次数（不含首次请求）
MAX_RETRIES = 10
# 基础退避延迟（秒）；指数退避因子固定为 2
RETRY_BASE_DELAY_SECONDS = 2.0
# 单次退避延迟上限（秒）
RETRY_MAX_DELAY_SECONDS = 60.0
# 退避延迟附加的随机抖动比例（0~25%，避免限流同批请求同一毫秒齐醒）
RETRY_WAIT_JITTER_RATIO = 0.25

# 流式空闲超时（秒）：超过该时长未收到任何流事件视为连接停滞
STREAM_IDLE_TIMEOUT_SECONDS = 600.0
# 流式空闲超时的重试递增量（秒/次）：重试次数越多容忍越长的静默
STREAM_IDLE_TIMEOUT_RETRY_INCREMENT_SECONDS = 30.0
# 超时类失败的最大重试次数：每次超时尝试本身已等待很久，不能按普通预算全量重试
MAX_TIMEOUT_RETRIES = 3

# 瞬态失败错误文本关键词（超时/连接/网络类；与已翻译错误的 str(exc) 匹配）
TRANSIENT_FAILURE_TERMS = (
    "timeout",
    "timed out",
    "connect",
    "connection",
    "network",
    "overloaded",
    "temporarily",
)

T = TypeVar("T")


class StreamIdleTimeoutError(TimeoutError):
    """流式空闲超时：等待下一个流事件超过上限。

    继承内建 TimeoutError，使各客户端既有的
    ``isinstance(exc, TimeoutError)`` 可重试判定直接命中。
    """

    def __init__(self, idle_timeout: float) -> None:
        super().__init__(
            f"Model stream stalled: no event received for {idle_timeout:.0f}s (timed out)."
        )
        self.idle_timeout = idle_timeout


class StreamInterruptedError(ConnectionError):
    """流式响应中断：未到达终止事件就结束，或上游在流中返回错误。

    继承内建 ConnectionError，使各客户端既有的连接类可重试判定直接
    命中；此错误表示上游已开始响应但中途断开（网络波动、网关截断、
    上游服务内部错误帧），与请求未发出/被拒绝的连接失败区分开。
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


def is_timeout_failure(exc: Exception) -> bool:
    """检查异常是否为超时类失败（用于超时重试次数上限判定）

    Args:
        exc: 待检查的异常

    Returns:
        bool: 是否为超时类失败
    """
    if isinstance(exc, (TimeoutError, StreamIdleTimeoutError, httpx.TimeoutException)):
        return True
    # SDK 超时错误（openai/anthropic APITimeoutError）按类型名识别
    if type(exc).__name__ == "APITimeoutError":
        return True
    # 已翻译为统一错误后类型信息丢失，按错误文本识别超时语义
    if isinstance(exc, IllusionAgentApiError):
        message = str(exc).lower()
        return "timed out" in message or "timeout" in message
    return False


def is_transient_failure(exc: Exception) -> bool:
    """检查异常是否为可自动重试的瞬态失败

    已翻译错误（IllusionAgentApiError）按类型与错误文本关键词判定——
    限流失败直接重试，其余按关键词匹配，与 responses/codex 客户端对
    RequestFailure 的既有判定方式一致；原生异常按类型判定。

    Args:
        exc: 待检查的异常

    Returns:
        bool: 是否可重试
    """
    if isinstance(exc, IllusionAgentApiError):
        if isinstance(exc, RateLimitFailure):
            return True
        message = str(exc).lower()
        return any(term in message for term in TRANSIENT_FAILURE_TERMS)
    return isinstance(exc, (ConnectionError, TimeoutError, OSError))


def get_retry_delay(attempt: int, exc: Exception | None = None) -> float:
    """计算指数退避延迟（带抖动），Retry-After 头优先

    Args:
        attempt: 失败的尝试序号（0 为首次请求）
        exc: 异常对象（可选，用于读取 Retry-After 头）

    Returns:
        float: 等待秒数
    """
    # 限流响应的 Retry-After 头：服务器给定的等待优先于本地退避
    retry_after = getattr(exc, "headers", None)
    if retry_after is not None and hasattr(retry_after, "get"):
        val = retry_after.get("retry-after")
        if val:
            try:
                return min(float(val), RETRY_MAX_DELAY_SECONDS)
            except (ValueError, TypeError):
                pass

    # 指数退避计算 + 随机抖动，抖动后仍钳制在单次等待上限内
    delay = min(RETRY_BASE_DELAY_SECONDS * (2 ** attempt), RETRY_MAX_DELAY_SECONDS)
    jitter = random.uniform(0, delay * RETRY_WAIT_JITTER_RATIO)
    return float(min(delay + jitter, RETRY_MAX_DELAY_SECONDS))


async def with_stream_idle_timeout(
    events: AsyncIterator[T],
    idle_timeout: float,
) -> AsyncIterator[T]:
    """迭代流式事件，单个事件等待超过 idle_timeout 抛出空闲超时

    Args:
        events: 上游流式事件迭代器
        idle_timeout: 单事件等待上限（秒）

    Yields:
        T: 流式事件（原样透传）
    """
    iterator = events.__aiter__()
    while True:
        try:
            event = await asyncio.wait_for(
                iterator.__anext__(), timeout=idle_timeout,
            )
        except asyncio.TimeoutError as exc:
            # wait_for 抛出的是无消息的内建 TimeoutError：包装为携带超时时长
            # 的专用异常，重试耗尽时错误文本仍可被瞬态判定与 toast 路由识别
            raise StreamIdleTimeoutError(idle_timeout) from exc
        except StopAsyncIteration:
            return
        yield event
