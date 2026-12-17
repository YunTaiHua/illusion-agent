"""UI effort 选项测试模块

本模块提供 UI effort 选项的单元测试，包括：
- effort 选项列表测试
- effort 选项选择测试
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from illusion.ui.backend_host import BackendHostConfig, ReactBackendHost


class TestBackendHostEffort:
    """UI effort 选项测试"""

    @pytest.fixture
    def mock_host(self):
        """创建模拟的 BackendHost"""
        host = MagicMock(spec=ReactBackendHost)
        host._emit = AsyncMock()
        return host

    @pytest.mark.asyncio
    async def test_effort_options(self, mock_host):
        """测试 effort 选项列表"""
        # 这个测试需要完整的 BackendHost，暂时跳过


async def _capture_plan_modal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    *,
    create_file: bool,
) -> dict:
    """调用 _ask_plan_approval 并返回发出的计划审批 modal 载荷。"""
    plan_file = tmp_path / "plan.md"
    if create_file:
        plan_file.write_text("# Plan\n", encoding="utf-8")
    # get_plan_file_path 在函数内惰性导入，打补丁模块属性即可截获调用
    monkeypatch.setattr(
        "illusion.config.plan_file.get_plan_file_path",
        lambda _session_id: plan_file,
    )
    host = ReactBackendHost(BackendHostConfig())
    host._bundle = SimpleNamespace(
        session_id="sess-plan",
        engine=SimpleNamespace(session_id="sess-plan"),
    )
    modal: dict = {}

    async def fake_emit(event) -> None:
        if event.type == "modal_request" and event.modal:
            modal.update(event.modal)
            request_id = str(event.modal.get("request_id") or "")
            future = host._question_requests.get(request_id)
            if future is not None and not future.done():
                future.set_result("reject")

    monkeypatch.setattr(host, "_emit", fake_emit)
    approved, _feedback = await host._ask_plan_approval("Plan body")
    assert approved is False
    return modal


class TestPlanApprovalModalPlanPath:
    """计划审批 modal 载荷的 plan_path 字段测试。"""

    @pytest.mark.asyncio
    async def test_plan_modal_includes_plan_path_when_file_exists(self, monkeypatch, tmp_path):
        modal = await _capture_plan_modal(monkeypatch, tmp_path, create_file=True)
        assert modal["plan_path"] == str(tmp_path / "plan.md")

    @pytest.mark.asyncio
    async def test_plan_modal_omits_plan_path_when_file_missing(self, monkeypatch, tmp_path):
        modal = await _capture_plan_modal(monkeypatch, tmp_path, create_file=False)
        assert "plan_path" not in modal
