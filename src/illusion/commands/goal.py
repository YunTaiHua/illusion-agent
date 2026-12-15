"""Goal 斜杠命令。

用法：`/goal [<objective>|replace <objective>|edit <objective>|pause|resume|clear]`。

目标由用户命令控制；创建/resume 后由会话空闲驱动器自动发起续跑与完成验证。
"""

from __future__ import annotations

from illusion.commands.types import CommandContext, CommandResult
from illusion.goal.model import GoalError
from illusion.permissions.modes import PermissionMode

USAGE = "Usage: /goal [<objective>|replace <objective>|edit <objective>|pause|resume|clear]"
_MUTATE_COMMANDS = frozenset({"replace", "edit", "pause", "resume", "clear"})
_NON_CREATE_COMMANDS = frozenset({"edit", "pause", "resume", "clear"})


def is_goal_create_args(args: str) -> bool:
    """判断 /goal 参数是否为创建/替换目标（需像普通用户输入一样回显）。"""
    args = (args or "").strip()
    if not args:
        return False
    parts = args.split(None, 1)
    head = parts[0]
    if head in {"create", "replace"}:
        return len(parts) > 1
    return head not in _NON_CREATE_COMMANDS


def _status_line(service: object) -> str:
    record = getattr(service, "record", None)
    if record is None:
        return "No goal is currently set."
    budget = "none" if record.token_budget is None else str(record.token_budget)
    lines = [
        f"Objective: {record.objective}",
        f"Status: {record.status}",
        f"Continuations: {record.continuations} · tokens {record.tokens_used}/{budget}",
        f"Time used: {record.time_used_seconds}s",
    ]
    if record.pause_reason:
        lines.append(f"Pause reason: {record.pause_reason}")
    if record.last_verification is not None:
        verification = record.last_verification
        verdict = "passed" if verification.passed else "failed"
        lines.append(f"Last verification: {verdict} — {verification.reason}")
    return "\n".join(lines)


def _is_plan_mode(context: CommandContext) -> bool:
    checker = getattr(context.engine, "permission_checker", None)
    return getattr(checker, "effective_mode", None) == PermissionMode.PLAN


async def goal_handler(args: str, context: CommandContext) -> CommandResult:
    """处理 /goal 命令。"""
    engine = context.engine
    service = getattr(engine, "_goal_service", None)
    if service is None:
        return CommandResult(message="Goal feature is disabled (goal.enabled=false).")

    args = (args or "").strip()
    if not args:
        return CommandResult(message=_status_line(service))

    parts = args.split(maxsplit=1)
    head = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if (
        head in _MUTATE_COMMANDS or head == "create" or is_goal_create_args(args)
    ) and _is_plan_mode(context):
        return CommandResult(message="Goal commands are unavailable in Plan mode. Switch mode first.")

    try:
        if head == "clear":
            if not service.clear():
                await engine.flush_goal_state()
                return CommandResult(message="No goal is currently set.")
            await engine.flush_goal_state()
            return CommandResult(message="Goal cleared.")
        if head == "pause":
            record = service.record
            if record is None:
                return CommandResult(message="No goal is currently set.")
            if record.status != "active":
                return CommandResult(message=f"Goal is not active ({record.status}); nothing to pause.")
            service.pause()
            await engine.flush_goal_state()
            return CommandResult(message="Goal paused.")
        if head == "resume":
            record = service.record
            if record is None:
                return CommandResult(message="No goal is currently set.")
            if record.status != "paused":
                return CommandResult(message=f"Goal is not paused ({record.status}); nothing to resume.")
            service.resume()
            await engine.flush_goal_state()
            return CommandResult(message="Goal resumed.", suppress_toast=True)
        if head == "edit":
            if not rest:
                return CommandResult(message=f"edit requires a new objective.\n\n{USAGE}")
            service.edit(rest)
            await engine.flush_goal_state()
            return CommandResult(message="Goal objective updated.")
        if head == "replace":
            if not rest:
                return CommandResult(message=f"replace requires an objective.\n\n{USAGE}")
            service.replace(rest)
            await engine.record_goal_command(f"/goal replace {rest}")
            return CommandResult(
                message="Goal replaced. Starting autonomous continuation…",
                suppress_toast=True,
            )
        objective = rest if head == "create" else args
        if not objective:
            return CommandResult(message=USAGE)
        service.create(objective=objective)
        await engine.record_goal_command(f"/goal {objective}")
        return CommandResult(
            message="Goal set. Starting autonomous continuation…",
            suppress_toast=True,
        )
    except GoalError as exc:
        return CommandResult(message=exc.message)
