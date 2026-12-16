"""Tests for compaction and token estimation helpers."""

from __future__ import annotations

from illusion.engine.messages import (
    ConversationMessage,
    MediaBlock,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from illusion.services import (
    compact_messages,
    create_compact_boundary_marker,
    estimate_conversation_tokens,
    estimate_message_tokens,
    estimate_tokens,
    get_messages_after_compact_boundary,
    is_compact_boundary_marker,
    strip_images_from_messages,
    summarize_messages,
)
from illusion.services.compact import (
    COMPACT_BOUNDARY_PREFIX,
    _ensure_message_alternation,
)


def test_token_estimation_helpers():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_message_tokens(["abcd", "abcdefgh"]) == 3


def test_token_estimation_cjk():
    """CJK 文字应该使用更密集的估算。"""
    cjk_tokens = estimate_tokens("你好世界")
    assert cjk_tokens >= 2  # 4 个 CJK 字符，/2 = 2
    eng_tokens = estimate_tokens("abcd")
    assert eng_tokens == 1  # 4 个英文字符，/4 = 1


def test_compact_and_summarize_messages():
    messages = [
        ConversationMessage(role="user", content=[TextBlock(text="first question")]),
        ConversationMessage(role="assistant", content=[TextBlock(text="first answer")]),
        ConversationMessage(role="user", content=[TextBlock(text="second question")]),
        ConversationMessage(role="assistant", content=[TextBlock(text="second answer")]),
    ]

    summary = summarize_messages(messages, max_messages=2)
    assert "user: second question" in summary
    assert "assistant: second answer" in summary

    compacted = compact_messages(messages, preserve_recent=2)
    # compacted 应包含：summary(user) + boundary(assistant) + 2 preserved
    assert len(compacted) >= 3
    assert "[conversation summary]" in compacted[0].text
    assert estimate_conversation_tokens(compacted) >= 1


def test_compact_boundary_marker():
    """测试压缩边界标记的创建和识别。"""
    marker = create_compact_boundary_marker()
    assert marker.role == "assistant"
    assert is_compact_boundary_marker(marker)
    assert marker.text.strip() == COMPACT_BOUNDARY_PREFIX

    # 普通消息不应被识别为边界标记
    normal = ConversationMessage(role="assistant", content=[TextBlock(text="hello")])
    assert not is_compact_boundary_marker(normal)


def test_get_messages_after_compact_boundary():
    """测试获取边界标记后的消息。"""
    messages = [
        ConversationMessage.from_user_text("before1"),
        create_compact_boundary_marker(),
        ConversationMessage.from_user_text("after1"),
        ConversationMessage(role="assistant", content=[TextBlock(text="after2")]),
    ]

    after = get_messages_after_compact_boundary(messages)
    assert len(after) == 2
    assert after[0].text == "after1"

    # 没有边界标记时返回所有消息
    no_boundary = [
        ConversationMessage.from_user_text("msg1"),
        ConversationMessage(role="assistant", content=[TextBlock(text="msg2")]),
    ]
    assert get_messages_after_compact_boundary(no_boundary) == no_boundary


def test_ensure_message_alternation():
    """测试消息角色交替修复。"""
    # 连续两条 user 消息
    messages = [
        ConversationMessage.from_user_text("msg1"),
        ConversationMessage.from_user_text("msg2"),
    ]
    fixed = _ensure_message_alternation(messages)
    roles = [m.role for m in fixed]
    # 应该在两条 user 之间插入 assistant
    assert roles == ["user", "assistant", "user"]

    # 连续两条 assistant 消息
    messages2 = [
        ConversationMessage(role="assistant", content=[TextBlock(text="a1")]),
        ConversationMessage(role="assistant", content=[TextBlock(text="a2")]),
    ]
    fixed2 = _ensure_message_alternation(messages2)
    roles2 = [m.role for m in fixed2]
    # 第一条 assistant 前面应插入 user，两条 assistant 之间也应插入 user
    assert roles2[0] == "user"  # 插入的前置 user
    assert "assistant" in roles2
    assert "user" in roles2

    # 正常交替不需要修复
    messages3 = [
        ConversationMessage.from_user_text("q"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a")]),
    ]
    fixed3 = _ensure_message_alternation(messages3)
    assert len(fixed3) == 2
    assert fixed3[0].role == "user"
    assert fixed3[1].role == "assistant"


def test_strip_images_from_messages():
    """测试图片剥离功能。"""
    messages = [
        ConversationMessage(
            role="user",
            content=[
                TextBlock(text="Here is an image:"),
                MediaBlock(
                    file_path="/test/image.png",
                    media_type="image/png",
                    data="base64data",
                ),
            ],
        ),
    ]

    stripped = strip_images_from_messages(messages)
    assert len(stripped) == 1
    # MediaBlock 应被替换为 TextBlock
    assert len(stripped[0].content) == 2
    assert isinstance(stripped[0].content[0], TextBlock)
    assert isinstance(stripped[0].content[1], TextBlock)
    assert "image" in stripped[0].content[1].text.lower()
    # 原始消息不应被修改
    assert isinstance(messages[0].content[1], MediaBlock)


def test_estimate_message_tokens_with_tool_results():
    """测试包含工具结果的消息 Token 估算。"""
    from illusion.services.compact import estimate_message_tokens as estimate_msg_tokens

    messages = [
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(
                    tool_use_id="tool_1",
                    content="This is a long tool result content that should be counted",
                    is_error=False,
                ),
            ],
        ),
    ]
    tokens = estimate_msg_tokens(messages)
    assert tokens > 0


