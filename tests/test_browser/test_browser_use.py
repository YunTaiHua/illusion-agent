"""内置浏览器（browser-use）单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest

from illusion.browser.base import (
    BrowserCommandError,
    TabInfo,
    clamp_viewport,
    validate_url,
)
from illusion.browser.manager import BrowserConfig, BrowserManager
from illusion.browser.seeding import seed_builtin_browser_plugin
from illusion.tools.browser_tools import create_browser_tools

# ---------------------------------------------------------------------------
# URL 白名单与协议和本地地址限制
# ---------------------------------------------------------------------------

class TestValidateUrl:
    def test_http_https_allowed(self) -> None:
        assert validate_url("https://example.com") == "https://example.com"
        assert validate_url("http://localhost:8000/x") == "http://localhost:8000/x"

    def test_about_blank_allowed(self) -> None:
        assert validate_url("about:blank") == "about:blank"

    @pytest.mark.parametrize("url", ["example.com", "/relative/path", "//example.com", "127.0.0.1:8000"])
    def test_missing_scheme_has_actionable_error(self, url) -> None:
        with pytest.raises(BrowserCommandError, match="missing a scheme.*http://.*https://"):
            validate_url(url)

    @pytest.mark.parametrize("url", ["", "  "])
    def test_empty_url_has_separate_error(self, url) -> None:
        with pytest.raises(BrowserCommandError, match="URL is empty"):
            validate_url(url)

    def test_url_normalization_and_rejection_unchanged(self) -> None:
        assert validate_url("  HTTPS://example.com/path  ") == "HTTPS://example.com/path"
        for url in ("file:///a", "javascript:alert(1)", "data:text/html,test", "http:example.com"):
            with pytest.raises(BrowserCommandError, match="scheme not allowed"):
                validate_url(url)

    def test_dangerous_schemes_rejected(self) -> None:
        for url in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x",
                    "about:config", "ftp://x"):
            with pytest.raises(BrowserCommandError):
                validate_url(url)


class TestClampViewport:
    def test_clamps_to_bounds(self) -> None:
        assert clamp_viewport(100, 100) == (320, 320)
        assert clamp_viewport(9999, 9999) == (3840, 2160)
        assert clamp_viewport(1280, 720) == (1280, 720)


# ---------------------------------------------------------------------------
# 内置插件 seed
# ---------------------------------------------------------------------------

class TestSeeding:
    def test_seed_creates_plugin_with_skills(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser import seeding as seeding_mod

        monkeypatch.setattr(seeding_mod, "get_config_dir", lambda: tmp_path)
        target = seed_builtin_browser_plugin()
        assert target is not None
        manifest = json.loads((target / "plugin.json").read_text(encoding="utf-8"))
        assert manifest["name"] == "browser-use"
        assert manifest["enabled_by_default"] is False
        assert (target / "skills" / "control-browser" / "SKILL.md").is_file()
        # 文档资产存在且不含 recording（范围外）
        assert (target / "docs" / "overview.md").is_file()
        assert not (target / "docs" / "recording.md").exists()

    def test_seed_idempotent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser import seeding as seeding_mod

        monkeypatch.setattr(seeding_mod, "get_config_dir", lambda: tmp_path)
        first = seed_builtin_browser_plugin()
        assert first is not None
        marker_mtime = (first / ".illusion-plugin-seed.json").stat().st_mtime_ns
        second = seed_builtin_browser_plugin()
        assert second == first
        assert (first / ".illusion-plugin-seed.json").stat().st_mtime_ns == marker_mtime


# ---------------------------------------------------------------------------
# 插件清单能被 illusion 插件加载器识别（seed 后端到端可发现）
# ---------------------------------------------------------------------------

class TestPluginDiscoverable:
    def test_loader_discovers_seeded_plugin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import illusion.plugins.loader as plugins_loader
        from illusion.browser import seeding as seeding_mod
        from illusion.config.settings import Settings
        from illusion.plugins.loader import load_plugins

        # seed 与插件发现各自持有 get_config_dir 引用，两处一并指向 tmp_path
        monkeypatch.setattr(seeding_mod, "get_config_dir", lambda: tmp_path)
        monkeypatch.setattr(plugins_loader, "get_config_dir", lambda: tmp_path)
        assert seed_builtin_browser_plugin() is not None
        settings = Settings()
        plugins = load_plugins(settings, tmp_path)
        names = [p.manifest.name for p in plugins]
        assert "browser-use" in names
        browser_plugin = next(p for p in plugins if p.manifest.name == "browser-use")
        # 默认禁用（用户可经设置/插件列表开关或 /plugin enable browser-use 启用）
        assert browser_plugin.enabled is False
        # 技能被插件装载（带插件命名空间）
        skill_names = [s.name for s in browser_plugin.skills]
        assert "browser-use:control-browser" in skill_names


# ---------------------------------------------------------------------------
# 工具集与注册
# ---------------------------------------------------------------------------

class TestBrowserTools:
    def test_twelve_tools_with_browser_prefix(self) -> None:
        tools = create_browser_tools()
        assert len(tools) == 12
        assert all(t.name.startswith("browser_") for t in tools)
        names = {t.name for t in tools}
        assert {
            "browser_navigate", "browser_snapshot", "browser_screenshot", "browser_click",
            "browser_type", "browser_press_key", "browser_scroll", "browser_evaluate",
            "browser_tabs", "browser_resize", "browser_wait", "browser_close",
        } == names

    def test_api_schema_shape(self) -> None:
        tool = create_browser_tools()[0]
        schema = tool.to_api_schema()
        assert schema["name"] == "browser_navigate"
        assert "input_schema" in schema

    def test_permission_surface(self) -> None:
        tools = {t.name: t for t in create_browser_tools()}
        from pydantic import BaseModel

        class _Empty(BaseModel):
            pass

        # evaluate 为非只读（任意 JS 执行，权限门控）；其余操作不加审批
        assert tools["browser_evaluate"].is_read_only(_Empty()) is False
        assert tools["browser_click"].is_read_only(_Empty()) is True
        assert tools["browser_navigate"].is_read_only(_Empty()) is True


# ---------------------------------------------------------------------------
# BrowserManager：未启用插件时工具报错；桌面桥接 env 探测
# ---------------------------------------------------------------------------

class TestManager:
    def test_backend_selection_desktop_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser.desktop_bridge import BRIDGE_URL_ENV, DesktopBridgeBackend

        monkeypatch.setenv(BRIDGE_URL_ENV, "http://127.0.0.1:45678")
        manager = BrowserManager(BrowserConfig())
        assert manager.mode == "desktop"
        backend = manager._create_backend()
        assert isinstance(backend, DesktopBridgeBackend)

    def test_backend_selection_managed_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser.desktop_bridge import BRIDGE_URL_ENV

        monkeypatch.delenv(BRIDGE_URL_ENV, raising=False)
        manager = BrowserManager(BrowserConfig())
        assert manager.mode == "managed"

    def test_panel_close_is_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser.desktop_bridge import BRIDGE_URL_ENV

        monkeypatch.delenv(BRIDGE_URL_ENV, raising=False)
        manager = BrowserManager(BrowserConfig())
        assert manager.is_open is False
        # 未启动时 panel_close 不抛错
        import asyncio

        asyncio.get_event_loop_policy()
        result = asyncio.run(manager.panel_close())
        assert result == {"open": False}


class _RecordingBackend:
    """aclose(purge) 语义契约的桩后端：记录 close_all / aclose 调用。"""

    def __init__(self, with_close_all: bool = True) -> None:
        self.calls: list[str] = []
        if with_close_all:
            self.close_all = self._record("close_all")
        self.aclose = self._record("aclose")

    def _record(self, name: str):
        async def fn(*args, **kwargs):
            self.calls.append(name)
        return fn


class TestAclosePurgeSemantics:
    """aclose 的 purge 契约：host 退出（默认）保活 desktop 侧 tabs，
    显式关闭（panel_close / 禁用插件）才 purge 清空并广播 closed 态。"""

    def _make_manager(self, backend: _RecordingBackend) -> BrowserManager:
        import asyncio

        manager = BrowserManager(BrowserConfig())
        manager._backend = backend
        manager._open = True
        pushed: list[dict] = []
        manager.on_state_change = lambda payload: pushed.append(payload) or asyncio.sleep(0)
        return manager, pushed

    def test_default_aclose_keeps_desktop_tabs(self) -> None:
        import asyncio

        backend = _RecordingBackend(with_close_all=True)
        manager, pushed = self._make_manager(backend)
        asyncio.run(manager.aclose())
        assert backend.calls == ["aclose"]  # 未 purge：close_all 不得出现
        assert manager.is_open is False
        assert pushed == []  # host 退出路径不推状态（避免恢复会话时凭空展开）

    def test_purge_calls_close_all_and_emits_closed(self) -> None:
        import asyncio

        backend = _RecordingBackend(with_close_all=True)
        manager, pushed = self._make_manager(backend)
        asyncio.run(manager.aclose(purge=True))
        assert backend.calls == ["close_all", "aclose"]
        assert len(pushed) == 1
        assert pushed[0]["open"] is False
        assert pushed[0]["tabs"] == []

    def test_purge_without_close_all_is_safe(self) -> None:
        """托管后端没有 close_all：purge 不抛错，进程照常关闭。"""
        import asyncio

        backend = _RecordingBackend(with_close_all=False)
        manager, pushed = self._make_manager(backend)
        asyncio.run(manager.aclose(purge=True))
        assert backend.calls == ["aclose"]
        assert pushed and pushed[0]["open"] is False


# ---------------------------------------------------------------------------
# TabInfo 序列化（协议契约）
# ---------------------------------------------------------------------------

class TestTabInfo:
    def test_to_dict(self) -> None:
        info = TabInfo(id="t1", url="https://example.com", title="Example", active=True)
        assert info.to_dict() == {
            "id": "t1", "url": "https://example.com", "title": "Example", "active": True,
            "can_go_back": False, "can_go_forward": False,
        }


class TestDesktopBridgeTabParsing:
    """桌面桥 tab 解析必须透传 navigationHistory 边界（否则工具栏永不置灰）。"""

    def _bridge(self) -> object:
        from illusion.browser.desktop_bridge import DesktopBridgeBackend
        return DesktopBridgeBackend.__new__(DesktopBridgeBackend)

    def test_carries_nav_bounds(self) -> None:
        info = self._bridge()._tab({  # type: ignore[attr-defined]
            "id": "t2", "url": "https://example.com/b", "title": "B",
            "active": True, "can_go_back": True, "can_go_forward": False,
        })
        assert info.can_go_back is True
        assert info.can_go_forward is False

    def test_defaults_when_absent(self) -> None:
        info = self._bridge()._tab({"id": "t1", "url": "about:blank"})  # type: ignore[attr-defined]
        assert info.can_go_back is False
        assert info.can_go_forward is False


class TestPickPayloadUnwrapping:
    """拾取链路：picker 脚本返回 {status, element}，回传需解包 element。

    App 的 toElementPayload 口径与后端 pick_script 返回值的接缝：
    漏解包时前端拿到 {status:'selected', element:{...}} 而读不到
    tagName/pageUrl 等字段， payload 校验直接落空（拾取不回传根因）。
    """

    ELEMENT: ClassVar[dict[str, object]] = {
        "pageUrl": "https://example.com",
        "pageTitle": "Example",
        "tagName": "button",
        "role": "button",
        "accessibleName": "提交",
        "selector": "#submit",
        "ref": "e7",
        "capturedAt": 1_700_000_000_000,
    }

    def _unwrap(self, raw: dict) -> dict:
        inner = (raw.get("element") if isinstance(raw.get("element"), dict) else raw)
        return {**inner, "workspacePath": "default"}

    def test_selected_unwraps_element(self) -> None:
        payload = self._unwrap({"status": "selected", "element": self.ELEMENT})
        assert payload["tagName"] == "button"
        assert payload["pageUrl"] == "https://example.com"
        assert payload["ref"] == "e7"
        assert payload["capturedAt"] == 1_700_000_000_000

    def test_cancelled_has_no_element_fields(self) -> None:
        payload = self._unwrap({"status": "cancelled"})
        assert "tagName" not in payload  # 合法性校验拦截，不产生附件


# ---------------------------------------------------------------------------
# 代理解析（无头 Chromium 不继承 Windows 系统代理，需显式接入）
# ---------------------------------------------------------------------------

class TestResolveProxy:
    def test_explicit_url(self) -> None:
        from illusion.browser.executable import resolve_proxy
        assert resolve_proxy("http://127.0.0.1:7890") == {"server": "http://127.0.0.1:7890"}

    def test_off_and_direct_aliases(self) -> None:
        from illusion.browser.executable import resolve_proxy
        for value in ("off", "none", "direct", ""):
            assert resolve_proxy(value) is None

    def test_auto_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser.executable import resolve_proxy
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
        assert resolve_proxy("auto") == {"server": "http://proxy.example:8080"}

    def test_auto_windows_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import illusion.browser.executable as exe_mod

        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.delenv("https_proxy", raising=False)
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.setattr(exe_mod.sys, "platform", "win32")

        class _FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakeWinreg:
            HKEY_CURRENT_USER = 0

            @staticmethod
            def OpenKey(root, path):
                assert "Internet Settings" in path
                return _FakeKey()

            @staticmethod
            def QueryValueEx(key, name):
                if name == "ProxyEnable":
                    return (1, None)
                if name == "ProxyServer":
                    return ("127.0.0.1:7890", None)
                raise OSError(name)

            @staticmethod
            def CloseKey(key):
                pass

        monkeypatch.setitem(exe_mod.__dict__, "winreg", _FakeWinreg)
        # resolve_proxy 内部 `import winreg` 需注入 sys.modules
        import sys
        monkeypatch.setitem(sys.modules, "winreg", _FakeWinreg)
        assert exe_mod.resolve_proxy("auto") == {"server": "http://127.0.0.1:7890"}

    def test_auto_registry_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys

        import illusion.browser.executable as exe_mod

        for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(exe_mod.sys, "platform", "win32")

        class _FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakeWinreg:
            HKEY_CURRENT_USER = 0

            @staticmethod
            def OpenKey(root, path):
                return _FakeKey()

            @staticmethod
            def QueryValueEx(key, name):
                if name == "ProxyEnable":
                    return (0, None)
                raise OSError(name)

            @staticmethod
            def CloseKey(key):
                pass

        monkeypatch.setitem(sys.modules, "winreg", _FakeWinreg)
        assert exe_mod.resolve_proxy("auto") is None


# ---------------------------------------------------------------------------
# 报告修复回归：ref 防撞号 / type 元素校验 / select-all / 水平滚动预检
# （P0-P2 缺陷的固化测试；真实浏览器行为由 e2e 复测脚本覆盖）
# ---------------------------------------------------------------------------

class TestSnapshotRefAllocation:
    """快照脚本的 ref 分配不变量（JS 行为由 e2e 复测覆盖，此处锁关键源码）。

    P0 根因：data-illusion-ref 持久化在 DOM 上而计数器每轮从 0 起步 →
    新元素撞旧 ref。修复三要素必须在脚本中同时存在：
      1. 预扫描现存 ref（refCounts / usedRefs）
      2. 计数器从最大编号起步
      3. 仅保留"全文档唯一"的现存 ref（撞号双方重分配）
    """

    def _script(self) -> str:
        from illusion.browser.snapshot import SNAPSHOT_SCRIPT
        return SNAPSHOT_SCRIPT

    def test_precollect_existing_refs(self) -> None:
        script = self._script()
        assert "querySelectorAll('[data-illusion-ref]')" in script
        assert "refCounts" in script
        assert "usedRefs" in script

    def test_counter_starts_at_max(self) -> None:
        script = self._script()
        assert "let refCounter = maxRefNum;" in script
        assert "if (n > maxRefNum) maxRefNum = n;" in script

    def test_linear_probe_avoids_collision(self) -> None:
        script = self._script()
        assert "while (usedRefs.has('e' + n)) n += 1;" in script

    def test_only_unique_existing_ref_kept(self) -> None:
        script = self._script()
        assert "refCounts[existing] === 1" in script

    def test_max_nodes_cap_unchanged(self) -> None:
        # 防止修复时误改体积上限语义
        script = self._script()
        assert "MAX_NODES = 1200" in script

class TestBrowserTypeValidation:
    """browser_type 元素类型校验（_assert_typeable 的 JS 探测逻辑）。"""

    def test_error_message_shape(self) -> None:
        # 校验拒绝信息包含可操作指引（供 LLM 自纠错）
        # 消息契约由 e2e 复测覆盖；此处防误删常量
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend)
        assert "non-typeable" in src
        assert "browser_click for links and buttons" in src


class TestPressKeySelectAllGuard:
    def test_guard_message_present(self) -> None:
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend.press_key)
        assert "select-all (Control+a) requires a focused editable element" in src


class TestScrollGuard:
    @pytest.mark.parametrize("native_moved,fallback_moved", [(True, False), (False, True), (False, False)])
    async def test_tool_checks_container_and_only_falls_back_when_needed(
        self, native_moved, fallback_moved,
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import SCROLL_OBSERVER_SCRIPT, PlaywrightBackend

        probe = SimpleNamespace(
            evaluate=AsyncMock(side_effect=[
                {"moved": native_moved, "x": 0, "y": 100 if native_moved else 0},
                {"moved": fallback_moved, "x": 0, "y": 100 if fallback_moved else 0},
            ]),
            dispose=AsyncMock(),
        )
        page = SimpleNamespace(evaluate_handle=AsyncMock(return_value=probe))
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        backend.wheel = AsyncMock()
        if native_moved or fallback_moved:
            assert await backend.scroll("t1", 640, 360, 0, 100) == "scrolled to (0, 100)"
        else:
            with pytest.raises(BrowserCommandError, match="Scroll had no effect"):
                await backend.scroll("t1", 640, 360, 0, 100)
        page.evaluate_handle.assert_awaited_once_with(
            SCROLL_OBSERVER_SCRIPT, {"x": 640, "y": 360, "dx": 0, "dy": 100},
        )
        backend.wheel.assert_awaited_once_with("t1", 640, 360, 0, 100)
        assert probe.evaluate.await_count == (1 if native_moved else 2)
        probe.dispose.assert_awaited_once()

    async def test_probe_is_released_when_wheel_fails(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        probe = SimpleNamespace(dispose=AsyncMock())
        backend = PlaywrightBackend()
        backend._pages["t1"] = SimpleNamespace(evaluate_handle=AsyncMock(return_value=probe))
        backend.wheel = AsyncMock(side_effect=BrowserCommandError("Target page closed"))
        with pytest.raises(BrowserCommandError, match="Target page closed"):
            await backend.scroll("t1", 640, 360, 0, 100)
        probe.dispose.assert_awaited_once()

    async def test_panel_wheel_does_not_use_tool_guard(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from illusion.browser.base import PageState

        backend = SimpleNamespace(
            get_state=AsyncMock(return_value=PageState(tabs=[TabInfo("t1", active=True)])),
            wheel=AsyncMock(), scroll=AsyncMock(side_effect=BrowserCommandError("Scroll had no effect")),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager.schedule_capture = MagicMock()
        await manager.interact("scroll", 20, 30, dy=100)
        backend.wheel.assert_awaited_once_with("t1", 20, 30, 0.0, 100)
        backend.scroll.assert_not_awaited()
        manager.schedule_capture.assert_called_once_with("t1")
        # 后台抓帧已调度；清理任务避免遗留 pending
        await asyncio.sleep(0)
        await manager.aclose()

    async def test_panel_wheel_keeps_real_browser_errors(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        backend = PlaywrightBackend()
        backend._pages["t1"] = SimpleNamespace(
            mouse=SimpleNamespace(move=AsyncMock(side_effect=RuntimeError("Target closed"))),
        )
        with pytest.raises(BrowserCommandError, match="Wheel failed: Target closed"):
            await backend.wheel("t1", 20, 30, 0, 100)


class TestEvaluateUndefined:
    def test_wrap_expression_forms(self) -> None:
        from illusion.browser.playwright_backend import _wrap_expression
        assert _wrap_expression("1 + 1") == "(() => (1 + 1))()"
        assert _wrap_expression("() => document.title") == "(() => document.title)()"
        assert _wrap_expression("async () => 42") == "(async () => 42)()"
        assert _wrap_expression("const a = 2; return a * 3;") == "(() => { const a = 2; return a * 3; })()"

    def test_sentinel_in_source(self) -> None:
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend.evaluate)
        assert "__illusion_undef_7f3a__" in src
        assert "Promise.resolve(" in src


class TestSessionRecoveryHint:
    def test_error_hint_pattern(self) -> None:
        from illusion.browser.base import BrowserCommandError
        from illusion.tools.browser_tools import _error
        result = _error(BrowserCommandError("Target page, tab or webview closed"))
        assert result.is_error
        assert "Recovery:" in result.output
        assert "browser_close" in result.output

    def test_plain_error_untouched(self) -> None:
        from illusion.browser.base import BrowserCommandError
        from illusion.tools.browser_tools import _error
        result = _error(BrowserCommandError("Click failed: timeout"))
        assert "Recovery:" not in result.output


class TestTypeFocusSemantics:
    """P1-1 第三轮：ref 路径 focus() 而非 click()（点击折叠 select-all 选区）。"""

    def test_ref_path_uses_focus_not_click(self) -> None:
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend.type_text)
        # 关键契约：查聚焦状态跳过、focus() 聚焦；type_text 内不得出现 locator.click
        assert "focus_state" in src
        assert "locator.focus(" in src
        assert "locator.click(" not in src

    def test_append_hint_suggests_select_all(self) -> None:
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend.type_text)
        # P2-1 文案必须引导真实可行的替换路径
        assert "appended" in src
        assert "Control+a" in src
        # 旧文案（误导：传 ref 并不替换）不得再出现
        assert "pass a ref to replace" not in src


class TestEvalNestedUndefined:
    """P1-4：哨兵序列化契约（嵌套 undefined 在文本输出中保留）。"""

    def test_sentinel_render(self) -> None:
        from illusion.browser.playwright_backend import _render_eval_result
        # 顶层 undefined
        assert _render_eval_result({"__illusion_undef_7f3a__": 1}) == "undefined"
        # 嵌套
        assert _render_eval_result({"a": {"__illusion_undef_7f3a__": 1}}) == '{"a": undefined}'
        assert _render_eval_result([1, {"__illusion_undef_7f3a__": 1}]) == '[1, undefined]'
        # 混合 null
        assert _render_eval_result(
            {"a": {"__illusion_undef_7f3a__": 1}, "b": None},
        ) == '{"a": undefined, "b": null}'
        # 字符串原样
        assert _render_eval_result("hi") == "hi"

    def test_sentinel_in_evaluate_source(self) -> None:
        import inspect

        from illusion.browser.playwright_backend import PlaywrightBackend
        src = inspect.getsource(PlaywrightBackend.evaluate)
        assert "__illusion_undef_7f3a__" in src
        assert "toJSON" in src  # Date 等对象兼容


class TestDesktopBridgePickOps:
    """桌面桥 pick 操作与 Electron 控制服务器 op 表对齐（审查修复回归）。"""

    def test_pick_script_posts_pickscript(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser import desktop_bridge as mod

        captured: dict[str, object] = {}

        class FakeBridge(mod.DesktopBridgeBackend):
            async def _post(self, op: str, payload: dict | None = None, timeout: float = 30.0) -> dict:
                captured["op"] = op
                captured["payload"] = payload or {}
                return {"element": {"tagName": "button"}}

        bridge = FakeBridge()
        result = asyncio_run(bridge.pick_script("t1", "(() => 1)()"))
        assert captured["op"] == "pickScript"
        assert captured["payload"]["script"] == "(() => 1)()"
        assert result == {"tagName": "button"}

    def test_pick_cancel_posts_pickcancel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from illusion.browser import desktop_bridge as mod

        captured: dict[str, object] = {}

        class FakeBridge(mod.DesktopBridgeBackend):
            async def _post(self, op: str, payload: dict | None = None, timeout: float = 30.0) -> dict:
                captured["op"] = op
                return {}

        asyncio_run(FakeBridge().pick_cancel("t1"))
        assert captured["op"] == "pickCancel"

    def test_coordinate_pick_not_supported(self) -> None:
        """坐标拾取在桌面桥不覆盖 → 继承基类 not supported（诚实报错而非 Unknown op）。"""
        from illusion.browser.base import BrowserCommandError
        from illusion.browser.desktop_bridge import DesktopBridgeBackend

        bridge = DesktopBridgeBackend.__new__(DesktopBridgeBackend)
        with pytest.raises(BrowserCommandError, match="not supported"):
            asyncio_run(bridge.pick("t1", 1.0, 2.0))


class TestPickScriptTemplatePlaceholder:
    """坐标拾取模板占位符贯通（此前 __PICK_XY__ 与模板失配 → 静默 (0,0)）。"""

    def test_placeholder_substituted(self) -> None:
        import json

        from illusion.browser.snapshot import PICK_SCRIPT_TEMPLATE

        args = json.dumps({"x": 15.0, "y": 25.0})
        script = PICK_SCRIPT_TEMPLATE.replace("__PICK_XY_ARGS__", args)
        assert "__PICK_XY_ARGS__" not in script
        assert '"x": 15.0' in script and '"y": 25.0' in script


def asyncio_run(coro):  # 局部辅助：避免顶部再导 asyncio（文件已有用例独立成类）
    import asyncio

    return asyncio.run(coro)


class TestNavigationRecovery:
    @pytest.mark.parametrize("new_tab", [False, True])
    async def test_tool_timeout_synchronizes_state_and_frame(self, tmp_path, new_tab):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.tools.base import ToolExecutionContext
        from illusion.tools.browser_tools import BrowserNavigateInput, BrowserNavigateTool

        tab = TabInfo("t1", url="https://slow.example", active=True)
        backend = SimpleNamespace(
            list_tabs=AsyncMock(return_value=[tab]),
            navigate=AsyncMock(side_effect=BrowserCommandError("Navigation timed out")),
            new_tab=AsyncMock(side_effect=BrowserCommandError("Navigation timed out")),
            get_active_tab=AsyncMock(return_value=tab),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager.notify_state = AsyncMock()
        manager.panel_capture = AsyncMock()
        result = await BrowserNavigateTool().execute(
            BrowserNavigateInput(url=tab.url, new_tab=new_tab),
            ToolExecutionContext(cwd=tmp_path, metadata={"browser_manager": manager}),
        )
        assert result.is_error and result.output == "Navigation timed out"
        manager.notify_state.assert_awaited_once()
        manager.panel_capture.assert_awaited_once_with("t1", source="tool")

    async def test_tabs_new_timeout_synchronizes_state_and_frame(self, tmp_path):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.tools.base import ToolExecutionContext
        from illusion.tools.browser_tools import BrowserTabsInput, BrowserTabsTool

        backend = SimpleNamespace(
            new_tab=AsyncMock(side_effect=BrowserCommandError("Navigation timed out")),
            get_active_tab=AsyncMock(return_value=TabInfo("t1", active=True)),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager.notify_state = AsyncMock()
        manager.panel_capture = AsyncMock()
        result = await BrowserTabsTool().execute(
            BrowserTabsInput(action="new", url="https://slow.example"),
            ToolExecutionContext(cwd=tmp_path, metadata={"browser_manager": manager}),
        )
        assert result.is_error and result.output == "Navigation timed out"
        backend.new_tab.assert_awaited_once_with("https://slow.example", wait_load=True)
        manager.notify_state.assert_awaited_once()
        manager.panel_capture.assert_awaited_once_with("t1", source="tool")

    async def test_late_page_event_restores_state_and_frame(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.base import PageState
        from illusion.browser.playwright_backend import PlaywrightBackend

        callbacks = {}
        page = SimpleNamespace(main_frame=object(), on=lambda name, callback: callbacks.__setitem__(name, callback))
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        tab = TabInfo("t1", url="https://slow.example", active=True)
        backend.get_state = AsyncMock(return_value=PageState(tabs=[tab]))
        backend.get_active_tab = AsyncMock(return_value=tab)
        manager = BrowserManager()
        manager._backend = backend
        manager._open = True
        manager.on_state_change = AsyncMock()
        manager.capture_frame = AsyncMock()
        backend.on_page_change = manager._on_page_change
        backend._watch_page("t1", page)
        callbacks["framenavigated"](object())
        assert not backend._page_tasks
        callbacks["domcontentloaded"](page)
        await asyncio.gather(*backend._page_tasks)
        if manager._page_change_flush is not None:
            await manager._page_change_flush
        manager.on_state_change.assert_awaited_once()
        manager.capture_frame.assert_awaited_once_with("t1")
        manager.capture_frame.reset_mock()
        manager._open = False
        callbacks["load"](page)
        await asyncio.gather(*backend._page_tasks)
        if manager._page_change_flush is not None:
            await manager._page_change_flush
        manager.capture_frame.assert_not_awaited()

    async def test_page_change_events_coalesce_into_single_push(self):
        """窗口内连发多次页面事件只产生一次状态推送与一次补拍。"""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.base import PageState
        from illusion.browser.manager import PAGE_CHANGE_COALESCE_S
        from illusion.browser.playwright_backend import PlaywrightBackend

        callbacks = {}
        page = SimpleNamespace(main_frame=object(), on=lambda name, callback: callbacks.__setitem__(name, callback))
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        tab = TabInfo("t1", url="https://slow.example", active=True)
        backend.get_state = AsyncMock(return_value=PageState(tabs=[tab]))
        backend.get_active_tab = AsyncMock(return_value=tab)
        manager = BrowserManager()
        manager._backend = backend
        manager._open = True
        manager.on_state_change = AsyncMock()
        manager.capture_frame = AsyncMock()
        backend.on_page_change = manager._on_page_change
        backend._watch_page("t1", page)
        callbacks["framenavigated"](object())
        callbacks["domcontentloaded"](page)
        callbacks["load"](page)
        await asyncio.gather(*backend._page_tasks)
        # 合并窗口内尚未推送（排水任务还在睡眠）
        assert manager.on_state_change.await_count == 0
        assert manager._page_change_flush is not None
        await asyncio.wait_for(manager._page_change_flush, PAGE_CHANGE_COALESCE_S * 10)
        manager.on_state_change.assert_awaited_once()
        manager.capture_frame.assert_awaited_once_with("t1")

    async def test_frame_source_defaults_panel_and_tool_marks_tool(self):
        """帧来源标记：面板/页面事件补拍为 panel，agent 工具操作为 tool。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.base import ScreenshotData

        tab = TabInfo("t1", url="https://example.com", active=True)
        backend = SimpleNamespace(
            capture_panel_frame=AsyncMock(return_value=ScreenshotData(data=b"jpeg")),
            list_tabs=AsyncMock(return_value=[tab]),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager._open = True
        frames = []

        async def on_frame(frame):
            frames.append(frame)

        manager.on_frame = on_frame
        await manager.capture_frame("t1")
        await manager.panel_capture("t1", source="tool")
        assert [f["source"] for f in frames] == ["panel", "tool"]
        assert [f["tab_id"] for f in frames] == ["t1", "t1"]

    async def test_schedule_capture_coalesces_requests_per_tab(self):
        """进行中同 tab 的重复抓帧请求合并为完成后补抓一次。"""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.base import ScreenshotData

        calls = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def capture_panel_frame(tab_id):
            calls.append(tab_id)
            started.set()
            await release.wait()
            return ScreenshotData(data=b"jpeg")

        backend = SimpleNamespace(
            capture_panel_frame=capture_panel_frame,
            list_tabs=AsyncMock(return_value=[TabInfo("t1", url="https://example.com", active=True)]),
        )
        manager = BrowserManager()
        manager._backend = backend
        manager._open = True
        manager.schedule_capture("t1")
        await started.wait()
        manager.schedule_capture("t1")  # 重复请求不叠加
        manager.schedule_capture("t1", source="tool")  # 最新请求的 source 生效
        release.set()
        for _ in range(50):
            if not manager._capture_tasks:
                break
            await asyncio.sleep(0.005)
        assert calls == ["t1", "t1"]
        # 合并后的补抓采用最新请求的 source 标记
        assert manager.last_frame is not None and manager.last_frame["source"] == "tool"
        assert not manager._capture_inflight
        assert not manager._capture_repeat

    async def test_schedule_capture_silent_when_browser_closed(self):
        """浏览器未运行时不抛错（后台任务静默结束）。"""
        import asyncio

        manager = BrowserManager()
        manager.schedule_capture("t1")
        for _ in range(50):
            if not manager._capture_tasks:
                break
            await asyncio.sleep(0.005)
        assert not manager._capture_tasks
        assert not manager._capture_inflight

    @pytest.mark.parametrize("action", ["navigate", "reload", "go_back", "go_forward"])
    async def test_navigation_uses_same_dom_ready_budget(self, action):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import NAVIGATE_TIMEOUT_MS, PlaywrightBackend

        page = SimpleNamespace(url="https://slow.example", title=AsyncMock(return_value="Slow"))
        method = "goto" if action == "navigate" else action
        setattr(page, method, AsyncMock())
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        args = ("t1", page.url) if action == "navigate" else ("t1",)
        await getattr(backend, action)(*args)
        assert getattr(page, method).await_args.kwargs == {
            "wait_until": "domcontentloaded", "timeout": NAVIGATE_TIMEOUT_MS,
        }
        assert NAVIGATE_TIMEOUT_MS == 30000

    async def test_panel_capture_reads_composited_frame_without_dom_wait(self):
        import base64
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        cdp = SimpleNamespace(send=AsyncMock(return_value={"data": base64.b64encode(b"jpeg").decode()}), detach=AsyncMock())
        page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)), screenshot=AsyncMock())
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        shot = await backend.capture_panel_frame("t1")
        assert shot.data == b"jpeg"
        cdp.send.assert_awaited_once_with("Page.captureScreenshot", {
            "format": "jpeg", "quality": 80, "captureBeyondViewport": False,
        })
        cdp.detach.assert_awaited_once()
        page.screenshot.assert_not_awaited()

    @pytest.mark.parametrize("full_page", [False, True])
    async def test_screenshot_returns_composited_frame_without_font_wait(self, full_page):
        import base64
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        async def send(method, _params=None):
            if method == "Page.getLayoutMetrics":
                return {"cssContentSize": {"width": 1280, "height": 2400}}
            return {"data": base64.b64encode(b"frame").decode()}

        cdp = SimpleNamespace(send=AsyncMock(side_effect=send), detach=AsyncMock())
        page = SimpleNamespace(
            context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)),
            screenshot=AsyncMock(side_effect=RuntimeError("waiting for fonts to load")),
        )
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        shot = await backend.screenshot("t1", full_page=full_page)
        assert shot.data == b"frame" and shot.mime == "image/jpeg"
        page.screenshot.assert_not_awaited()
        method, params = cdp.send.await_args.args
        assert method == "Page.captureScreenshot"
        assert params["captureBeyondViewport"] is full_page
        if full_page:
            assert params["clip"] == {"x": 0, "y": 0, "width": 1280.0, "height": 2400.0, "scale": 1}
        else:
            assert "clip" not in params
        cdp.detach.assert_awaited_once()

    async def test_screenshot_timeout_reports_no_composited_frame(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        async def never(*_):
            await asyncio.sleep(30)

        cdp = SimpleNamespace(send=AsyncMock(side_effect=never), detach=AsyncMock())
        page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)))
        backend = PlaywrightBackend()
        backend._pages["t1"] = page
        with pytest.raises(BrowserCommandError, match="no composited frame within 15000ms"):
            await backend._cdp_screenshot(page, full_page=False, timeout_ms=15000)
        cdp.detach.assert_awaited_once()

    @pytest.mark.parametrize("action", ["new_tab", "navigate", "reload", "go_back", "go_forward"])
    async def test_desktop_navigation_http_budget_covers_attach_and_dom_ready(self, action):
        from unittest.mock import AsyncMock

        from illusion.browser.desktop_bridge import DesktopBridgeBackend

        backend = DesktopBridgeBackend()
        backend._post = AsyncMock(return_value={"tab": {"id": "t1"}})
        args = ("https://slow.example",) if action == "new_tab" else (
            ("t1", "https://slow.example") if action == "navigate" else ("t1",)
        )
        await getattr(backend, action)(*args)
        assert backend._post.await_args.kwargs["timeout"] == 45.0

    async def test_panel_capture_detaches_when_capture_fails(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        cdp = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("Not ready")), detach=AsyncMock())
        backend = PlaywrightBackend()
        backend._pages["t1"] = SimpleNamespace(context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp)))
        assert await backend.capture_panel_frame("t1") is None
        cdp.detach.assert_awaited_once()

    async def test_browser_close_cancels_page_pushes(self):
        import asyncio

        from illusion.browser.playwright_backend import PlaywrightBackend

        backend = PlaywrightBackend()
        pending = asyncio.create_task(asyncio.Event().wait())
        backend._page_tasks.add(pending)
        await backend.aclose()
        assert pending.cancelled()
        assert not backend._page_tasks


