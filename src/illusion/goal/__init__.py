"""Goal 子系统。

会话级目标记录、自动续跑与完成验证。

主要组件：
    - GoalService: 目标状态服务（service.py）
    - verify_goal_completion: 完成验证（verifier.py）
    - 提示词与伪消息识别（prompts.py）
"""

from illusion.goal.model import (
    GoalError,
    GoalRecord,
    GoalSettings,
    GoalStatus,
    GoalVerification,
)
from illusion.goal.service import GoalService
from illusion.goal.verifier import parse_goal_verification, verify_goal_completion

__all__ = [
    "GoalError",
    "GoalRecord",
    "GoalService",
    "GoalSettings",
    "GoalStatus",
    "GoalVerification",
    "parse_goal_verification",
    "verify_goal_completion",
]
