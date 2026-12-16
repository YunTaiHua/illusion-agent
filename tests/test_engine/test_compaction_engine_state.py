"""压缩成功后的引擎状态同步测试。"""

from __future__ import annotations

from illusion.api.usage import UsageSnapshot
from illusion.engine.messages import ConversationMessage
from illusion.engine.query_engine import QueryEngine


def test_on_conversation_compacted_syncs_messages_and_clears_anchor():
    """压缩成功：引擎立即持有压缩后的消息列表并清除真实用量锚点。"""
    engine = object.__new__(QueryEngine)
    old_messages = [ConversationMessage.from_user_text("old")]
    engine._messages = old_messages
    engine._last_api_usage = UsageSnapshot(input_tokens=1000, output_tokens=100)
    engine._last_api_usage_message_count = 1

    new_messages = [ConversationMessage.from_user_text("summary")]

    engine._on_conversation_compacted(new_messages)

    assert engine._messages is new_messages
    assert engine._last_api_usage is None
    assert engine._last_api_usage_message_count == 0