class TestPlanModeBlocksBrowserInteractions:
    """plan 模式下浏览器交互类工具必须被拦（不得凭 is_read_only 放行）。"""

    def _checker(self) -> object:
        from illusion.config.settings import PermissionSettings
        from illusion.permissions.checker import PermissionChecker
        from illusion.permissions.modes import PermissionMode

        settings = PermissionSettings(mode=PermissionMode.PLAN)
        return PermissionChecker(settings)

    def test_interactive_blocked(self) -> None:
        from illusion.permissions.checker import PLAN_BLOCKED_BROWSER_TOOLS

        checker = self._checker()
        for name in sorted(PLAN_BLOCKED_BROWSER_TOOLS):
            decision = checker.evaluate(name, is_read_only=True)
            assert not decision.allowed, f"{name} should be blocked in plan mode"
            assert decision.auto_blocked

    def test_blocking_set_covers_mutating_tools(self) -> None:
        """阻断集必须覆盖全部可改变页面状态的 browser_* 工具——
        新增交互类工具时若漏登记，此用例先行失败。"""
        from illusion.permissions.checker import PLAN_BLOCKED_BROWSER_TOOLS

        assert PLAN_BLOCKED_BROWSER_TOOLS == {
            "browser_navigate", "browser_click", "browser_type",
            "browser_press_key", "browser_scroll", "browser_tabs",
            "browser_close", "browser_resize", "browser_evaluate",
        }

    def test_observation_allowed(self) -> None:
        checker = self._checker()
        for name in ("browser_snapshot", "browser_screenshot", "browser_wait"):
            decision = checker.evaluate(name, is_read_only=True)
            assert decision.allowed, f"{name} should remain allowed in plan mode"