def test_compact_messages_preserves_alternation():
    """测试 compact_messages 输出的消息角色交替正确。"""
    messages = [
        ConversationMessage.from_user_text("q1"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a1")]),
        ConversationMessage.from_user_text("q2"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a2")]),
        ConversationMessage.from_user_text("q3"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a3")]),
        ConversationMessage.from_user_text("q4"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a4")]),
    ]

    compacted = compact_messages(messages, preserve_recent=2)
    # 验证没有连续相同角色
    for i in range(1, len(compacted)):
        if compacted[i - 1].role == compacted[i].role:
            # 边界标记可以是空的 assistant，这是允许的
            assert is_compact_boundary_marker(compacted[i - 1]) or is_compact_boundary_marker(compacted[i])


def test_safe_split_preserves_tool_pairs():
    """测试安全分割不会切断 tool_use/tool_result 对。"""
    from illusion.services.compact import _find_safe_split_index

    # 构造消息：assistant 含 tool_use → user 含 tool_result
    messages = [
        ConversationMessage.from_user_text("q1"),
        ConversationMessage(
            role="assistant",
            content=[
                TextBlock(text="let me read that"),
                ToolUseBlock(id="tool_1", name="read_file", input={"path": "/a.py"}),
            ],
        ),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="tool_1", content="file content of a.py", is_error=False),
            ],
        ),
        ConversationMessage.from_user_text("q2"),
        ConversationMessage(
            role="assistant",
            content=[
                TextBlock(text="now I'll edit"),
                ToolUseBlock(id="tool_2", name="edit_file", input={"path": "/b.py"}),
            ],
        ),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="tool_2", content="edit applied", is_error=False),
            ],
        ),
        ConversationMessage.from_user_text("q3"),
        ConversationMessage(role="assistant", content=[TextBlock(text="done")]),
    ]

    # preserve_recent=4 会从后往前数 4 条消息（tool_2 result, q3, done）
    # 但 tool_2 result 需要对应的 tool_use，所以 split 应该前移
    split = _find_safe_split_index(messages, preserve_recent=4)
    # split 应该包含 tool_2 的 assistant 消息
    newer = messages[split:]
    # 收集 newer 中所有 tool_result 的 id
    newer_result_ids = set()
    for msg in newer:
        if msg.role == "user":
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    newer_result_ids.add(block.tool_use_id)
    # 收集 newer 中所有 tool_use 的 id
    newer_use_ids = set()
    for msg in newer:
        if msg.role == "assistant":
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    newer_use_ids.add(block.id)
    # 每个 tool_result 都应该有对应的 tool_use
    assert newer_result_ids.issubset(newer_use_ids), (
        f"Orphaned tool_results: {newer_result_ids - newer_use_ids}"
    )


