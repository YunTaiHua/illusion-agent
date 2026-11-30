"""配置根目录指针解析与迁移测试。

覆盖：
- 指针文件解析（get_config_dir 的第三级回退：env → 指针 → 默认根）
- migrate_config_root 的搬迁/拒绝/恢复默认/关键文件失败放弃语义
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from illusion.config.migration import ConfigRootError, migrate_config_root
from illusion.config.paths import (
    clear_config_root_pointer,
    get_config_dir,
    get_config_root_pointer_path,
    read_config_root_pointer,
    write_config_root_pointer,
)


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """摘掉全局 ILLUSION_CONFIG_DIR 并把 home 指向 tmp，隔离指针文件与默认根。"""
    monkeypatch.delenv("ILLUSION_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


class TestConfigRootPointer:
    """指针文件解析顺序测试。"""

    def test_default_when_no_pointer(self, _isolated_home: Path) -> None:
        assert get_config_dir() == _isolated_home / ".illusion"

    def test_pointer_resolves_custom_root(self, _isolated_home: Path) -> None:
        target = _isolated_home / "custom-cfg"
        write_config_root_pointer(target)
        assert read_config_root_pointer() == target
        assert get_config_dir() == target

    def test_env_overrides_pointer(self, _isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write_config_root_pointer(_isolated_home / "custom-cfg")
        monkeypatch.setenv("ILLUSION_CONFIG_DIR", str(_isolated_home / "env-cfg"))
        assert get_config_dir() == _isolated_home / "env-cfg"

    def test_invalid_pointer_falls_back_to_default(self, _isolated_home: Path) -> None:
        pointer = get_config_root_pointer_path()
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text("not-json", encoding="utf-8")
        assert read_config_root_pointer() is None
        assert get_config_dir() == _isolated_home / ".illusion"

    def test_relative_pointer_value_ignored(self, _isolated_home: Path) -> None:
        pointer = get_config_root_pointer_path()
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(json.dumps({"config_root": "relative/path"}), encoding="utf-8")
        assert read_config_root_pointer() is None

    def test_clear_pointer_restores_default(self, _isolated_home: Path) -> None:
        write_config_root_pointer(_isolated_home / "custom-cfg")
        clear_config_root_pointer()
        assert read_config_root_pointer() is None
        # 幂等：再次删除不抛错
        clear_config_root_pointer()


class TestMigrateConfigRoot:
    """migrate_config_root 搬迁与校验语义测试。"""

    def _prepare_root(self, root: Path) -> None:
        (root / "skills").mkdir(parents=True)
        (root / "settings.json").write_text(json.dumps({"ui_language": "zh-CN"}), encoding="utf-8")
        (root / "skills" / "demo").mkdir()
        (root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody", encoding="utf-8")

    def test_migrate_moves_entries_and_switches_pointer(self, _isolated_home: Path) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        target = _isolated_home / "new-root"

        result = migrate_config_root(str(target))

        assert result["root"] == str(target)
        assert result["previous_root"] == str(current)
        assert set(result["moved"]) == {"settings.json", "skills"}
        assert result["failed"] == []
        assert result["restored_default"] is False
        assert (target / "settings.json").is_file()
        assert (target / "skills" / "demo" / "SKILL.md").is_file()
        # 旧根只剩指针文件（常驻默认根，不参与搬迁）
        assert [p.name for p in current.iterdir()] == [get_config_root_pointer_path().name]
        assert get_config_dir() == target

    def test_migrate_to_default_clears_pointer(self, _isolated_home: Path) -> None:
        custom = _isolated_home / "custom"
        self._prepare_root(custom)
        write_config_root_pointer(custom)
        assert get_config_dir() == custom

        result = migrate_config_root(str(_isolated_home / ".illusion"))

        assert result["restored_default"] is True
        assert not get_config_root_pointer_path().exists()
        assert get_config_dir() == _isolated_home / ".illusion"
        assert (_isolated_home / ".illusion" / "settings.json").is_file()

    def test_migrate_same_root_is_noop(self, _isolated_home: Path) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        result = migrate_config_root(str(current))
        assert result["moved"] == []
        assert result["root"] == str(current)
        assert (current / "settings.json").is_file()

    def test_migrate_refuses_nested_target(self, _isolated_home: Path) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        with pytest.raises(ConfigRootError, match="子目录"):
            migrate_config_root(str(current / "nested"))
        with pytest.raises(ConfigRootError, match="父目录"):
            migrate_config_root(str(_isolated_home))

    def test_migrate_refuses_non_empty_target(self, _isolated_home: Path) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        target = _isolated_home / "occupied"
        target.mkdir()
        (target / "stale.txt").write_text("x", encoding="utf-8")
        with pytest.raises(ConfigRootError, match="非空"):
            migrate_config_root(str(target))
        # 失败后无任何搬迁
        assert (current / "settings.json").is_file()

    def test_migrate_refuses_env_override(self, _isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        monkeypatch.setenv("ILLUSION_CONFIG_DIR", str(_isolated_home / "env-cfg"))
        with pytest.raises(ConfigRootError, match="ILLUSION_CONFIG_DIR"):
            migrate_config_root(str(_isolated_home / "target"))

    def test_migrate_refuses_relative_path(self, _isolated_home: Path) -> None:
        with pytest.raises(ConfigRootError, match="绝对路径"):
            migrate_config_root("relative/dir")

    def test_migrate_from_missing_root_switches_pointer_only(self, _isolated_home: Path) -> None:
        """当前根尚不存在（全新安装）：无内容可搬，直接切换指针"""
        target = _isolated_home / "fresh-root"
        result = migrate_config_root(str(target))
        assert result["moved"] == []
        assert result["failed"] == []
        assert get_config_dir() == target

    def test_migrate_aborts_when_critical_move_fails(self, _isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        current = _isolated_home / ".illusion"
        self._prepare_root(current)
        target = _isolated_home / "new-root"

        real_move = migrate_config_root.__globals__["shutil"].move

        def failing_move(src, dst, *args, **kwargs):
            if Path(src).name == "settings.json":
                raise OSError("simulated lock")
            return real_move(src, dst, *args, **kwargs)

        monkeypatch.setattr(
            migrate_config_root.__globals__["shutil"], "move", failing_move)

        with pytest.raises(ConfigRootError, match="settings.json"):
            migrate_config_root(str(target))
        # 关键文件搬运失败 → 整体放弃：其余条目未动、指针未切换
        assert (current / "settings.json").is_file()
        assert (current / "skills").is_dir()
        assert get_config_dir() == current
