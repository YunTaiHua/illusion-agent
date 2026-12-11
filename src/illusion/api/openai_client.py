"""
OpenAI 兼容 API 客户端模块
=========================

本模块提供 OpenAI 兼容 API 客户端封装。

主要功能：
    - 流式文本增量生成
    - Anthropic 工具格式到 OpenAI 格式转换
    - 自动重试 transient 错误
    - 支持思维模型（reasoning_content）

类说明：
    - OpenAICompatibleClient: OpenAI 兼容客户端类

使用示例：
    >>> from illusion.api.openai_client import OpenAICompatibleClient
    >>> client = OpenAICompatibleClient(api_key="sk-...")
    >>> request = ApiMessageRequest(model="qwen-plus", messages=[])
    >>> async for event in client.stream_message(request):
    >>>     print(event)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re as _re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI

from illusion.api.client import (
    ApiMessageCompleteEvent,
    ApiMessageRequest,
    ApiRetryEvent,
    ApiStreamEvent,
    ApiStreamResetEvent,
    ApiTextDeltaEvent,
    ApiToolCallStartedEvent,
    ApiToolInputDeltaEvent,
)
from illusion.api.compat import (
    THINKING_PASSBACK_PLACEHOLDER,
    is_reasoning_passback_error,
    merge_reasoning_text,
    model_consumes_thinking_passback,
    model_requires_reasoning_field,
    parse_tool_arguments,
    split_thinking_from_text,
)
from illusion.api.error_log import log_api_error
from illusion.api.errors import (
    AuthenticationFailure,
    IllusionAgentApiError,
    PayloadTooLargeFailure,
    RateLimitFailure,
    RequestFailure,
    is_payload_too_large,
)
from illusion.api.retry import (
    MAX_RETRIES,
    MAX_TIMEOUT_RETRIES,
    STREAM_IDLE_TIMEOUT_RETRY_INCREMENT_SECONDS,
    STREAM_IDLE_TIMEOUT_SECONDS,
    get_retry_delay,
    is_timeout_failure,
    is_transient_failure,
    with_stream_idle_timeout,
)
from illusion.api.usage import UsageSnapshot
from illusion.engine.messages import (
    ContentBlock,
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    _messages_have_media,
    _strip_media_from_messages,
    strip_media_if_unsupported,
)

# 模块级日志记录器
log = logging.getLogger(__name__)


def _serialize_media_for_openai(block: MediaBlock) -> dict[str, Any]:
    """将图片 MediaBlock 转换为 OpenAI 兼容消息内容部分（image_url data URL）。"""
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{block.media_type};base64,{block.data}"},
    }


def _model_consumes_thought_signature(model: str) -> bool:
    """判断目标模型是否需要回传 Gemini thought_signature（extra_content）。

    Gemini 3 思考模型对每个 functionCall 附加 ``thought_signature``，且要求在后续
    请求中原样回传，否则 API 返回 HTTP 400 "missing thought_signature"。
    但严格的 OpenAI 兼容 provider（如 Fireworks、Mistral）会拒绝任何包含
    ``extra_content`` 字段的请求（"Extra inputs are not permitted"）。
    因此只有当目标模型属于 Gemini 家族时才保留 ``extra_content``，其余一律剥离。

    Args:
        model: 模型名称

    Returns:
        bool: 是否为需要回传 thought_signature 的 Gemini 家族模型
    """
    m = (model or "").lower()
    return "gemini" in m or "gemma" in m


def _extract_extra_content(tc_delta: Any) -> Any:
    """从流式工具调用增量中提取 extra_content（Gemini thought_signature 载体）。

    OpenAI SDK 配置了 ``extra='allow'``，未知字段（如 Gemini 的 ``extra_content``）
    既可通过属性直接访问，也可通过 ``model_extra`` 字典访问。SDK 可能将其解析为
    pydantic 模型，此处统一转为 dict 以便后续处理。

    Args:
        tc_delta: 流式增量中的工具调用对象

    Returns:
        extra_content 的 dict 形式，或 None
    """
    extra = getattr(tc_delta, "extra_content", None)
    if extra is None:
        me = getattr(tc_delta, "model_extra", None) or {}
        if isinstance(me, dict):
            extra = me.get("extra_content")
    if extra is None:
        return None
    if hasattr(extra, "model_dump"):
        try:
            extra = extra.model_dump()
        except (ValueError, TypeError) as exc:
            log.debug("model_dump() 失败，保留原始 extra: %s", exc)
    return extra


class _StreamingThoughtTagProcessor:
    """流式文本中实时分离 ``<thought>…</thought>`` 标签内容。

    Gemini 通过 OpenAI 兼容端点返回思考内容时，将其包裹在 ``<thought>`` 标签内
    （而非 ``<think>``），且通过 ``delta.content`` 字段传输而非 ``reasoning_content``。
    如果直接将带标签的文本发给前端，思考内容会与助手回复混在一起显示。

    本处理器维护一个内部缓冲区，逐块接收文本增量并输出 (text, reasoning) 元组。
    它在标签边界处智能缓冲：仅当尾部文本可能是 ``<thought`` 或 ``</thought`` 的
    前缀时才保留，否则立即输出，避免对短文本造成不必要的延迟。

    用法::

        proc = _StreamingThoughtTagProcessor()
        for chunk in delta_chunks:
            for text, reasoning in proc.feed(chunk):
                if reasoning:
                    yield ApiTextDeltaEvent(text="", reasoning=reasoning)
                if text:
                    yield ApiTextDeltaEvent(text=text)
        # 流结束时刷出残留
        for text, reasoning in proc.flush():
            ...同上...
    """

    _OPEN_RE = _re.compile(r'<thought\b[^>]*>', _re.IGNORECASE)
    _CLOSE_RE = _re.compile(r'</thought\b[^>]*>', _re.IGNORECASE)
    # ``<thought`` 前缀候选（不含 ``<``）：用于判断尾部是否可能是截断的标签
    _TAG_PREFIXES = ("t", "th", "tho", "thou", "thoug", "thought",
                     "/t", "/th", "/tho", "/thou", "/thoug", "/thought")
    _TAG_MAX_LEN = 10  # len("</thought") = 10

    def __init__(self) -> None:
        self._buf = ""
        self._in_thought = False

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """输入文本增量，返回待发送的 (text, reasoning) 元组列表。

        Args:
            chunk: 新的文本增量

        Returns:
            list[tuple[str, str]]: 每项为 (plain_text, reasoning_text)；
                两者之一可为空字符串。
        """
        if not chunk:
            return []
        self._buf += chunk
        return self._process(flush_all=False)

    def flush(self) -> list[tuple[str, str]]:
        """流结束时刷出缓冲区中所有剩余内容。"""
        if not self._buf:
            return []
        return self._process(flush_all=True)

    @classmethod
    def _trailing_tag_prefix_len(cls, text: str) -> int:
        """返回 ``text`` 尾部可能是 ``<thought`` 或 ``</thought`` 前缀的字符数。

        例如 ``"abc<Tho"`` → ``5``（``"<Tho"`` 是 ``"<thought"`` 的前缀）；
        ``"abc"`` → ``0``（尾部不含 ``<``，不可能是标签开头）。

        Args:
            text: 待检查的文本

        Returns:
            int: 可能是标签前缀的尾部字符数，0 表示不需要缓冲
        """
        # 只有当尾部包含 ``<`` 时才可能是标签开头
        lt_pos = text.rfind("<")
        if lt_pos < 0:
            return 0
        tail = text[lt_pos:]
        tail_lower = tail.lower()
        # 检查 tail 是否是 ``<thought...`` 或 ``</thought...`` 的前缀
        for prefix in cls._TAG_PREFIXES:
            tag = "<" + prefix
            if tag.startswith(tail_lower) and len(tail) < len(tag):
                return len(tail)
        # ``tail`` 以 ``<`` 开头但不是任何已知标签前缀 → 不需要缓冲
        return 0

    def _process(self, *, flush_all: bool) -> list[tuple[str, str]]:
        results: list[tuple[str, str]] = []
        while self._buf:
            if self._in_thought:
                close_match = self._CLOSE_RE.search(self._buf)
                if close_match:
                    # 输出 </thought> 前的思考内容作为 reasoning
                    thinking = self._buf[:close_match.start()]
                    if thinking:
                        results.append(("", thinking))
                    self._buf = self._buf[close_match.end():]
                    self._in_thought = False
                    continue
                else:
                    # 没有找到关闭标签
                    if flush_all:
                        # 流结束，残留的思考内容全部作为 reasoning 输出
                        if self._buf:
                            results.append(("", self._buf))
                            self._buf = ""
                    else:
                        # 检查尾部是否可能是截断的 </thought 标签
                        hold = self._trailing_tag_prefix_len(self._buf)
                        safe = len(self._buf) - hold
                        if safe > 0:
                            results.append(("", self._buf[:safe]))
                            self._buf = self._buf[safe:]
                        elif hold == 0:
                            # 整个缓冲区都不是标签前缀，全部输出
                            results.append(("", self._buf))
                            self._buf = ""
                    break
            else:
                open_match = self._OPEN_RE.search(self._buf)
                if open_match:
                    # 开标签前的文本作为普通文本输出
                    before = self._buf[:open_match.start()]
                    if before:
                        results.append((before, ""))
                    self._buf = self._buf[open_match.end():]
                    self._in_thought = True
                    continue
                else:
                    # 没有找到开标签
                    if flush_all:
                        if self._buf:
                            results.append((self._buf, ""))
                            self._buf = ""
                    else:
                        # 检查尾部是否可能是截断的 <thought 标签
                        hold = self._trailing_tag_prefix_len(self._buf)
                        safe = len(self._buf) - hold
                        if safe > 0:
                            results.append((self._buf[:safe], ""))
                            self._buf = self._buf[safe:]
                        elif hold == 0:
                            # 整个缓冲区都不是标签前缀，全部输出
                            results.append((self._buf, ""))
                            self._buf = ""
                    break
        return results


def _usage_field(usage: Any, name: str) -> int:
    """从 usage 对象或字典中读取整数字段（Moonshot 的 usage 可能以 dict 形态
    出现在 chunk.choices[0].model_extra 里，见 _extract_chunk_usage）。"""
    if isinstance(usage, dict):
        return int(usage.get(name) or 0)
    return int(getattr(usage, name, 0) or 0)


def _usage_details_field(usage: Any, details_name: str, key: str) -> int:
    """读取 usage 嵌套明细（prompt_tokens_details.cached_tokens 等）。"""
    if isinstance(usage, dict):
        details = usage.get(details_name)
    else:
        details = getattr(usage, details_name, None)
    if details is None:
        return 0
    if isinstance(details, dict):
        return int(details.get(key) or 0)
    return int(getattr(details, key, 0) or 0)


def _extract_openai_usage(usage: Any) -> dict[str, int]:
    """从 OpenAI usage 对象提取 4 字段用量（兼容 Chat Completions 与 Responses）。

    OpenAI 语义：顶层总数（prompt_tokens / input_tokens）**包含**缓存命中的
    tokens，非缓存输入 = 总数 - cached。命中位于嵌套的
    prompt_tokens_details.cached_tokens（Chat Completions）或
    input_tokens_details.cached_tokens（Responses）。OpenAI 不区分缓存写入，
    cache_creation_input_tokens 恒为 0。

    Args:
        usage: OpenAI SDK 的 usage 对象（或等价字典）

    Returns:
        dict[str, int]: UsageSnapshot 字段映射
    """
    # 总输入：Chat Completions 用 prompt_tokens，Responses 用 input_tokens
    prompt = _usage_field(usage, "prompt_tokens")
    if prompt == 0:
        prompt = _usage_field(usage, "input_tokens")
    output = _usage_field(usage, "completion_tokens")
    if output == 0:
        output = _usage_field(usage, "output_tokens")
    # 缓存命中：prompt_tokens_details.cached_tokens / input_tokens_details.cached_tokens
    cached = _usage_details_field(usage, "prompt_tokens_details", "cached_tokens")
    if cached == 0:
        cached = _usage_details_field(usage, "input_tokens_details", "cached_tokens")
    return {
        "input_tokens": max(0, prompt - cached),
        "output_tokens": output,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
    }


def _extract_chunk_usage(chunk: Any) -> Any:
    """提取流式 chunk 中的 usage。

    兼容 Moonshot 的非标准位置：usage 不在 chunk.usage 而在
    chunk.choices[0] 的 model_extra 里（官方 kimi-cli 的
    extract_usage_from_chunk 同款兼容）。
    """
    if getattr(chunk, "usage", None):
        return chunk.usage
    choices = getattr(chunk, "choices", None)
    if choices:
        model_extra = getattr(choices[0], "model_extra", None)
        if isinstance(model_extra, dict):
            return model_extra.get("usage")
    return None


def _convert_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将 Anthropic 工具模式转换为 OpenAI function-calling 格式
    
    Anthropic 格式：
        {"name": "...", "description": "...", "input_schema": {...}}
    OpenAI 格式：
        {"type": "function", "function": {"name": "...", "description": "...", "parameters": {...}}}
    
    Args:
        tools: Anthropic 格式的工具定义列表
    
    Returns:
        list[dict[str, Any]]: OpenAI 格式的工具定义列表
    """
    result = []
    for tool in tools:
        result.append({
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema", {}),
            },
        })
    return result