def test_remove_orphaned_tool_results():
    """测试孤立 tool_result 的清理。"""
    from illusion.services.compact import _remove_orphaned_tool_results

    # 构造消息：tool_result 没有对应的 tool_use
    messages = [
        ConversationMessage.from_user_text("q1"),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="orphan_id", content="orphan result", is_error=False),
                TextBlock(text="some text"),
            ],
        ),
        ConversationMessage(
            role="assistant",
            content=[
                ToolUseBlock(id="valid_id", name="read_file", input={"path": "/x.py"}),
            ],
        ),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="valid_id", content="valid result", is_error=False),
            ],
        ),
    ]

    cleaned = _remove_orphaned_tool_results(messages)
    # orphan_id 的 tool_result 应该被移除
    all_result_ids = set()
    for msg in cleaned:
        if msg.role == "user":
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    all_result_ids.add(block.tool_use_id)
    assert "orphan_id" not in all_result_ids
    assert "valid_id" in all_result_ids


def test_compact_with_tool_calls_no_orphans():
    """测试包含工具调用的消息压缩后不会产生孤立的 tool_result。"""
    messages = [
        ConversationMessage.from_user_text("read the file"),
        ConversationMessage(
            role="assistant",
            content=[
                TextBlock(text="reading file"),
                ToolUseBlock(id="tool_1", name="read_file", input={"path": "/test.py"}),
            ],
        ),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="tool_1", content="file content here", is_error=False),
            ],
        ),
        ConversationMessage.from_user_text("now edit it"),
        ConversationMessage(
            role="assistant",
            content=[
                TextBlock(text="editing"),
                ToolUseBlock(id="tool_2", name="edit_file", input={"path": "/test.py"}),
            ],
        ),
        ConversationMessage(
            role="user",
            content=[
                ToolResultBlock(tool_use_id="tool_2", content="edit applied", is_error=False),
            ],
        ),
        ConversationMessage.from_user_text("thanks"),
        ConversationMessage(role="assistant", content=[TextBlock(text="you're welcome")]),
    ]

    compacted = compact_messages(messages, preserve_recent=2)

    # 验证没有孤立的 tool_result
    tool_use_ids = set()
    for msg in compacted:
        if msg.role == "assistant":
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    tool_use_ids.add(block.id)

    for msg in compacted:
        if msg.role == "user":
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    assert block.tool_use_id in tool_use_ids, (
                        f"Orphaned tool_result: {block.tool_use_id} not found in tool_use_ids {tool_use_ids}"
                    )


def test_reactive_compact_strip_media_for_payload_too_large():
    """413 路径：strip_media=True 先剥离图片字节，再走微压缩重试。

    413 是网关对请求体字节大小的硬限制，仅按 token 压缩可能不减小
    真实字节；剥离图片（base64 大头）是必要前置步骤。
    """
    import asyncio

    from illusion.services.compact import reactive_compact

    def _build():
        messages: list[ConversationMessage] = [
            ConversationMessage.from_user_text("please inspect the page"),
        ]
        # 6 个可微压缩的旧工具结果（> DEFAULT_KEEP_RECENT=5 触发释放）
        for i in range(6):
            messages.append(ConversationMessage(
                role="assistant",
                content=[ToolUseBlock(id=f"tu-{i}", name="read_file", input={})],
            ))
            messages.append(ConversationMessage(
                role="user",
                content=[
                    ToolResultBlock(
                        tool_use_id=f"tu-{i}",
                        content=[
                            MediaBlock(
                                file_path=f"/tmp/shot-{i}.png",
                                media_type="image/png",
                                data="ZmFrZWJhc2U2NA==",
                            ),
                            TextBlock(text="file body " + "x" * 500),
                        ],
                        is_error=False,
                    ),
                ],
            ))
        return messages

    messages = _build()
    compacted, was_compacted = asyncio.run(reactive_compact(
        messages,
        api_client=None,
        model="demo-model",
        system_prompt="",
        strip_media=True,
    ))
    assert was_compacted is True
    # 全部消息中不再有 MediaBlock（base64 字节已被占位文本替换）
    for msg in compacted:
        for block in msg.content:
            inner = block.content if isinstance(block, ToolResultBlock) else [block]
            if not isinstance(inner, list):
                inner = [inner]
            for piece in inner:
                assert not isinstance(piece, MediaBlock)


