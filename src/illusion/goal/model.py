"""
Goal 域数据模型
==============

会话内单一目标记录：objective、状态、token 预算/用量、耗时、
续跑次数与最近一次完成验证结果。

主要组件：
    - GoalStatus: 目标状态字面量
    - GoalVerification: 完成验证结果
    - GoalRecord: 可持久化的目标记录
    - GoalSettings: Goal 子系统配置
    - GoalError: 目标操作错误
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal

GoalStatus = Literal["active", "paused", "complete", "budget_limited"]

PAUSE_REASON_USER = "user"
PAUSE_REASON_STOPPED = "stopped"
PAUSE_REASON_VERIFICATION_FAILED = "verification_failed"
PAUSE_REASON_ROUND_LIMIT = "round_limit"
PAUSE_REASON_BUDGET = "budget"


def now_ts() -> float:
    """当前 epoch 秒。"""
    return time.time()


@dataclass(frozen=True)
class GoalVerification:
    """一次完成验证的结果。

    Attributes:
        passed: 验证是否通过
        reason: 验证原因/证据摘要
        next_action: 下一步最小动作（失败时用于续跑提示）
        at: 验证时间戳
    """

    passed: bool
    reason: str = ""
    next_action: str | None = None
    at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reason": self.reason,
            "next_action": self.next_action,
            "at": self.at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GoalVerification | None:
        if not isinstance(data, dict) or not data:
            return None
        return cls(
            passed=bool(data.get("passed", False)),
            reason=str(data.get("reason", "")),
            next_action=data.get("next_action"),
            at=float(data.get("at", 0.0)),
        )


@dataclass
class GoalRecord:
    """会话内可持久化的目标记录。

    Attributes:
        id: 目标 ID
        objective: 完成目标文本
        status: 当前状态
        token_budget: token 预算（None 表示不限制）
        tokens_used: 已消耗 token
        time_used_seconds: 已消耗时间（秒）
        continuations: 已发起的自动续跑次数
        pause_reason: 暂停原因（仅 paused/budget_limited 时有意义）
        last_verification: 最近一次完成验证结果
        created_at: 创建时间
        updated_at: 最近更新时间
    """

    id: str
    objective: str
    status: GoalStatus = "active"
    token_budget: int | None = None
    tokens_used: int = 0
    time_used_seconds: int = 0
    continuations: int = 0
    pause_reason: str | None = None
    last_verification: GoalVerification | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "objective": self.objective,
            "status": self.status,
            "token_budget": self.token_budget,
            "tokens_used": self.tokens_used,
            "time_used_seconds": self.time_used_seconds,
            "continuations": self.continuations,
            "pause_reason": self.pause_reason,
            "last_verification": (
                self.last_verification.to_dict() if self.last_verification is not None else None
            ),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GoalRecord:
        """按新结构解析记录；结构不匹配时抛出 ValueError。"""
        goal_id = data.get("id")
        objective = data.get("objective")
        status = data.get("status")
        if not isinstance(goal_id, str) or not goal_id:
            raise ValueError("invalid goal record: missing id")
        if not isinstance(objective, str) or not objective:
            raise ValueError("invalid goal record: missing objective")
        if status not in ("active", "paused", "complete", "budget_limited"):
            raise ValueError("invalid goal record: invalid status")
        budget = data.get("token_budget")
        if budget is not None and (
            not isinstance(budget, int) or isinstance(budget, bool)
        ):
            raise ValueError("invalid goal record: invalid token_budget")
        return cls(
            id=goal_id,
            objective=objective,
            status=status,
            token_budget=budget,
            tokens_used=int(data.get("tokens_used", 0)),
            time_used_seconds=int(data.get("time_used_seconds", 0)),
            continuations=int(data.get("continuations", 0)),
            pause_reason=data.get("pause_reason"),
            last_verification=GoalVerification.from_dict(data.get("last_verification")),
            created_at=float(data.get("created_at", 0.0)),
            updated_at=float(data.get("updated_at", 0.0)),
        )


@dataclass
class GoalSettings:
    """Goal 子系统运行配置。"""

    enabled: bool = True
    max_continuations: int = 256
    default_token_budget: int | None = None


class GoalError(Exception):
    """目标操作错误。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
