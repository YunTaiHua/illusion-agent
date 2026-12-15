"""
Goal 域服务
==========

单会话目标的创建、状态转换、用量记账与持久化载荷管理。
只有用户命令/UI 路径调用状态变更方法；模型只能读取目标。

主要类：
    - GoalService
"""

from __future__ import annotations

import math
import uuid
from typing import Any

from illusion.goal.model import (
    PAUSE_REASON_BUDGET,
    PAUSE_REASON_USER,
    GoalError,
    GoalRecord,
    GoalSettings,
    GoalVerification,
    now_ts,
)


class GoalService:
    """会话目标状态容器。"""

    def __init__(self, settings: GoalSettings | None = None) -> None:
        self._settings = settings or GoalSettings()
        self._record: GoalRecord | None = None
        self.dirty = False

    @property
    def settings(self) -> GoalSettings:
        return self._settings

    @property
    def record(self) -> GoalRecord | None:
        return self._record

    def _require(self) -> GoalRecord:
        if self._record is None:
            raise GoalError("no goal is currently set")
        return self._record

    def _touch(self) -> None:
        assert self._record is not None
        self._record.updated_at = now_ts()
        self.dirty = True

    def create(self, objective: str, *, token_budget: int | None = None) -> GoalRecord:
        """创建新目标。已有目标时要求先替换或清除。"""
        text = (objective or "").strip()
        if not text:
            raise GoalError("objective must be a non-empty string")
        if self._record is not None:
            raise GoalError("a goal already exists; use /goal replace <objective>")
        budget = token_budget if token_budget is not None else self._settings.default_token_budget
        if budget is not None and budget <= 0:
            raise GoalError("token_budget must be a positive integer")
        now = now_ts()
        self._record = GoalRecord(
            id=f"goal-{uuid.uuid4()}",
            objective=text,
            status="active",
            token_budget=budget,
            created_at=now,
            updated_at=now,
        )
        self.dirty = True
        return self._record

    def replace(self, objective: str, *, token_budget: int | None = None) -> GoalRecord:
        """替换现有目标（新 id）。验证成功后才清除旧目标。"""
        text = (objective or "").strip()
        if not text:
            raise GoalError("objective must be a non-empty string")
        budget = token_budget if token_budget is not None else self._settings.default_token_budget
        if budget is not None and budget <= 0:
            raise GoalError("token_budget must be a positive integer")
        self._record = None
        return self.create(text, token_budget=budget)

    def edit(self, objective: str) -> GoalRecord:
        """修改当前目标文本。"""
        record = self._require()
        if record.status == "complete":
            raise GoalError("cannot edit a completed goal")
        text = (objective or "").strip()
        if not text:
            raise GoalError("objective must be a non-empty string")
        record.objective = text
        self._touch()
        return record

    def pause(self, reason: str = PAUSE_REASON_USER) -> GoalRecord | None:
        """暂停 active 目标。"""
        record = self._record
        if record is None or record.status != "active":
            return record
        record.status = "paused"
        record.pause_reason = reason
        self._touch()
        return record

    def resume(self) -> GoalRecord | None:
        """恢复 paused 目标并重置续跑计数。"""
        record = self._record
        if record is None or record.status != "paused":
            return record
        record.status = "active"
        record.pause_reason = None
        record.continuations = 0
        self._touch()
        return record

    def complete(self) -> GoalRecord | None:
        """标记目标完成。"""
        record = self._record
        if record is None or record.status != "active":
            return record
        record.status = "complete"
        record.pause_reason = None
        self._touch()
        return record

    def mark_budget_limited(self) -> GoalRecord | None:
        """标记目标超出预算。"""
        record = self._record
        if record is None or record.status != "active":
            return record
        record.status = "budget_limited"
        record.pause_reason = PAUSE_REASON_BUDGET
        self._touch()
        return record

    def clear(self) -> bool:
        """清除当前目标（写空快照墓碑）。"""
        had_goal = self._record is not None
        self._record = None
        self.dirty = True
        return had_goal

    def record_turn_usage(self, *, tokens: int, duration_seconds: float) -> GoalRecord | None:
        """累计一轮 tokens 与耗时；超预算时自动标记 budget_limited。"""
        record = self._record
        if record is None or record.status != "active":
            return record
        if tokens > 0:
            record.tokens_used += int(tokens)
        if duration_seconds > 0:
            record.time_used_seconds += math.ceil(duration_seconds)
        self._touch()
        if record.token_budget is not None and record.tokens_used >= record.token_budget:
            self.mark_budget_limited()
        return record

    def admit_continuation(self) -> int:
        """发起一次自动续跑，返回当前续跑次数。"""
        record = self._require()
        record.continuations += 1
        self._touch()
        return record.continuations

    def update_settings(self, *, max_continuations: int, default_token_budget: int | None) -> None:
        """热更新运行配置，保留当前目标状态。"""
        self._settings.max_continuations = max_continuations
        self._settings.default_token_budget = default_token_budget

    def set_verification(self, verification: GoalVerification) -> None:
        """记录最近一次完成验证结果。"""
        record = self._require()
        record.last_verification = verification
        self._touch()

    def continuation_block_reason(self) -> str | None:
        """返回阻止自动续跑的原因；None 表示仍可继续。"""
        record = self._record
        if record is None or record.status != "active":
            return None
        if record.continuations >= self._settings.max_continuations:
            return "round_limit"
        if record.token_budget is not None and record.tokens_used >= record.token_budget:
            return "budget"
        return None

    def should_continue(self) -> bool:
        """是否仍有资格继续自动续跑。"""
        record = self._record
        if record is None or record.status != "active":
            return False
        return self.continuation_block_reason() is None

    def to_payload(self) -> dict[str, Any] | None:
        """前端/工具读取的目标状态载荷。"""
        return self._record.to_dict() if self._record is not None else None

    def persisted_state(self) -> dict[str, Any] | None:
        """导出 last-wins 持久化载荷；无目标时返回 None。"""
        if self.dirty and self._record is not None:
            self._record.updated_at = now_ts()
        self.dirty = False
        return self.to_payload()

    def restore_from(self, data: dict[str, Any] | None) -> None:
        """从会话存储恢复；结构不匹配时按无目标处理。"""
        if data is None:
            self._record = None
        else:
            try:
                self._record = GoalRecord.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                self._record = None
        self.dirty = False

    def reset(self) -> None:
        """清空目标状态（新会话/full reset）。"""
        self._record = None
        self.dirty = False