def _assert_no_orphaned_results(messages: list[ConversationMessage]) -> None:
    """断言给定消息段内的 tool_result 都有对应 tool_use。"""
    use_ids = {
        block.id
        for msg in messages
        if msg.role == "assistant"
        for block in msg.content
        if isinstance(block, ToolUseBlock)
    }
    result_ids = {
        block.tool_use_id
        for msg in messages
        if msg.role == "user"
        for block in msg.content
        if isinstance(block, ToolResultBlock)
    }
    assert result_ids <= use_ids, f"Orphaned tool_results: {result_ids - use_ids}"


def _fake_api_client(summary_text: str):
    """构造只返回指定摘要的流式客户端。"""
    from illusion.api.client import ApiMessageCompleteEvent

    async def fake_stream(_request):
        yield ApiMessageCompleteEvent(
            message=ConversationMessage(role="assistant", content=[TextBlock(text=summary_text)]),
            usage=None,
            stop_reason="end_turn",
        )

    class _Client:
        def stream_message(self, _request):
            return fake_stream(_request)

    return _Client()


def _build_long_history(filler: int = 6) -> list[ConversationMessage]:
    """构造含可摘要前缀与保留尾段的会话。"""
    messages = [
        ConversationMessage.from_user_text("fix E:/PyCode/demo/src/app.py"),
        ConversationMessage(role="assistant", content=[TextBlock(text="reading the file")]),
        ConversationMessage.from_user_text("also check the tests"),
        ConversationMessage(role="assistant", content=[TextBlock(text="will do")]),
    ]
    for index in range(filler):
        if index % 2 == 0:
            messages.append(ConversationMessage.from_user_text(f"follow-up {index}"))
        else:
            messages.append(ConversationMessage(role="assistant", content=[TextBlock(text=f"ack {index}")]))
    return messages