def _convert_messages_to_openai(
    messages: list[ConversationMessage],
    system_prompt: str | None,
    *,
    model: str = "",
    reasoning_field_all_turns: bool = False,
    has_tools: bool = False,
) -> list[dict[str, Any]]:
    """将 Anthropic 风格消息转换为 OpenAI 聊天格式

    主要差异：
    - Anthropic：系统提示词是单独参数
    - OpenAI：系统提示词是 role="system" 的消息
    - Anthropic：tool_use / tool_result 是 content blocks
    - OpenAI：tool_calls 在 assistant 消息上，tool results 是独立消息

    DeepSeek 等 strict provider 要求每个 tool_use 在紧接的下一条消息中有
    对应的 tool_result。会话中断、中途切换模型、会话恢复等场景可能导致
    tool_result 缺失，本函数自动补齐合成错误结果（content 为
    "Tool execution interrupted"），避免 API 400 错误。

    Args:
        messages: Anthropic 风格的消息列表
        system_prompt: 系统提示词
        model: 目标模型名称，用于决定是否回传 Gemini thought_signature
            （``extra_content``）。仅 Gemini 家族模型保留，其余剥离。
        reasoning_field_all_turns: True 时所有 assistant 消息保证携带
            reasoning_content（无捕获内容时空串）。Kimi 保留式思考要求
            每个轮次都有该字段（空串 = "reasoned but empty"，官方 kimi-cli
            语义）；openai 格式 reactive 自愈强制模式下同样置位。

    Returns:
        list[dict[str, Any]]: OpenAI 格式的消息列表
    """
    openai_messages: list[dict[str, Any]] = []

    # 添加系统消息
    if system_prompt:
        openai_messages.append({"role": "system", "content": system_prompt})

    # 跟踪上一条 assistant 消息中尚未收到 tool_result 的 tool_use ID。
    # DeepSeek 等 strict OpenAI 兼容 provider 要求每个 tool_use 在紧接的
    # 下一条消息中有对应的 tool_result。会话中断、中途切换模型、会话恢复
    # 等场景可能导致 tool_result 缺失，此处自动补齐合成错误结果，
    # 避免 API 返回 400 "tool_use ids were found without tool_result"。
    pending_tool_use_ids: list[str] = []

    def _flush_pending() -> None:
        """为所有未收到结果的 tool_use 合成错误 tool 消息。

        文案使用 "Tool execution interrupted"（不含工具名），与运行时层
        （query.py）的 "Tool {name} interrupted" 区分，便于调试时定位
        合成来源。转换层无工具名信息，只有 tool_use_id。
        """
        for tid in pending_tool_use_ids:
            openai_messages.append({
                "role": "tool",
                "tool_call_id": tid,
                "content": "Tool execution interrupted",
            })
        pending_tool_use_ids.clear()

    for msg in messages:
        if msg.role == "assistant":
            # 新的 assistant 消息前，补齐上一轮未完成的 tool_use
            _flush_pending()
            openai_msg = _convert_assistant_message(
                msg, model=model, reasoning_field_all_turns=reasoning_field_all_turns,
                has_tools=has_tools,
            )
            openai_messages.append(openai_msg)
            # 记录本轮 tool_use ID，等待下一条消息中的 tool_result
            pending_tool_use_ids = [
                b.id for b in msg.content if isinstance(b, ToolUseBlock)
            ]
        elif msg.role == "user":
            # 用户消息可能包含文本、tool_result 或 media blocks
            tool_results = [b for b in msg.content if isinstance(b, ToolResultBlock)]
            text_blocks = [b for b in msg.content if isinstance(b, TextBlock)]
            media_blocks = [b for b in msg.content if isinstance(b, MediaBlock)]

            if tool_results:
                # 检查是否有缺失的 tool_result，合成错误结果补齐
                provided_ids = {tr.tool_use_id for tr in tool_results}
                for tid in pending_tool_use_ids:
                    if tid not in provided_ids:
                        openai_messages.append({
                            "role": "tool",
                            "tool_call_id": tid,
                            "content": "Tool execution interrupted",
                        })
                pending_tool_use_ids.clear()

                # 每个 tool result 成为独立的 role="tool" 消息
                # 注意：OpenAI tool 消息只接受字符串 content，不支持图片
                # 如果 tool result 包含媒体，额外生成一条 user 消息携带媒体
                for tr in tool_results:
                    if isinstance(tr.content, list):
                        # 提取文本和媒体部分
                        tr_media = [b for b in tr.content if isinstance(b, MediaBlock)]
                        openai_messages.append({
                            "role": "tool",
                            "tool_call_id": tr.tool_use_id,
                            "content": tr.text_content,
                        })
                        # 媒体内容通过独立的 user 消息传递
                        if tr_media:
                            media_parts: list[dict[str, Any]] = []
                            for mb in tr_media:
                                media_parts.append(_serialize_media_for_openai(mb))
                            openai_messages.append({
                                "role": "user",
                                "content": media_parts,
                            })
                    else:
                        openai_messages.append({
                            "role": "tool",
                            "tool_call_id": tr.tool_use_id,
                            "content": tr.content,
                        })
            else:
                # 用户消息不含 tool_result
                # 如果有 pending tool_use，先补齐合成结果
                _flush_pending()

            if text_blocks or media_blocks:
                text = "".join(b.text for b in text_blocks)
                if media_blocks:
                    parts: list[dict[str, Any]] = []
                    if text.strip():
                        parts.append({"type": "text", "text": text})
                    for mb in media_blocks:
                        parts.append(_serialize_media_for_openai(mb))
                    openai_messages.append({"role": "user", "content": parts})
                elif text.strip():
                    openai_messages.append({"role": "user", "content": text})
            if not tool_results and not text_blocks and not media_blocks:
                # 空用户消息（不应发生，但需优雅处理）
                openai_messages.append({"role": "user", "content": ""})

    # 处理尾部 orphaned tool_use（assistant 消息后无后续消息）
    _flush_pending()

    return openai_messages


