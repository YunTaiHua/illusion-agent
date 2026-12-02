"""计划模式系统提示词测试。"""

from __future__ import annotations

from illusion.config.settings import Settings
from illusion.permissions import PermissionMode
from illusion.prompts import build_runtime_system_prompt


def test_explicit_permission_mode_overrides_global_settings(tmp_path):
    settings = Settings()
    settings.permission.mode = PermissionMode.DEFAULT
    prompt = build_runtime_system_prompt(
        settings, cwd=tmp_path,
        permission_mode=PermissionMode.PLAN, plan_session_id="session-x",
    )
    assert "# Plan Mode" in prompt
    assert "session-x" in prompt or "plans" in prompt


def test_default_mode_omits_plan_section(tmp_path):
    settings = Settings()
    prompt = build_runtime_system_prompt(
        settings, cwd=tmp_path, permission_mode=PermissionMode.DEFAULT,
    )
    assert "# Plan Mode" not in prompt
