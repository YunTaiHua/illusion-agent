"""
流事件到前端协议事件的映射。

Web 与 Desktop 两套宿主共用同一份映射，避免 toast/指示器语义在两端出现差异。
"""

from __future__ import annotations

from illusion.config.i18n import t
from illusion.engine.stream_events import CompactionStatusEvent, StatusEvent
from illusion.ui.protocol import BackendEvent


def status_toast_event(event: StatusEvent) -> BackendEvent:
    """把瞬态状态消息转成 toast。

    仅用于压缩类状态（接近阈值等）；生命周期事件由
    compaction_status_events 统一处理。
    """
    return _toast_event(event.level, event.message)


def compaction_status_events(event: CompactionStatusEvent) -> list[BackendEvent]:
    """压缩生命周期 → 结构化状态（驱动指示器）+ toast（提示结果）。"""
    status = BackendEvent(
        type="web_compaction_status",
        compaction_status={
            "stage": event.stage,
            "message": event.message,
            "before_tokens": event.before_tokens,
            "after_tokens": event.after_tokens,
        },
    )
    return [status, _toast_event(event.level, event.message)]


def _toast_event(level: str, message: str) -> BackendEvent:
    return BackendEvent(
        type="toast",
        toast={
            "kind": "compact",
            "level": level,
            "title": t("compact_toast_title"),
            "body": message,
            "play_sound": False,
            # 失败/熔断需要用户看到，常驻直到手动关闭；其余自动消失
            "persistent": level == "error",
        },
    )