def _convert_assistant_message(
    msg: ConversationMessage,
    *,
    model: str = "",
    reasoning_field_all_turns: bool = False,
    has_tools: bool = False,
) -> dict[str, Any]:
    """将 assistant ConversationMessage 转换为 OpenAI 格式

    支持思维模型（如 Kimi k2.5）的 providers 要求每个包含 tool calls 的 assistant
    消息都有 ``reasoning_content`` 字段。这里统一从 ThinkingBlock 回放 reasoning。

    Kimi（保留式思考）进一步要求**所有** assistant 轮都有该字段——空串表示
    "思考了但为空"，同样必须存在（官方 kimi-cli 语义），缺失字段才被拒绝。

    工具轮空文本的 ``content`` 线格式因供应商而异（官方实现互不相同）：
    DeepSeek 官方示例回放 ``""``（部分网关会拒绝 null）；
    Kimi 官方 kimi-cli 省略整个 content 键（"always accepted"，Kimi-for-Coding
    兼容层拒绝空文本 part）；其余保持既有行为（null）。

    Gemini 3 思考模型还会对每个 functionCall 附加 ``thought_signature``（通过
    ``extra_content`` 字段）。该签名必须原样回传，否则 API 返回 400。仅当目标
    ``model`` 属于 Gemini 家族时保留 ``extra_content``；严格 provider 会拒绝该字段。

    Args:
        msg: ConversationMessage 对象
        model: 目标模型名称，用于 Gemini thought_signature 门控与
            DeepSeek/Kimi 差异化线格式
        reasoning_field_all_turns: True 时所有 assistant 轮保证携带
            reasoning_content（无捕获内容时空串）

    Returns:
        dict[str, Any]: OpenAI 格式的消息
    """
    text_parts = [b.text for b in msg.content if isinstance(b, TextBlock)]
    tool_uses = [b for b in msg.content if isinstance(b, ToolUseBlock)]
    thinking_blocks = [b for b in msg.content if isinstance(b, ThinkingBlock)]

    openai_msg: dict[str, Any] = {"role": "assistant"}

    content, tagged_reasoning = split_thinking_from_text("".join(text_parts))
    if content:
        openai_msg["content"] = content
    elif tool_uses:
        if model_consumes_thinking_passback(model):
            openai_msg["content"] = ""
        elif model_requires_reasoning_field(model):
            # Kimi：省略 content 键（官方 kimi-cli）
            pass
        else:
            openai_msg["content"] = None
    else:
        # 确保 content 不为 None，否则 DeepSeek 等 API 会报错
        # "Invalid assistant message: content or tool_calls must be set"
        openai_msg["content"] = content or ""

    # reasoning_content 回放链：捕获内容 > DeepSeek 占位 > 空串
    reasoning = merge_reasoning_text(
        *(b.thinking for b in thinking_blocks),
        tagged_reasoning,
    )
    if reasoning:
        openai_msg["reasoning_content"] = reasoning
    elif model_consumes_thinking_passback(model) and has_tools:
        # DeepSeek v4 带工具时要求回传思考内容本身，缺失被判为未回传；
        # 缺块的轮次用占位文本补齐（空串是否被接受未证实，占位更稳）。
        # 纯聊天请求（无 tools）无需回传（官方文档：传了也会被忽略），
        # 不注入占位以免污染上下文
        openai_msg["reasoning_content"] = THINKING_PASSBACK_PLACEHOLDER
    elif (reasoning_field_all_turns or tool_uses) and has_tools:
        # Kimi 保留式思考 / reactive 自愈强制模式：所有轮携带字段（空串
        # 表示"思考了但为空"，官方 kimi-cli 语义）；其他思维模型的
        # tool-call 轮维持既有空串行为
        openai_msg["reasoning_content"] = ""

    if tool_uses:
        # Gemini 3 思考模型要求回传 thought_signature（extra_content）；
        # 严格 provider（Fireworks/Mistral 等）会拒绝未知字段，故按模型门控。
        keep_extra = _model_consumes_thought_signature(model)
        tool_calls: list[dict[str, Any]] = []
        for tu in tool_uses:
            tc: dict[str, Any] = {
                "id": tu.id,
                "type": "function",
                "function": {
                    "name": tu.name,
                    "arguments": json.dumps(tu.input),
                },
            }
            if keep_extra:
                extra = tu.provider_data.get("extra_content")
                if extra is not None:
                    tc["extra_content"] = extra
            tool_calls.append(tc)
        openai_msg["tool_calls"] = tool_calls

    return openai_msg