def test_safe_split_keeps_tool_pairs_inside_tail_window():
    """尾部窗口自带的完整工具对不应让分割退化为 0。"""
    from illusion.services.compact import _find_safe_split_index

    messages = [
        ConversationMessage.from_user_text("q1"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a1")]),
        ConversationMessage.from_user_text("q2"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a2")]),
        ConversationMessage(
            role="assistant",
            content=[ToolUseBlock(id="t1", name="read_file", input={"path": "/a.py"})],
        ),
        ConversationMessage(
            role="user",
            content=[ToolResultBlock(tool_use_id="t1", content="r1", is_error=False)],
        ),
        ConversationMessage(
            role="assistant",
            content=[ToolUseBlock(id="t2", name="read_file", input={"path": "/b.py"})],
        ),
        ConversationMessage(
            role="user",
            content=[ToolResultBlock(tool_use_id="t2", content="r2", is_error=False)],
        ),
        ConversationMessage(role="assistant", content=[TextBlock(text="done")]),
        ConversationMessage.from_user_text("q3"),
    ]

    split = _find_safe_split_index(messages, preserve_recent=6)
    assert split == len(messages) - 6
    _assert_no_orphaned_results(messages[split:])


def test_safe_split_ignores_orphaned_tool_result():
    """找不到 tool_use 的孤立结果不应让分割退化为 0。"""
    from illusion.services.compact import _find_safe_split_index

    messages = [
        ConversationMessage.from_user_text("q1"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a1")]),
        ConversationMessage.from_user_text("q2"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a2")]),
        ConversationMessage(
            role="user",
            content=[ToolResultBlock(tool_use_id="ghost", content="orphan", is_error=False)],
        ),
        ConversationMessage(role="assistant", content=[TextBlock(text="a3")]),
        ConversationMessage.from_user_text("q3"),
        ConversationMessage(role="assistant", content=[TextBlock(text="a4")]),
    ]

    split = _find_safe_split_index(messages, preserve_recent=4)
    assert split == len(messages) - 4


def test_drop_stale_compact_markers():
    """保留段里的旧摘要与旧边界会被移除。"""
    from illusion.services.compact import drop_stale_compact_markers

    summary = ConversationMessage.from_user_text(
        "本会话从之前超出上下文限制的对话继续。以下摘要涵盖对话的早期部分。"
    )
    kept = ConversationMessage.from_user_text("keep me")
    result = drop_stale_compact_markers([summary, create_compact_boundary_marker(), kept])
    assert result == [kept]


def test_summary_coverage_requires_history_anchor():
    """摘要必须命中历史中的锚点，空转描述会被拒绝。"""
    from illusion.services.compact.guards import summary_covers_history

    older = [ConversationMessage.from_user_text("fix E:/PyCode/demo/src/app.py please")]
    assert summary_covers_history("Updated E:/PyCode/demo/src/app.py", older) is True
    assert summary_covers_history("No substantive task was requested.", older) is False


def test_compact_conversation_returns_same_list_when_too_short():
    """历史不足以分割时原样返回，不调用模型。"""
    import asyncio

    from illusion.services.compact import compact_conversation

    class _UntouchableClient:
        def stream_message(self, _request):
            raise AssertionError("api client must not be called")

    messages = [
        ConversationMessage.from_user_text("a"),
        ConversationMessage(role="assistant", content=[TextBlock(text="b")]),
    ]
    result = asyncio.run(compact_conversation(
        messages,
        api_client=_UntouchableClient(),
        model="test-model",
        preserve_recent=6,
    ))
    assert result is messages


def test_compact_conversation_rejects_unrelated_summary():
    """摘要与历史无关时按失败处理，不替换历史。"""
    import asyncio

    import pytest

    from illusion.services.compact import CompactionNoProgressError, compact_conversation

    messages = _build_long_history()
    with pytest.raises(CompactionNoProgressError):
        asyncio.run(compact_conversation(
            messages,
            api_client=_fake_api_client("No substantive task was requested in this conversation."),
            model="test-model",
            preserve_recent=6,
        ))


def test_compact_conversation_rejects_summary_larger_than_history():
    """摘要没有降低占用时按失败处理，不写入历史。"""
    import asyncio

    import pytest

    from illusion.services.compact import CompactionNoProgressError, compact_conversation

    messages = _build_long_history()
    oversized = "E:/PyCode/demo/src/app.py " + "x" * 6000
    with pytest.raises(CompactionNoProgressError):
        asyncio.run(compact_conversation(
            messages,
            api_client=_fake_api_client(oversized),
            model="test-model",
            preserve_recent=6,
        ))


def _tool_pair(
    tool_id: str,
    name: str,
    content: str,
) -> list[ConversationMessage]:
    """构造一组工具调用与结果。"""
    return [
        ConversationMessage(
            role="assistant",
            content=[ToolUseBlock(id=tool_id, name=name, input={})],
        ),
        ConversationMessage(
            role="user",
            content=[ToolResultBlock(tool_use_id=tool_id, content=content, is_error=False)],
        ),
    ]


def _result_content_map(messages: list[ConversationMessage]) -> dict[str, str]:
    """收集 tool_use_id 到结果文本的映射。"""
    mapping: dict[str, str] = {}
    for msg in messages:
        if msg.role != "user":
            continue
        for block in msg.content:
            if isinstance(block, ToolResultBlock) and isinstance(block.content, str):
                mapping[block.tool_use_id] = block.content
    return mapping


def test_microcompact_keeps_recent_tool_groups():
    """按工具调用组保留最近的组，整组一起清理。"""
    from illusion.services.compact import TIME_BASED_MC_CLEARED_MESSAGE, microcompact_messages

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    for index in range(4):
        messages.extend(_tool_pair(f"g{index}", "read_file", f"group-{index}-" + "x" * 4000))

    compacted, freed = microcompact_messages(messages, keep_recent=2)
    assert freed > 0
    content = _result_content_map(compacted)
    assert content["g0"] == TIME_BASED_MC_CLEARED_MESSAGE
    assert content["g1"] == TIME_BASED_MC_CLEARED_MESSAGE
    assert content["g2"].startswith("group-2-")
    assert content["g3"].startswith("group-3-")


def test_microcompact_skips_below_min_savings():
    """收益低于门槛时返回原列表，避免无意义重写。"""
    from illusion.services.compact import microcompact_messages

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    messages.extend(_tool_pair("s0", "read_file", "ok"))
    messages.extend(_tool_pair("s1", "read_file", "ok"))

    compacted, freed = microcompact_messages(messages, keep_recent=1)
    assert freed == 0
    assert compacted is messages


def test_microcompact_clears_browser_and_agent_results():
    """浏览器快照、子代理与技能结果同样可被清理。"""
    from illusion.services.compact import TIME_BASED_MC_CLEARED_MESSAGE, microcompact_messages

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    messages.extend(_tool_pair("b0", "browser_snapshot", "- button [ref=e1] " * 200))
    messages.extend(_tool_pair("a0", "agent", "subagent report " * 200))
    messages.extend(_tool_pair("k0", "skill", "skill body " * 200))

    compacted, freed = microcompact_messages(messages, keep_recent=1)
    assert freed > 0
    content = _result_content_map(compacted)
    assert content["b0"] == TIME_BASED_MC_CLEARED_MESSAGE
    assert content["a0"] == TIME_BASED_MC_CLEARED_MESSAGE
    assert content["k0"].startswith("skill body")


def test_microcompact_does_not_mutate_input():
    """清理返回新列表，调用方原历史保持不变。"""
    from illusion.services.compact import microcompact_messages

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    messages.extend(_tool_pair("m0", "read_file", "payload-" + "y" * 4000))
    messages.extend(_tool_pair("m1", "read_file", "tail-" + "z" * 4000))

    compacted, freed = microcompact_messages(messages, keep_recent=1)
    assert freed > 0
    assert compacted is not messages
    assert _result_content_map(messages)["m0"].startswith("payload-")


def test_token_split_respects_budget_and_tool_pairs():
    """按 token 预算从尾部保留，且不切断工具对。"""
    from illusion.services.compact import estimate_message_tokens
    from illusion.services.compact.message_ops import _find_safe_token_split_index

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    for index in range(3):
        messages.extend(_tool_pair(f"t{index}", "read_file", "x" * 16_000))

    split = _find_safe_token_split_index(messages, preserve_tokens=5_000)
    assert 0 < split < len(messages)
    _assert_no_orphaned_results(messages[split:])
    assert estimate_message_tokens(messages[split:]) >= 5_000


def test_compact_conversation_defaults_to_token_budget():
    """默认使用 token 预算保留，而不是按消息条数。"""
    import asyncio

    from illusion.services.compact import compact_conversation, estimate_message_tokens

    messages: list[ConversationMessage] = [
        ConversationMessage.from_user_text("fix E:/PyCode/demo/src/app.py"),
    ]
    # 长出 6 条工具对（每条结果约 4k tokens），预算保留应只留下尾部一小段
    for index in range(6):
        messages.extend(_tool_pair(f"b{index}", "read_file", f"body-{index}-" + "x" * 16_000))

    summary = "Summary of E:/PyCode/demo/src/app.py work."
    result = asyncio.run(compact_conversation(
        messages,
        api_client=_fake_api_client(summary),
        model="test-model",
    ))
    assert estimate_message_tokens(result) < 20_000
    assert len(result) < len(messages)


def test_should_autocompact_respects_suspension():
    """快速回填熔断期间不再触发自动压缩。"""
    from illusion.services.compact import AutoCompactState, should_autocompact

    messages = [ConversationMessage.from_user_text("hello")]
    state = AutoCompactState(auto_compact_suspended=True)
    assert should_autocompact(messages, "test-model", state, context_tokens=10**9) is False


def test_auto_compact_suspends_after_rapid_refills():
    """压缩后很快再次触发且累计到上限时暂停自动压缩。"""
    import asyncio

    from illusion.services.compact import AutoCompactState, auto_compact_if_needed

    class _UntouchableClient:
        def stream_message(self, _request):
            raise AssertionError("api client must not be called")

    state = AutoCompactState(
        compacted=True,
        tool_turns_since_compact=1,
        consecutive_rapid_refills=2,
    )
    messages = _build_long_history()
    result, was_compacted = asyncio.run(auto_compact_if_needed(
        messages,
        api_client=_UntouchableClient(),
        model="test-model",
        state=state,
        context_tokens=10**9,
    ))
    assert was_compacted is False
    assert result is messages
    assert state.auto_compact_suspended is True


def test_auto_compact_resets_tool_turns_after_success():
    """压缩成功后工具轮计数归零，重新开始快速回填统计。"""
    import asyncio

    from illusion.services.compact import AutoCompactState, auto_compact_if_needed

    state = AutoCompactState(compacted=True, tool_turns_since_compact=5)
    # 前缀足够大，摘要替换后占用才会显著下降（小历史压缩不划算，会被护栏拒绝）。
    messages: list[ConversationMessage] = [
        ConversationMessage.from_user_text("fix E:/PyCode/demo/src/app.py " + "a" * 8000),
        ConversationMessage(role="assistant", content=[TextBlock(text="reading " + "b" * 8000)]),
        ConversationMessage.from_user_text("also check the tests " + "c" * 8000),
        ConversationMessage(role="assistant", content=[TextBlock(text="will do " + "d" * 8000)]),
    ]
    for index in range(6):
        if index % 2 == 0:
            messages.append(ConversationMessage.from_user_text(f"follow-up {index}"))
        else:
            messages.append(ConversationMessage(role="assistant", content=[TextBlock(text=f"ack {index}")]))

    summary = "Updated E:/PyCode/demo/src/app.py and the tests."
    result, was_compacted = asyncio.run(auto_compact_if_needed(
        messages,
        api_client=_fake_api_client(summary),
        model="test-model",
        state=state,
        context_tokens=10**9,
        preserve_recent=6,
    ))
    assert was_compacted is True
    assert len(result) < len(messages)
    assert state.tool_turns_since_compact == 0


def _build_turn_groups(count: int, chars: int = 4000) -> list[ConversationMessage]:
    """构造按轮分组的 user/assistant 交替历史。"""
    messages: list[ConversationMessage] = []
    for index in range(count):
        messages.append(ConversationMessage.from_user_text(f"request {index} " + "u" * chars))
        messages.append(ConversationMessage(
            role="assistant",
            content=[TextBlock(text=f"reply {index} " + "a" * chars)],
        ))
    return messages


def test_plan_summary_messages_keeps_history_within_budget():
    """摘要历史超出预算时丢弃最旧的轮组，保留第一组与最近一组。"""
    from illusion.services.compact import estimate_message_tokens
    from illusion.services.compact.planner import plan_summary_messages

    messages = _build_turn_groups(10)
    trimmed, dropped = plan_summary_messages(messages, budget=8_000)

    assert dropped > 0
    assert trimmed[0] is messages[0]
    assert estimate_message_tokens(trimmed) <= 8_000
    assert len(trimmed) < len(messages)


def test_plan_summary_messages_is_noop_within_budget():
    """未超预算时原样返回。"""
    from illusion.services.compact.planner import plan_summary_messages

    messages = _build_turn_groups(2)
    trimmed, dropped = plan_summary_messages(messages, budget=10**6)

    assert dropped == 0
    assert trimmed is messages


def test_plan_summary_messages_keeps_minimum_groups():
    """轮组不足时不做裁剪，留给压缩重试处理。"""
    from illusion.services.compact.planner import plan_summary_messages

    # 一轮 user/assistant 会被分成两组（assistant 起始处切分），已到下限
    messages = _build_turn_groups(1)
    trimmed, dropped = plan_summary_messages(messages, budget=1)

    assert dropped == 0
    assert trimmed is messages


def test_should_emit_warning_throttles_by_interval_and_growth():
    """接近阈值提示按时间间隔或用量涨幅节流。"""
    from illusion.services.compact import AutoCompactState, should_emit_warning

    state = AutoCompactState()
    assert should_emit_warning(state, 85, 1000.0) is True
    assert should_emit_warning(state, 86, 1001.0) is False
    # 增长 10 个百分点后再次提示
    assert should_emit_warning(state, 95, 1002.0) is True
    assert should_emit_warning(state, 96, 1003.0) is False
    # 间隔达到 5 分钟后再次提示
    assert should_emit_warning(state, 97, 1002.0 + 300.0) is True


def test_plan_summary_messages_truncates_tool_output():
    """预算不足时先截断工具结果，尽量保留全部轮次。"""
    from illusion.services.compact import estimate_message_tokens
    from illusion.services.compact.planner import plan_summary_messages

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    for index in range(3):
        messages.extend(_tool_pair(f"big{index}", "read_file", "x" * 20_000))

    budget = estimate_message_tokens(messages) // 2
    trimmed, dropped = plan_summary_messages(messages, budget)

    assert dropped == 0
    assert estimate_message_tokens(trimmed) <= budget
    assert "omitted" in _result_content_map(trimmed)["big0"]


def test_plan_summary_messages_omits_tool_output_when_still_over():
    """截断后仍超预算时省略工具输出正文。"""
    from illusion.services.compact.planner import (
        OMITTED_TOOL_RESULT,
        plan_summary_messages,
    )

    messages: list[ConversationMessage] = [ConversationMessage.from_user_text("start")]
    for index in range(3):
        messages.extend(_tool_pair(f"big{index}", "read_file", "x" * 20_000))

    trimmed, dropped = plan_summary_messages(messages, budget=100)

    assert dropped == 0
    assert _result_content_map(trimmed)["big0"] == OMITTED_TOOL_RESULT


def test_plan_summary_messages_falls_back_to_text_only():
    """工具结果省略后仍超预算时只保留纯文本，丢弃工具调用与结果。"""
    from illusion.engine.messages import ToolUseBlock
    from illusion.services.compact import estimate_message_tokens
    from illusion.services.compact.planner import plan_summary_messages

    messages: list[ConversationMessage] = [
        ConversationMessage.from_user_text("start"),
        ConversationMessage(
            role="assistant",
            content=[ToolUseBlock(id="t1", name="read_file", input={"path": "y" * 20_000})],
        ),
        ConversationMessage(
            role="user",
            content=[ToolResultBlock(tool_use_id="t1", content="ok", is_error=False)],
        ),
        ConversationMessage(role="assistant", content=[TextBlock(text="done")]),
    ]

    trimmed, dropped = plan_summary_messages(messages, budget=100)

    assert dropped == 0
    assert estimate_message_tokens(trimmed) <= 100
    for msg in trimmed:
        for block in msg.content:
            assert isinstance(block, TextBlock)


def test_compact_prompt_update_mode_includes_previous_summary():
    """上一版摘要进入 update 模式提示，要求合并而非覆盖。"""
    from illusion.services.compact.compact_prompt import get_compact_prompt

    prompt = get_compact_prompt(previous_summary="OLD SUMMARY TEXT")
    assert "<previous-summary>" in prompt
    assert "OLD SUMMARY TEXT" in prompt
    assert "UPDATE MODE" in prompt

    plain = get_compact_prompt()
    assert "<previous-summary>" not in plain


def test_summary_coverage_accepts_chinese_anchor():
    """中文历史通过滑窗片段命中，纯英文锚点不再是唯一依据。"""
    from illusion.services.compact.guards import summary_covers_history

    older = [ConversationMessage.from_user_text("请修复上下文压缩的统计问题")]
    assert summary_covers_history("已经修复了上下文压缩的统计问题并补充测试", older) is True
    assert summary_covers_history("completely unrelated content", older) is False