class TestPlaywrightRecoveryAndToolFrames:
    async def test_read_paths_rebuild_disconnected_browser(self):
        """浏览器断连后读路径（list_tabs/get_state）也会触发 start() 重建。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        backend = PlaywrightBackend()
        backend._browser = SimpleNamespace(is_connected=lambda: False, close=AsyncMock())
        backend._context = SimpleNamespace(close=AsyncMock())
        backend._pages["t1"] = SimpleNamespace()
        start = AsyncMock()
        start.side_effect = lambda: backend._pages.clear()
        backend.start = start

        assert await backend.list_tabs() == []
        start.assert_awaited_once()

        start.reset_mock()
        state = await backend.get_state()
        assert state.tabs == []
        start.assert_awaited_once()

    async def test_connected_browser_skips_rebuild(self):
        """浏览器仍连接时不重建（避免无谓启动）。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        backend = PlaywrightBackend()
        backend._browser = SimpleNamespace(is_connected=lambda: True)
        backend._context = SimpleNamespace()
        backend.start = AsyncMock()
        assert await backend.list_tabs() == []
        backend.start.assert_not_awaited()

    async def test_navigation_paths_check_liveness(self):
        """navigate/reload/go_back/go_forward 入口同样执行惰性健康检查。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        page = SimpleNamespace(
            url="https://example.com",
            title=AsyncMock(return_value="T"),
            goto=AsyncMock(), reload=AsyncMock(), go_back=AsyncMock(), go_forward=AsyncMock(),
        )
        backend = PlaywrightBackend()
        backend._browser = SimpleNamespace(is_connected=lambda: True)
        backend._context = SimpleNamespace()
        backend._pages["t1"] = page
        backend.start = AsyncMock()
        await backend.navigate("t1", "https://other.example")
        await backend.reload("t1")
        await backend.go_back("t1")
        await backend.go_forward("t1")
        backend.start.assert_not_awaited()

    async def test_new_tab_wraps_playwright_error(self):
        """new_page 的裸 Playwright 异常归一化为 BrowserCommandError。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.playwright_backend import PlaywrightBackend

        backend = PlaywrightBackend()
        backend.start = AsyncMock()
        backend._context = SimpleNamespace(
            new_page=AsyncMock(side_effect=RuntimeError("Target page, context or browser has been closed")),
        )
        with pytest.raises(BrowserCommandError, match="New tab failed: Target page"):
            await backend.new_tab(None)

    async def test_start_rebuilds_disconnected_browser(self, monkeypatch):
        """start() 检测断连浏览器：teardown 旧对象并重建新上下文。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import playwright.async_api as pw_api

        import illusion.browser.playwright_backend as pb_mod
        from illusion.browser import executable as exe
        from illusion.browser.playwright_backend import PlaywrightBackend

        old_browser = SimpleNamespace(is_connected=lambda: False, close=AsyncMock())
        old_context = SimpleNamespace(close=AsyncMock())
        old_pw = SimpleNamespace(stop=AsyncMock())

        new_context = SimpleNamespace(new_page=AsyncMock(), close=AsyncMock())
        new_browser = SimpleNamespace(
            is_connected=lambda: True,
            new_context=AsyncMock(return_value=new_context),
            close=AsyncMock(),
        )
        new_pw = SimpleNamespace(
            chromium=SimpleNamespace(launch=AsyncMock(return_value=new_browser)),
            stop=AsyncMock(),
        )

        class FakePlaywright:
            async def start(self):
                return new_pw

        monkeypatch.setattr(pw_api, "async_playwright", lambda: FakePlaywright())
        monkeypatch.setattr(pb_mod, "resolve_launch_kwargs", AsyncMock(return_value={}))
        monkeypatch.setattr(exe, "resolve_proxy", lambda setting: None)

        backend = PlaywrightBackend()
        backend._browser = old_browser
        backend._context = old_context
        backend._pw = old_pw
        backend._pages["t1"] = object()
        await backend.start()
        old_context.close.assert_awaited_once()
        old_browser.close.assert_awaited_once()
        old_pw.stop.assert_awaited_once()
        assert backend._browser is new_browser
        assert backend._context is new_context
        assert backend._pages == {}

    async def test_browser_screenshot_frame_marks_tool_source(self, tmp_path):
        """browser_screenshot 推送的帧必须带 source='tool'（前端据此自动跟随）。"""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.browser.base import ScreenshotData
        from illusion.tools.base import ToolExecutionContext
        from illusion.tools.browser_tools import BrowserScreenshotInput, BrowserScreenshotTool

        tab = TabInfo("t1", url="https://example.com", title="Example", active=True)
        backend = SimpleNamespace(
            get_active_tab=AsyncMock(return_value=tab),
            screenshot=AsyncMock(return_value=ScreenshotData(data=b"jpeg", mime="image/jpeg", width=10, height=10)),
        )
        manager = BrowserManager()
        manager._backend = backend
        frames = []

        async def on_frame(frame):
            frames.append(frame)

        manager.on_frame = on_frame
        result = await BrowserScreenshotTool().execute(
            BrowserScreenshotInput(),
            ToolExecutionContext(cwd=tmp_path, metadata={"browser_manager": manager}),
        )
        assert not result.is_error
        assert len(frames) == 1
        assert frames[0]["source"] == "tool"
        assert frames[0]["tab_id"] == "t1"