def _parse_assistant_response(response: Any) -> ConversationMessage:
    """将 OpenAI ChatCompletion 响应解析为 ConversationMessage
    
    Args:
        response: OpenAI API 响应对象
    
    Returns:
        ConversationMessage: 解析后的消息对象
    """
    choice = response.choices[0]
    message = choice.message
    content: list[ContentBlock] = []

    if message.content:
        plain_text, tagged_reasoning = split_thinking_from_text(str(message.content))
        if tagged_reasoning:
            content.append(ThinkingBlock(thinking=tagged_reasoning))
        if plain_text:
            content.append(TextBlock(text=plain_text))

    # 思考内容字段 fallback：reasoning_content > reasoning > reasoning_details（MiniMax）
    reasoning_content = getattr(message, "reasoning_content", None)
    if not reasoning_content:
        reasoning_content = getattr(message, "reasoning", None)
    if not reasoning_content:
        details = getattr(message, "reasoning_details", None)
        if details and isinstance(details, list) and len(details) > 0:
            first = details[0]
            reasoning_content = first.get("text", "") if isinstance(first, dict) else None
    if isinstance(reasoning_content, str) and reasoning_content.strip():
        merged = merge_reasoning_text(
            *(b.thinking for b in content if isinstance(b, ThinkingBlock)),
            reasoning_content,
        )
        content = [b for b in content if not isinstance(b, ThinkingBlock)]
        if merged:
            content.insert(0, ThinkingBlock(thinking=merged))

    if message.tool_calls:
        for tc in message.tool_calls:
            args = parse_tool_arguments(getattr(tc.function, "arguments", ""))
            # 保留 Gemini thought_signature（extra_content）
            extra = _extract_extra_content(tc)
            provider_data: dict[str, Any] = {}
            if extra is not None:
                provider_data["extra_content"] = extra
            content.append(ToolUseBlock(
                id=tc.id,
                name=tc.function.name,
                input=args,
                provider_data=provider_data,
            ))

    return ConversationMessage(role="assistant", content=content)


