"""多会话状态字段隔离测试。"""

from __future__ import annotations

from illusion.ui.web.ws_host import _SESSION_SCOPED_STATE_KEYS


def test_context_composition_keys_are_session_scoped():
    """上下文用量与组成字段不随全局快照推送，避免切换会话后显示旧值。"""
    required = (
        "context_tokens",
        "context_trigger",
        "context_confidence",
        "context_breakdown",
        "context_media_count",
        "context_media_bytes",
    )
    for key in required:
        assert key in _SESSION_SCOPED_STATE_KEYS
