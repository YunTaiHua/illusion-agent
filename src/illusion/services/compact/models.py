"""
会话压缩模块数据模型。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AutoCompactState:
    """跨查询循环轮次持久的可变状态。"""

    compacted: bool = False
    turn_counter: int = 0
    consecutive_failures: int = 0
    last_compacted_at_turn: int = 0
    warning_suppressed: bool = False
    # 上次全压缩之后完成的工具轮数。用于识别"压缩后很快又满"的快速回填。
    tool_turns_since_compact: int = 0
    # 连续在少量工具轮内再次压缩的次数。
    consecutive_rapid_refills: int = 0
    # 快速回填熔断后暂停自动压缩，直到下一次用户输入。
    auto_compact_suspended: bool = False
    # 接近阈值提示的节流状态（上次提示时间与当时的百分比）
    last_warning_at: float = 0.0
    last_warning_pct: int = 0


@dataclass
class TokenWarningState:
    """上下文使用量的警告状态。"""

    is_above_warning_threshold: bool = False
    is_above_autocompact_threshold: bool = False
    is_at_blocking_limit: bool = False
    estimated_tokens: int = 0
    threshold: int = 0
    context_window: int = 0


class CompactionNoProgressError(Exception):
    """压缩没有产生有效结果。

    三种情况：没有可摘要的历史、摘要为空或与历史无关、压缩后占用未下降。
    调用方应把它当作一次失败计数，而不是“压缩成功”。
    """
