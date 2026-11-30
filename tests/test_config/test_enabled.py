"""统一 enabled_* 启用映射解析测试（config/enabled.py）。

覆盖精确名/大小写不敏感/通配回退、分层优先级与写入语义。
"""

from __future__ import annotations

from illusion.config.enabled import WILDCARD, lookup, resolve, set_entry


class TestLookup:
    """单映射查找。"""

    def test_missing_returns_none(self) -> None:
        assert lookup(None, "a") is None
        assert lookup({}, "a") is None
        assert lookup({"b": False}, "a") is None

    def test_exact_and_case_insensitive(self) -> None:
        assert lookup({"a": False}, "a") is False
        assert lookup({"A": False}, "a") is False
        assert lookup({"a": True}, "A") is True

    def test_exact_beats_wildcard(self) -> None:
        assert lookup({"*": False, "a": True}, "a") is True
        assert lookup({"*": True, "a": False}, "a") is False

    def test_wildcard_fallback(self) -> None:
        assert lookup({"*": False}, "anything") is False


class TestResolve:
    """分层解析：精确名（项目→用户）→ 通配（项目→用户）→ 缺省。"""

    def test_default_true(self) -> None:
        assert resolve("a") is True
        assert resolve("a", {}, None) is True

    def test_project_wins_on_same_name(self) -> None:
        assert resolve("a", {"a": False}, {"a": True}) is False
        assert resolve("a", {"a": True}, {"a": False}) is True

    def test_user_specific_beats_project_wildcard(self) -> None:
        # 用户对具体名的显式声明优先于项目整体通配
        assert resolve("a", {"*": False}, {"a": True}) is True
        assert resolve("a", {"*": True}, {"a": False}) is False

    def test_wildcard_fallback_order(self) -> None:
        assert resolve("a", {"*": False}, {}) is False
        assert resolve("a", {}, {"*": False}) is False
        assert resolve("a", {}, {}, default=False) is False

    def test_plugin_manifest_default(self) -> None:
        assert resolve("plugin", {}, {}, default=False) is False


class TestSetEntry:
    """写入语义：始终落布尔值，同名大小写复用原键。"""

    def test_insert_and_update(self) -> None:
        prefs: dict[str, bool] = {}
        assert set_entry(prefs, "a", False) is True
        assert prefs == {"a": False}
        assert set_entry(prefs, "a", True) is True
        assert prefs == {"a": True}
        assert set_entry(prefs, "a", True) is False

    def test_case_insensitive_reuses_key(self) -> None:
        prefs = {"Academic-Research": False}
        assert set_entry(prefs, "academic-research", True) is True
        assert prefs == {"Academic-Research": True}

    def test_wildcard_preserved(self) -> None:
        prefs = {"*": False}
        set_entry(prefs, "a", True)
        assert prefs == {"*": False, "a": True}
        assert WILDCARD in prefs