class OpenAICompatibleClient:
    """OpenAI 兼容 API 客户端

    用于 DashScope、GitHub Models 等 OpenAI 兼容 API。
    实现与 AnthropicApiClient 相同的 SupportsStreamingMessages 协议，
    因此可以在 agent 循环中作为直接替代品使用。

    Attributes:
        _client: AsyncOpenAI 客户端实例
        _force_reasoning_field: reactive 自愈记忆——端点出现过 reasoning_content
            回传校验 400 后置 True，后续请求强制所有 assistant 轮携带该字段
            （空串），避免每轮重复"失败一次再自愈"
        _disable_thinking: reactive 自愈终级记忆——强制补字段仍失败时置 True，
            后续请求显式发送 thinking.type: "disabled" 并去掉 reasoning_effort。
            **永久生效（客户端实例与 env 同生命周期），且会降低该端点的推理
            质量**——由回传检测器（is_reasoning_passback_error）的严格匹配
            兜底误判风险；若需恢复请重建客户端（切换 env / 重启）
    """

    def __init__(self, api_key: str, *, base_url: str | None = None, extra_headers: dict[str, str] | None = None,
                 model_resolver: Callable[[Any], Awaitable[tuple[str, dict[str, str]] | None]] | None = None,
                 gpt_models_use_responses: bool = False) -> None:
        kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        if extra_headers:
            kwargs["default_headers"] = extra_headers
        # 同 AnthropicApiClient：SDK 自建栈注入系统证书库（Steam++ MITM 兼容）
        import httpx

        from illusion.utils.http import create_trusted_ssl_context

        kwargs["http_client"] = httpx.AsyncClient(verify=create_trusted_ssl_context())
        self._client = AsyncOpenAI(**kwargs)
        self._force_reasoning_field = False
        self._disable_thinking = False
        # 「auto」等供应商路由模型的解析回调：请求模型名为 auto 时换取
        # 实际模型与每请求会话头（如 Copilot 的 Copilot-Session-Token）
        self._model_resolver = model_resolver
        # reactive 记忆：不支持 chat/completions 的模型（仅开放 Responses
        # API），首次探测到后直接走 Responses 路径，避免每次请求先吃 400
        self._responses_only_models: set[str] = set()
        # 按名字前馈：供应商（如 Copilot）的 gpt 系列模型统一走 Responses
        # API 时由构建方开启——避免逐模型试错，且不影响其他 OpenAI 兼容
        # 端点（它们默认的 gpt 模型在 chat/completions 上工作正常）
        self._gpt_models_use_responses = gpt_models_use_responses

    async def stream_message(
        self,
        request: ApiMessageRequest,
        *,
        extra_headers: dict[str, str] | None = None,
        force_responses: bool = False,
    ) -> AsyncIterator[ApiStreamEvent]:
        """流式生成文本增量和最终消息，匹配 Anthropic 客户端接口

        当消息中包含图片但模型不支持时，自动降级为文本描述并重试。

        Args:
            request: API 消息请求
            extra_headers: 每请求附加头（如 Copilot auto 的会话 token）
            force_responses: 显式强制 Responses API（多协议路由客户端按
                模型端点能力分流时传入；与按名字前馈互补）

        Yields:
            ApiStreamEvent: 流式事件
        """
        # 事前降级：按当前模型能力将不支持的媒体块转为文本占位，
        # 避免模型不支持时先失败一次再重试（切换模型后的历史媒体同理）；
        # 模型有图片能力时也会过滤线格式不支持的媒体类型（如 SVG），
        # 避免网关 422 拒绝后毒化该会话的后续所有请求
        # 「auto」模型解析：供应商路由模型（如 Copilot auto）在发送前
        # 换取实际模型与每请求会话头；解析失败给出明确错误，而不是把
        # "auto" 原样发给上游（必然 400）
        session_headers: dict[str, str] | None = (
            dict(extra_headers) if extra_headers else None
        )
        if request.model.strip().lower() == "auto" and self._model_resolver is not None:
            try:
                resolved = await self._model_resolver(request)
            except Exception as exc:
                # 解析器携带路由失败的具体原因（HTTP 状态/响应体摘要）
                raise RequestFailure(f"auto 模型解析失败：{exc}") from exc
            if resolved is None:
                raise RequestFailure(
                    "auto 模型解析失败：无法从供应商路由到具体模型，请检查网络后重试，或改用具体模型名"
                )
            effective_model, resolved_headers = resolved
            session_headers = {**(session_headers or {}), **(resolved_headers or {})}
            log.info("auto 模型已路由到实际模型: %s", effective_model)
            request = replace(request, model=effective_model)

        stripped = strip_media_if_unsupported(request.messages, request.capabilities)
        if stripped is not None:
            log.info(
                "Sending text placeholders for media blocks that cannot be "
                "accepted as images (model %s).",
                request.model,
            )
            request = replace(request, messages=stripped)

        last_error: Exception | None = None
        media_stripped = False
        # 重试边界：本次尝试已产出用户可感知的内容（非空文本/思考增量）后，
        # 重试前先发重置事件——消费方丢弃在途片段，按新请求的完整输出重放，
        # 避免重发内容在转录中重复
        produced_visible = False
        # 超时类失败已等待很久，单独限额，避免死端点耗尽全部重试预算
        timeout_retries = 0

        for attempt in range(MAX_RETRIES + 1):
            # 空闲超时随重试次数递增：重试越多，对慢端点的静默容忍越久
            idle_timeout = (
                STREAM_IDLE_TIMEOUT_SECONDS
                + attempt * STREAM_IDLE_TIMEOUT_RETRY_INCREMENT_SECONDS
            )
            try:
                async for event in self._stream_once(
                    request, extra_headers=session_headers, force_responses=force_responses,
                    idle_timeout=idle_timeout,
                ):
                    # 文本/思考增量或工具参数期事件已流出，都视为可见输出：
                    # 重试前必须先重置，避免旧工具预览/旧参数残留
                    if (
                        isinstance(event, (ApiToolCallStartedEvent, ApiToolInputDeltaEvent))
                        or (
                            isinstance(event, ApiTextDeltaEvent)
                            and (event.text or event.reasoning)
                        )
                    ):
                        produced_visible = True
                    yield event
                return
            except IllusionAgentApiError as exc:
                if (
                    not media_stripped
                    and _messages_have_media(request.messages)
                    and self._is_media_related_error(exc)
                ):
                    log.warning(
                        "Request failed, possibly due to unsupported image content. "
                        "Retrying with text descriptions instead of images.",
                    )
                    request = replace(
                        request,
                        messages=_strip_media_from_messages(request.messages),
                    )
                    media_stripped = True
                    continue
                # 瞬态失败（超时/连接/网络）：已翻译错误按错误文本二次放行
                # 进入重试，避免超时类错误不重试直接打断会话；已产出内容时
                # 先发重置事件
                if is_timeout_failure(exc):
                    timeout_retries += 1
                can_retry = (
                    is_transient_failure(exc)
                    and attempt < MAX_RETRIES
                    and timeout_retries <= MAX_TIMEOUT_RETRIES
                )
                if can_retry:
                    delay = get_retry_delay(attempt, exc)
                    log.warning(
                        "OpenAI API request failed (attempt %d/%d), retrying in %.1fs: %s",
                        attempt + 1, MAX_RETRIES + 1, delay, exc,
                    )
                    if produced_visible:
                        produced_visible = False
                        yield ApiStreamResetEvent()
                    yield ApiRetryEvent(
                        message=str(exc),
                        attempt=attempt + 1,
                        max_attempts=MAX_RETRIES + 1,
                        delay_seconds=delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            except Exception as exc:
                last_error = exc
                # 400 格式类错误体落盘（如思考回传校验失败），便于事后取证
                log_api_error(exc, provider="openai", model=request.model)
                # 思考/推理内容回传校验失败（DeepSeek/Kimi 等保留式思考模型
                # 400）：第 1 级强制所有 assistant 轮携带 reasoning_content
                # 重试；仍失败则第 2 级关闭思考重试（显式 thinking.type:
                # "disabled"——DeepSeek 等服务端默认开启思考，仅停止注入可能
                # 仍在思考模式）。两级状态都记忆在实例上，避免受影响端点每轮
                # 重复失败。注意：必须先于 media 检查——回传错误文案含
                # "content"，会被 _is_media_related_error 误判而丢图片。
                is_passback_error = (
                    getattr(exc, "status_code", None) == 400
                    and is_reasoning_passback_error(str(exc))
                )
                if is_passback_error and not self._disable_thinking:
                    if not self._force_reasoning_field:
                        # 第 1 级：强制所有 assistant 轮携带 reasoning_content
                        self._force_reasoning_field = True
                        log.warning(
                            "Reasoning passback validation failed; "
                            "retrying with reasoning_content on all "
                            "assistant turns.",
                        )
                        yield ApiRetryEvent(
                            message=str(exc),
                            attempt=attempt + 1,
                            max_attempts=MAX_RETRIES + 1,
                            delay_seconds=0.0,
                        )
                        continue
                    if self._detect_thinking_config(request.model) is not None:
                        # 第 2 级：仅当本客户端确实注入过思考配置时才有得关
                        self._disable_thinking = True
                        log.warning(
                            "Reasoning passback validation still failing; "
                            "retrying with thinking disabled.",
                        )
                        yield ApiRetryEvent(
                            message=str(exc),
                            attempt=attempt + 1,
                            max_attempts=MAX_RETRIES + 1,
                            delay_seconds=0.0,
                        )
                        continue
                    # 无思考注入可关：走通用错误路径
                elif (
                    not is_passback_error
                    and not media_stripped
                    and _messages_have_media(request.messages)
                    and self._is_media_related_error(exc)
                ):
                    log.warning(
                        "Request failed, possibly due to unsupported image content. "
                        "Retrying with text descriptions instead of images.",
                    )
                    request = replace(
                        request,
                        messages=_strip_media_from_messages(request.messages),
                    )
                    media_stripped = True
                    continue

                if is_timeout_failure(exc):
                    timeout_retries += 1
                # 超过最大重试次数、不可重试或超时重试超限：直接失败
                if (
                    attempt >= MAX_RETRIES
                    or not self._is_retryable(exc)
                    or timeout_retries > MAX_TIMEOUT_RETRIES
                ):
                    raise self._translate_error(exc) from exc

                # 计算延迟并发送重试事件（指数退避 + 抖动，Retry-After 优先）；
                # 已产出内容时先发重置事件
                delay = get_retry_delay(attempt, exc)
                log.warning(
                    "OpenAI API request failed (attempt %d/%d), retrying in %.1fs: %s",
                    attempt + 1, MAX_RETRIES + 1, delay, exc,
                )
                if produced_visible:
                    produced_visible = False
                    yield ApiStreamResetEvent()
                yield ApiRetryEvent(
                    message=str(exc),
                    attempt=attempt + 1,
                    max_attempts=MAX_RETRIES + 1,
                    delay_seconds=delay,
                )
                await asyncio.sleep(delay)

        if last_error is not None:
            raise self._translate_error(last_error) from last_error

    def _responses_only(self) -> set[str]:
        """返回"仅开放 Responses API"的模型记忆集（惰性初始化兼容测试构造）"""
        models = getattr(self, "_responses_only_models", None)
        if models is None:
            models = set()
            self._responses_only_models = models
        return models

    async def _stream_once(
        self,
        request: ApiMessageRequest,
        *,
        extra_headers: dict[str, str] | None = None,
        force_responses: bool = False,
        idle_timeout: float = STREAM_IDLE_TIMEOUT_SECONDS,
    ) -> AsyncIterator[ApiStreamEvent]:
        """单次尝试：流式 OpenAI 聊天完成

        Args:
            request: API 消息请求
            extra_headers: 每请求附加头（如 Copilot auto 的会话 token）
            force_responses: 显式强制 Responses API（多协议路由分流）
            idle_timeout: 流式空闲超时（秒），单事件等待超过即视为连接停滞

        Yields:
            ApiStreamEvent: 流式事件
        """
        # Kimi 保留式思考 / reactive 自愈强制模式：所有 assistant 轮携带
        # reasoning_content（空串 = "reasoned but empty"，官方 kimi-cli 语义）。
        # 思考被自愈关闭后回传要求解除，不再强制；Kimi 的思考注入本身是
        # effort 门控的（见下），未开启思考时同样不强制字段。
        # 无 tools 的纯聊天请求不注入任何合成 reasoning 字段（官方文档：
        # reasoning_content 无需回传，传了也会被忽略）；占位/强制仅服务于
        # 带 tools 时的回传校验
        reasoning_field_all_turns = (
            bool(request.tools)
            and not self._disable_thinking
            and (
                self._force_reasoning_field
                or (
                    model_requires_reasoning_field(request.model)
                    and request.effort is not None
                )
            )
        )
        openai_messages = _convert_messages_to_openai(
            request.messages, request.system_prompt, model=request.model,
            reasoning_field_all_turns=reasoning_field_all_turns,
            has_tools=bool(request.tools),
        )
        openai_tools = _convert_tools_to_openai(request.tools) if request.tools else None

        # 按名字前馈（供应商开关启用的 gpt/codex 系列）或已探测为
        # "仅开放 Responses API"的模型：直接走 responses，避免先尝试
        # chat/completions 再回退
        if (
            force_responses
            or self._should_use_responses_api(request.model)
            or request.model in self._responses_only()
        ):
            log.info("Model %s routed to Responses API by name dispatch", request.model)
            async for event in self._stream_via_responses_api(
                request, openai_messages, openai_tools, extra_headers=extra_headers,
                idle_timeout=idle_timeout,
            ):
                yield event
            return

        params: dict[str, Any] = {
            "model": request.model,
            "messages": openai_messages,
            "max_tokens": request.max_tokens,
            "stream": True,
            # 官方 Kimi CLI（kosong/kimi.py）在带工具的流式请求中同样保留
            # stream_options，历史上的全局移除是为绕开 Kimi 的错误 folklore，
            # 代价是所有 openai 格式 env 的 usage 统计失效，已移除。
            "stream_options": {"include_usage": True},
        }
        if openai_tools:
            params["tools"] = openai_tools

        # Kimi（Moonshot）：使用 max_completion_tokens 参数名（max_tokens 为
        # 已废弃别名，官方 kimi-cli 统一归一化为新名）
        if "kimi" in request.model.lower() and "max_tokens" in params:
            params["max_completion_tokens"] = params.pop("max_tokens")

        # 自动注入供应商思考配置。
        # - reactive 自愈降级后：显式发送 thinking.type: "disabled"，而非仅
        #   停止注入——DeepSeek 等服务端默认开启思考的供应商，仅停止注入
        #   可能仍在思考模式，回传校验依旧生效（官方 kimi.py with_thinking
        #   的 disabled 形态）。
        # - Kimi：仅当用户显式配置了推理强度（effort）时注入（对齐官方
        #   kimi-cli 的 opt-in 语义；非思考 Kimi 模型可能拒绝 thinking 参数，
        #   且该类错误不属于回传校验、无法被自愈捕获）。
        detected_thinking = self._detect_thinking_config(request.model)
        if self._disable_thinking:
            auto_thinking = (
                {"thinking": {"type": "disabled"}}
                if detected_thinking and "thinking" in detected_thinking
                else None
            )
        elif (
            detected_thinking
            and "kimi" in request.model.lower()
            and request.effort is None
        ):
            auto_thinking = None
        else:
            auto_thinking = detected_thinking
        user_extra_body = request.extra_body or {}
        # Kimi 的会话级缓存路由键（官方 kimi-cli 以 session_id 传入，稳定
        # 前缀缓存命中）。走 extra_body 合并到请求体顶层——该参数不在
        # 旧版 openai SDK 的类型签名里，直传会在旧环境 TypeError
        if request.prompt_cache_key and "kimi" in request.model.lower():
            user_extra_body = {**user_extra_body, "prompt_cache_key": request.prompt_cache_key}

        # effort 字段处理（供应商差异适配）
        if request.effort is not None and not self._disable_thinking:
            model_lower = request.model.lower()
            effort_val = request.effort.value

            # Gemini：不传 reasoning_effort（与 thinking_config 互斥，已通过 extra_body 注入）
            # Qwen：不支持 reasoning_effort（用 thinking_budget），跳过
            if not model_lower.startswith(("gemini", "qwen")):
                params["reasoning_effort"] = effort_val

        # extra_body 合并（用户显式配置优先覆盖自动检测）
        merged_extra_body = {**(auto_thinking or {}), **user_extra_body}
        if merged_extra_body:
            params["extra_body"] = merged_extra_body

        # 流式文本增量时收集完整响应
        collected_content = ""
        collected_reasoning = ""
        collected_tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        # Gemini 通过 delta.content 返回 <thought> 标签包裹的思考内容，
        # 需要实时分离以避免思考过程与助手回复混在一起显示。
        thought_processor = _StreamingThoughtTagProcessor()
        usage_data: dict[str, int] = {}

        try:
            stream = await self._client.chat.completions.create(
                **params, extra_headers=extra_headers
            )
        except Exception as exc:
            # 检查是否为 effort 不支持错误
            if self._is_effort_unsupported_error(exc) and request.effort is not None:
                # 直接向用户反馈错误，不进行降级
                raise RequestFailure(
                    f"当前模型不支持推理强度 '{request.effort.value}'，请尝试使用其他推理强度级别（如 low/medium/high）"
                ) from exc
            # 模型不支持 chat/completions（仅开放 Responses API，如 Copilot
            # 新版模型）：自动回退 Responses 路径（含 auto 路由选中的模型）
            if self._is_api_unsupported_for_model_error(exc):
                self._responses_only().add(request.model)
                log.info(
                    "Model %s is not accessible via chat/completions; "
                    "falling back to Responses API.",
                    request.model,
                )
                async for event in self._stream_via_responses_api(
                    request, openai_messages, openai_tools, extra_headers=extra_headers,
                    idle_timeout=idle_timeout,
                ):
                    yield event
                return
            raise
        # 空闲超时守卫：连接停滞（网关挂起等）时尽早抛出可重试超时，
        # 而不是等 SDK 底层读超时
        async for chunk in with_stream_idle_timeout(stream, idle_timeout):
            if not chunk.choices:
                # 仅使用量块（某些 providers 在最后发送）
                usage = _extract_chunk_usage(chunk)
                if usage is not None:
                    usage_data = _extract_openai_usage(usage)
                continue

            delta = chunk.choices[0].delta
            chunk_finish = chunk.choices[0].finish_reason

            if chunk_finish:
                finish_reason = chunk_finish

            # 收集思维模型的思考内容（兼容 GLM、Gemini、DeepSeek、MiniMax 等）
            reasoning_piece = getattr(delta, "reasoning_content", None)
            if not reasoning_piece:
                reasoning_piece = getattr(delta, "reasoning", None)
            if not reasoning_piece:
                # MiniMax 通过 reasoning_details 返回思考内容
                details = getattr(delta, "reasoning_details", None)
                if details and isinstance(details, list) and len(details) > 0:
                    first = details[0]
                    reasoning_piece = first.get("text", "") if isinstance(first, dict) else ""
            reasoning_piece = reasoning_piece or ""
            if reasoning_piece:
                collected_reasoning += reasoning_piece
                yield ApiTextDeltaEvent(text="", reasoning=reasoning_piece)

            # 向用户流式传输文本内容
            if delta.content:
                collected_content += delta.content
                # 通过流式处理器实时分离 <thought> 标签包裹的思考内容，
                # 避免 Gemini 的思考过程与助手回复混在一起显示。
                for text_part, reasoning_part in thought_processor.feed(delta.content):
                    if reasoning_part:
                        collected_reasoning += reasoning_part
                        yield ApiTextDeltaEvent(text="", reasoning=reasoning_part)
                    if text_part:
                        yield ApiTextDeltaEvent(text=text_part)

            # 收集工具调用
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in collected_tool_calls:
                        collected_tool_calls[idx] = {
                            "id": "",
                            "name": "",
                            "arguments": "",
                            "extra_content": None,
                            "started": False,
                            "emitted_arguments": 0,
                        }
                    entry = collected_tool_calls[idx]
                    if tc_delta.id and not entry["id"]:
                        entry["id"] = tc_delta.id
                    # 捕获 Gemini thought_signature（通过 extra_content 字段返回）
                    extra = _extract_extra_content(tc_delta)
                    if extra is not None:
                        entry["extra_content"] = extra
                    if tc_delta.function:
                        if tc_delta.function.name:
                            entry["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            entry["arguments"] += tc_delta.function.arguments
                    # 身份齐全后先发开始事件，再补发累计参数；首段即使
                    # 早于 ID 到达也不会丢失。
                    if entry["name"] and entry["id"]:
                        if not entry["started"]:
                            entry["started"] = True
                            yield ApiToolCallStartedEvent(
                                tool_name=entry["name"], tool_use_id=entry["id"],
                            )
                        partial = entry["arguments"][entry["emitted_arguments"]:]
                        if partial:
                            entry["emitted_arguments"] = len(entry["arguments"])
                            yield ApiToolInputDeltaEvent(
                                tool_use_id=entry["id"], delta=partial, tool_name=entry["name"],
                            )

            # chunk 中的使用量（如果 provider 发送；兼容 Moonshot 的
            # choices[0] 非标准位置）
            usage = _extract_chunk_usage(chunk)
            if usage is not None:
                usage_data = _extract_openai_usage(usage)

        # 刷出流式思考标签处理器中可能残留的内容
        for text_part, reasoning_part in thought_processor.flush():
            if reasoning_part:
                collected_reasoning += reasoning_part
                yield ApiTextDeltaEvent(text="", reasoning=reasoning_part)
            if text_part:
                yield ApiTextDeltaEvent(text=text_part)

        # 构建最终 ConversationMessage
        content: list[ContentBlock] = []
        cleaned_text, tagged_reasoning = split_thinking_from_text(collected_content)
        if cleaned_text:
            content.append(TextBlock(text=cleaned_text))

        for _idx in sorted(collected_tool_calls.keys()):
            tc = collected_tool_calls[_idx]
            # 跳过某些 provider 发送的空/幻影工具调用
            if not tc["name"]:
                continue
            args = parse_tool_arguments(tc["arguments"])
            # 保留 Gemini thought_signature（extra_content）以便后续请求回传
            provider_data: dict[str, Any] = {}
            if tc.get("extra_content") is not None:
                provider_data["extra_content"] = tc["extra_content"]
            content.append(ToolUseBlock(
                name=tc["name"],
                input=args,
                provider_data=provider_data,
                # 未提供 ID 时由 ToolUseBlock 分配，执行和结果均沿用该 ID。
                **({"id": tc["id"]} if tc["id"] else {}),
            ))

        merged_reasoning = merge_reasoning_text(collected_reasoning, tagged_reasoning)
        if merged_reasoning:
            content.insert(0, ThinkingBlock(thinking=merged_reasoning))

        final_message = ConversationMessage(
            role="assistant",
            content=content,
        )

        yield ApiMessageCompleteEvent(
            message=final_message,
            usage=UsageSnapshot(
                input_tokens=usage_data.get("input_tokens", 0),
                output_tokens=usage_data.get("output_tokens", 0),
                cache_read_input_tokens=usage_data.get("cache_read_input_tokens", 0),
                cache_creation_input_tokens=usage_data.get(
                    "cache_creation_input_tokens", 0
                ),
            ),
            stop_reason=finish_reason,
        )

    def _should_use_responses_api(self, model: str) -> bool:
        """判断是否应使用 Responses API 而非 chat/completions

        按模型名前馈（仅供应商开关启用时，如 Copilot）：gpt 系列（含
        gpt-*-codex 命名）直接走 Responses，避免"先试 chat 再回退"的
        固定延迟。codex 认证本身由专用 CodexApiClient 承担，本客户端
        不再按 codex 名字特判——普通 OpenAI 兼容端点按名字无可靠依据
        区分端点能力，交给失败回退兜底。

        Args:
            model: 模型名称

        Returns:
            bool: 是否使用 Responses API
        """
        if not getattr(self, "_gpt_models_use_responses", False):
            return False
        model_lower = model.lower()
        return "gpt" in model_lower or "codex" in model_lower

    @staticmethod
    def _detect_thinking_config(model: str) -> dict[str, Any] | None:
        """根据模型名自动检测供应商并构建思考配置 extra_body

        部分供应商（如 GLM、Gemini、Qwen）需要通过 extra_body 显式启用
        思考模式才会返回 reasoning_content。此方法自动检测模型名并构建
        对应的 extra_body 配置。

        Args:
            model: 模型名称

        Returns:
            extra_body 字典，或 None（不需要特殊配置）
        """
        model_lower = model.lower()

        # DeepSeek — 默认开启思考，显式传更可靠
        if "deepseek" in model_lower:
            return {"thinking": {"type": "enabled"}}

        # Kimi（月之暗面）— 思考开关与 DeepSeek 同构（thinking.type，官方
        # kimi-cli 同款线格式）。K2 Thinking 系列为保留式思考，开启后要求
        # 所有 assistant 轮回传 reasoning_content（见 model_requires_reasoning_field）
        if "kimi" in model_lower:
            return {"thinking": {"type": "enabled"}}

        # Doubao（豆包）— 默认关闭，需显式启用，结构同 DeepSeek
        if model_lower.startswith("doubao"):
            return {"thinking": {"type": "enabled"}}

        # GLM（智谱）— 动态思考但不返回内容，需显式启用 + 保留式思考
        if model_lower.startswith("glm"):
            return {"thinking": {"type": "enabled", "clear_thinking": False}}

        # Gemini — 需要 include_thoughts 才返回思考内容
        # 注意：Gemini OpenAI 兼容端点要求 google 字段嵌套在 extra_body 内
        if model_lower.startswith("gemini") and not model_lower.startswith("gemma"):
            return {"extra_body": {"google": {"thinking_config": {"include_thoughts": True}}}}

        # Qwen — 混合模式，显式启用
        if model_lower.startswith("qwen"):
            return {"enable_thinking": True}

        # StepFun — 默认关闭，需显式启用，结构同 Qwen
        if model_lower.startswith("step"):
            return {"enable_thinking": True}

        # MiMo / Mistral / xAI / MiniMax — 不需要 extra_body
        # （Kimi 已上移为独立分支：thinking.type 开关 + 保留式思考回传）
        return None

    @staticmethod
    def _is_media_related_error(exc: Exception) -> bool:
        """检查错误是否可能由图片内容导致（用于优雅降级判断）

        包括：JSON 解析错误、400/404/422 错误中与 content/image 相关的消息、
        空响应（某些模型遇到 image_url 直接返回空内容）。
        422 是 vLLM 等网关对不支持的媒体类型（如 image/svg+xml）返回
        "unknown variant `image/svg+xml`" 时的状态码，必须同样触发降级。

        注意：错误可能已被 _translate_error 转为 IllusionAgentApiError，
        此时 status_code 属性丢失，需从消息字符串中判断。
        """
        error_msg = str(exc).lower()
        status = getattr(exc, "status_code", None)

        # 从错误消息字符串中提取状态码（适配已翻译的异常）
        if status is None:
            for code in (404, 400, 422):
                if f"error code: {code}" in error_msg:
                    status = code
                    break

        # JSON 解析错误：模型返回空响应（遇到不支持的 image_url）
        if "expecting value" in error_msg:
            return True

        # 400/404/422 错误且包含图片/内容相关关键词
        return status in {400, 404, 422} and any(
            kw in error_msg for kw in ("image", "media", "content", "param", "unsupported")
        )

    @staticmethod
    def _is_api_unsupported_for_model_error(exc: Exception) -> bool:
        """检测是否为"模型不支持 chat/completions 端点"错误

        部分新模型（如 Copilot 新版模型）仅在 Responses API 开放；以
        chat/completions 调用时返回 400 与错误码 ``unsupported_api_for_model``
        （文案 "model ... is not accessible via the /chat/completions endpoint"）。
        """
        error_msg = str(exc).lower()
        return (
            "unsupported_api_for_model" in error_msg
            or "not accessible via the /chat/completions" in error_msg
        )

    @staticmethod
    def _is_effort_unsupported_error(exc: Exception) -> bool:
        """检测是否为 effort 字段不支持导致的错误

        Args:
            exc: 异常对象

        Returns:
            bool: 是否为 effort 不支持错误
        """
        error_msg = str(exc).lower()
        # 检测常见的 effort 不支持错误消息
        effort_keywords = ["effort", "reasoning_effort", "reasoning effort"]
        unsupported_keywords = ["not supported", "unsupported", "invalid", "unknown"]

        # 检查是否包含 effort 相关关键词
        has_effort_keyword = any(keyword in error_msg for keyword in effort_keywords)
        # 检查是否包含不支持相关关键词
        has_unsupported_keyword = any(keyword in error_msg for keyword in unsupported_keywords)

        # 检查特定的错误模式：unknown variant `max`/`xhigh` 等
        has_variant_error = "unknown variant" in error_msg and any(
            level in error_msg for level in ["max", "xhigh", "low", "medium", "high"]
        )

        return (has_effort_keyword and has_unsupported_keyword) or has_variant_error

    def _convert_messages_to_responses(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None,
    ) -> list[dict[str, Any]]:
        """将 OpenAI 聊天格式消息转换为 Responses API 输入格式"""
        items: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                items.append({"role": "system", "content": content})
            elif role == "assistant" and msg.get("tool_calls"):
                # assistant 消息带 tool_calls：拆分为 message + function_call items
                text_parts = []
                if isinstance(content, str) and content:
                    text_parts.append({"type": "output_text", "text": content})
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text":
                            text_parts.append({"type": "output_text", "text": part.get("text", "")})
                if text_parts:
                    items.append({"type": "message", "role": "assistant", "content": text_parts})
                for tc in msg["tool_calls"]:
                    func = tc.get("function", {})
                    items.append({
                        "type": "function_call",
                        "call_id": tc.get("id", ""),
                        "name": func.get("name", ""),
                        "arguments": func.get("arguments", "{}"),
                    })
            elif role == "tool":
                # tool 结果消息 → function_call_output item
                if isinstance(content, list):
                    text_items: list[str] = [
                        str(p.get("text", "")) for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    output = " ".join(text_items) if text_items else json.dumps(content, ensure_ascii=False)
                else:
                    output = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                items.append({
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id", ""),
                    "output": output,
                })
            else:
                # user / assistant 纯文本消息
                text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                items.append({
                    "type": "message",
                    "role": role,
                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                })
        return items

    @staticmethod
    def _convert_tools_to_responses(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        """将 OpenAI function-calling 工具格式转换为 Responses API 格式"""
        if not tools:
            return None
        result = []
        for tool in tools:
            func = tool.get("function", {})
            result.append({
                "type": "function",
                "name": func.get("name", ""),
                "description": func.get("description", ""),
                "parameters": func.get("parameters", {}),
            })
        return result

    async def _stream_via_responses_api(
        self,
        request: ApiMessageRequest,
        openai_messages: list[dict[str, Any]],
        openai_tools: list[dict[str, Any]] | None,
        *,
        extra_headers: dict[str, str] | None = None,
        idle_timeout: float = STREAM_IDLE_TIMEOUT_SECONDS,
    ) -> AsyncIterator[ApiStreamEvent]:
        """通过 OpenAI Responses API 流式生成（chat/completions 不可用时的回退方案）

        Args:
            request: API 消息请求
            openai_messages: 已转换的 OpenAI 消息列表
            openai_tools: OpenAI 工具定义列表（可为 None）
            extra_headers: 每请求附加头
            idle_timeout: 流式空闲超时（秒），单事件等待超过即视为连接停滞
        """
        from openai.types.responses import (
            ResponseCompletedEvent,
            ResponseFunctionCallArgumentsDeltaEvent,
            ResponseFunctionCallArgumentsDoneEvent,
            ResponseOutputItemAddedEvent,
            ResponseTextDeltaEvent,
        )

        input_items = self._convert_messages_to_responses(openai_messages, request.system_prompt)
        resp_tools = self._convert_tools_to_responses(openai_tools)

        params: dict[str, Any] = {
            "model": request.model,
            "input": input_items,
        }
        if request.system_prompt:
            params["instructions"] = request.system_prompt
        if request.max_tokens:
            params["max_output_tokens"] = request.max_tokens
        if resp_tools:
            params["tools"] = resp_tools
        # 添加 effort 字段
        if request.effort is not None:
            params["reasoning"] = {"effort": request.effort.value}

        collected_content = ""
        collected_reasoning = ""
        collected_tool_calls: dict[int, dict[str, Any]] = {}
        usage_data: dict[str, int] = {}

        async with self._client.responses.stream(**params, extra_headers=extra_headers) as stream:
            # 空闲超时守卫：与 chat/completions 路径同一语义
            async for event in with_stream_idle_timeout(stream, idle_timeout):
                if isinstance(event, ResponseTextDeltaEvent):
                    collected_content += event.delta
                    yield ApiTextDeltaEvent(text=event.delta)
                    continue

                event_type = str(getattr(event, "type", "") or "")
                if event_type in {
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_text.delta",
                    "response.output_text.reasoning.delta",
                }:
                    delta = getattr(event, "delta", "")
                    if isinstance(delta, str) and delta:
                        collected_reasoning += delta
                        yield ApiTextDeltaEvent(text="", reasoning=delta)
                    continue

                if isinstance(event, ResponseOutputItemAddedEvent):
                    item = event.item
                    if getattr(item, "type", None) == "function_call":
                        idx = event.output_index
                        tool_name = getattr(item, "name", "")
                        tool_use_id = getattr(item, "call_id", "") or getattr(item, "id", "")
                        collected_tool_calls[idx] = {
                            "id": tool_use_id,
                            "name": tool_name,
                            "arguments": "",
                        }
                        # 工具调用开始：模型刚开始生成工具调用时立即通知
                        if tool_name:
                            yield ApiToolCallStartedEvent(
                                tool_name=tool_name,
                                tool_use_id=tool_use_id,
                            )

                elif isinstance(event, ResponseFunctionCallArgumentsDeltaEvent):
                    idx = event.output_index
                    if idx in collected_tool_calls:
                        collected_tool_calls[idx]["arguments"] += event.delta
                        entry = collected_tool_calls[idx]
                        if entry["id"] and event.delta:
                            yield ApiToolInputDeltaEvent(
                                tool_use_id=entry["id"],
                                delta=event.delta,
                                tool_name=entry["name"],
                            )

                elif isinstance(event, ResponseFunctionCallArgumentsDoneEvent):
                    idx = event.output_index
                    if idx in collected_tool_calls:
                        collected_tool_calls[idx]["arguments"] = event.arguments

                elif isinstance(event, ResponseCompletedEvent):
                    resp = event.response
                    if hasattr(resp, "usage") and resp.usage:
                        # Responses API：input_tokens 含缓存，命中在 input_tokens_details.cached_tokens
                        usage_data = _extract_openai_usage(resp.usage)

        # 构建最终消息
        content: list[ContentBlock] = []
        cleaned_text, tagged_reasoning = split_thinking_from_text(collected_content)
        if cleaned_text:
            content.append(TextBlock(text=cleaned_text))

        for _idx in sorted(collected_tool_calls.keys()):
            tc = collected_tool_calls[_idx]
            if not tc["name"]:
                continue
            args = parse_tool_arguments(tc["arguments"])
            content.append(ToolUseBlock(
                id=tc["id"],
                name=tc["name"],
                input=args,
            ))

        merged_reasoning = merge_reasoning_text(collected_reasoning, tagged_reasoning)
        if merged_reasoning:
            content.insert(0, ThinkingBlock(thinking=merged_reasoning))

        final_message = ConversationMessage(role="assistant", content=content)
        yield ApiMessageCompleteEvent(
            message=final_message,
            usage=UsageSnapshot(
                input_tokens=usage_data.get("input_tokens", 0),
                output_tokens=usage_data.get("output_tokens", 0),
                cache_read_input_tokens=usage_data.get("cache_read_input_tokens", 0),
                cache_creation_input_tokens=usage_data.get(
                    "cache_creation_input_tokens", 0
                ),
            ),
            stop_reason="stop",
        )

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """检查异常是否可重试

        Args:
            exc: 待检查的异常

        Returns:
            bool: 是否可重试
        """
        status = getattr(exc, "status_code", None)
        if status and status in {429, 500, 502, 503}:
            return True
        # SDK 的连接类错误（超时/断连/DNS 失败）：继承 APIError 但无状态码
        if isinstance(exc, (APIConnectionError, APITimeoutError)):
            return True
        return isinstance(exc, (ConnectionError, TimeoutError, OSError))

    @staticmethod
    def _translate_error(exc: Exception) -> IllusionAgentApiError:
        """转换错误为统一异常类型
        
        Args:
            exc: 原始异常
        
        Returns:
            IllusionAgentApiError: 统一异常类型
        """
        status = getattr(exc, "status_code", None)
        msg = str(exc)
        # 请求体过大（网关 413）：独立类型，供上层触发响应式压缩后重试
        if is_payload_too_large(status, msg):
            return PayloadTooLargeFailure(msg)
        if status == 401 or status == 403:
            return AuthenticationFailure(msg)
        if status == 429:
            return RateLimitFailure(msg)
        return RequestFailure(msg)
