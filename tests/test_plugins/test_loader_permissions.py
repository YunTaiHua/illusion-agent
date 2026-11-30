"""插件来源选择、硬拒绝与开关持久化的回归。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from illusion.config.paths import get_config_file_path
from illusion.config.settings import Settings, load_settings, save_settings
from illusion.permissions.loader import load_project_permissions
from illusion.plugins.loader import (
    get_project_plugins_dir,
    get_user_plugins_dir,
    load_plugins,
    native_browser_enabled,
    set_plugin_enabled,
)


def _install(root: Path, dirname: str, name: str, *, default: bool = True) -> Path:
    path = root / dirname
    manifest = path / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"name": name, "enabledByDefault": default}), encoding="utf-8")
    return path


def test_project_switch_isolated_by_workspace_and_preserves_document(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for cwd in (a, b):
        _install(get_project_plugins_dir(cwd), "directory-name", "shared", default=False)
    save_settings(Settings(enabled_plugins={"shared": True, "global-only": False}))
    before_settings = get_config_file_path().read_bytes()
    path = a / ".illusion" / "permissions.json"
    before = {
        "enabled_rules": {"rule": False}, "enabled_memory": False,
        "enabled_skills": {"skill": False}, "enabled_hooks": {"Stop": False},
        "enabled_mcp_servers": {"mcp": False},
        "future": {"nested": [1, 2]}, "enabled_plugins": {"other": False},
    }
    path.write_text(json.dumps(before), encoding="utf-8")

    for cwd in (a, b):
        (plugin,) = load_plugins(load_settings(), cwd)
        assert (plugin.name, plugin.scope, plugin.enabled) == ("shared", "project", False)

    for enabled in (True, False, True):
        assert set_plugin_enabled("shared", enabled, a) == "project"
        (project_a,) = load_plugins(load_settings(), a)
        (project_b,) = load_plugins(load_settings(), b)
        assert project_a.enabled is enabled and project_b.enabled is False
        assert json.loads(path.read_text(encoding="utf-8")) == {
            **before, "enabled_plugins": {"other": False, "shared": enabled},
        }
    assert get_config_file_path().read_bytes() == before_settings
    assert not (b / ".illusion" / "permissions.json").exists()


def test_shadowing_uses_the_selected_install_even_when_disabled(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    user_path = _install(get_user_plugins_dir(), "user-copy", "demo")
    project_path = _install(get_project_plugins_dir(a), "project-copy", "demo", default=False)
    b.mkdir()
    save_settings(Settings(enabled_plugins={"demo": True}))
    settings_path = get_config_file_path()
    before = settings_path.read_bytes()
    (local,) = load_plugins(load_settings(), a)
    (user,) = load_plugins(load_settings(), b)
    assert (local.path, local.scope, local.enabled) == (project_path, "project", False)
    assert (user.path, user.scope, user.enabled) == (user_path, "user", True)

    with pytest.raises(ValueError, match="scope 'project'"):
        set_plugin_enabled("demo", False, a, scope="user")
    assert settings_path.read_bytes() == before
    assert not (a / ".illusion" / "permissions.json").exists()
    assert set_plugin_enabled("demo", True, a, scope="project") == "project"
    assert set_plugin_enabled("demo", False, b) == "user"
    assert load_settings().enabled_plugins == {"demo": False}
    assert not (b / ".illusion").exists()
    assert load_plugins(load_settings(), a)[0].enabled
    assert not load_plugins(load_settings(), b)[0].enabled

    # 已打开的项目列表项在安装移除后必须拒绝，而不能写入同名用户副本。
    (project_path / ".claude-plugin" / "plugin.json").unlink()
    with pytest.raises(ValueError, match="scope 'user'"):
        set_plugin_enabled("demo", True, a, scope="project")
    assert load_settings().enabled_plugins == {"demo": False}


def test_unknown_names_and_unrelated_paths_cannot_create_settings(tmp_path: Path) -> None:
    outside = _install(tmp_path, "outside", "not-installed")
    a = tmp_path / "a"
    for name in ("missing", str(outside), "not-installed", "../outside"):
        with pytest.raises(ValueError, match="not found"):
            set_plugin_enabled(name, True, a)
    assert load_plugins(Settings(), a) == []
    assert not get_user_plugins_dir().parent.exists()
    assert not (a / ".illusion").exists()


def test_project_map_overrides_user_installs_and_project_installs(tmp_path: Path) -> None:
    """项目级 enabled_plugins 是覆盖全部安装的策略层：同作用域内以项目声明为准。"""
    _install(get_user_plugins_dir(), "global", "global")
    _install(get_project_plugins_dir(tmp_path), "local", "local")
    save_settings(Settings(enabled_plugins={"global": True, "local": False}))
    path = tmp_path / ".illusion" / "permissions.json"
    path.write_text(
        json.dumps({"enabled_plugins": {"global": False, "local": True}}),
        encoding="utf-8",
    )

    plugins = {plugin.name: plugin for plugin in load_plugins(load_settings(), tmp_path)}
    # 用户级插件：项目精确名 false 覆盖用户映射 true
    assert plugins["global"].enabled is False
    # 项目级插件：项目精确名 true 覆盖清单默认/用户映射
    assert plugins["local"].enabled is True

    # 启用与其它模块同语义：清除当前生效的（项目级）禁用声明后恢复正常
    assert set_plugin_enabled("global", True, tmp_path) == "user"
    assert "global" not in load_project_permissions(tmp_path).enabled_plugins
    plugins = {plugin.name: plugin for plugin in load_plugins(load_settings(), tmp_path)}
    assert plugins["global"].enabled is True


def test_wildcard_disables_project_installs_and_user_specific_wins(tmp_path: Path) -> None:
    """项目级 "*": false 关闭其余插件；用户级对具体名的显式声明优先于通配。"""
    _install(get_user_plugins_dir(), "global", "global")
    _install(get_project_plugins_dir(tmp_path), "local", "local")
    save_settings(Settings(enabled_plugins={"global": True}))
    path = tmp_path / ".illusion" / "permissions.json"
    path.write_text('{"enabled_plugins":{"*":false}}', encoding="utf-8")

    plugins = {plugin.name: plugin for plugin in load_plugins(load_settings(), tmp_path)}
    assert plugins["local"].enabled is False  # 项目安装只受项目映射约束
    assert plugins["global"].enabled is True  # 用户具体名优先于项目通配


def test_coincident_roots_stay_user_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / ".illusion"
    monkeypatch.setenv("ILLUSION_CONFIG_DIR", str(root))
    _install(get_user_plugins_dir(), "coincident", "demo", default=False)
    path = root / "permissions.json"
    path.write_text('{"enabled_plugins":{"demo":true}}', encoding="utf-8")
    before = path.read_bytes()
    # 安装来源判定为用户级；项目级策略映射（与用户根重合时同目录）
    # 对全部安装生效，因此 demo 按显式 true 启用
    (plugin,) = load_plugins(Settings(), tmp_path)
    assert (plugin.scope, plugin.enabled) == ("user", True)
    # 已启用且无禁用声明：启用是纯无操作，不写任何一层
    assert set_plugin_enabled("demo", True, tmp_path) == "user"
    assert "demo" not in load_settings().enabled_plugins
    assert path.read_bytes() == before
    assert load_plugins(load_settings(), tmp_path)[0].enabled is True


def test_seeded_browser_precedes_all_namesakes(tmp_path: Path) -> None:
    from illusion.browser.seeding import seed_builtin_browser_plugin

    _install(get_user_plugins_dir(), "000-first", "browser-use")
    _install(get_project_plugins_dir(tmp_path), "project", "browser-use")
    (project_browser,) = load_plugins(Settings(), tmp_path)
    assert (project_browser.scope, project_browser.enabled) == ("project", True)
    assert project_browser.is_builtin_browser is False
    assert not native_browser_enabled([project_browser])
    assert not native_browser_enabled(load_plugins(Settings(), tmp_path / "other"))

    target = seed_builtin_browser_plugin()
    (seeded,) = load_plugins(Settings(), tmp_path)
    assert (seeded.path, seeded.scope, seeded.enabled) == (target, "user", False)
    assert seeded.is_builtin_browser is True
    assert set_plugin_enabled("browser-use", True, tmp_path) == "user"
    assert native_browser_enabled(load_plugins(load_settings(), tmp_path))
    assert not (tmp_path / ".illusion" / "permissions.json").exists()


@pytest.mark.parametrize("scope", ["user", "project"])
@pytest.mark.parametrize("legacy_path", ["plugin.json", ".claude-plugin/plugin.json"])
def test_old_effective_manifest_identity_uses_manifest_name(tmp_path: Path, scope: str, legacy_path: str) -> None:
    root = get_user_plugins_dir() if scope == "user" else get_project_plugins_dir(tmp_path)
    install = root / "different-folder"
    primary = install / ".illusion-plugin" / "plugin.json"
    primary.parent.mkdir(parents=True)
    primary.write_text('{"name":"modern"}', encoding="utf-8")
    old = install / legacy_path
    old.parent.mkdir(exist_ok=True)
    old.write_text('{"name":"legacy"}', encoding="utf-8")
    (loaded,) = load_plugins(Settings(), tmp_path)
    assert loaded.name == "modern" and loaded.scope == scope
    policy = tmp_path / ".illusion" / "permissions.json"
    policy.parent.mkdir(exist_ok=True)
    # 启用映射按实际生效清单名解析：modern 关闭、legacy 键不命中
    policy.write_text('{"enabled_plugins":{"modern":false}}', encoding="utf-8")
    (loaded,) = load_plugins(Settings(), tmp_path)
    assert loaded.enabled is False
    policy.write_text('{"enabled_plugins":{"legacy":false}}', encoding="utf-8")
    (loaded,) = load_plugins(Settings(), tmp_path)
    assert loaded.enabled is True
    assert not get_config_file_path().exists()

    # 无效旧清单（或从未被旧版选中的同名候选）不改变新版优先级。
    old.write_text('{"name":"legacy","agents":{}}', encoding="utf-8")
    if legacy_path == "plugin.json":
        fallback = install / ".claude-plugin" / "plugin.json"
        fallback.parent.mkdir()
        fallback.write_text('{"name":"legacy"}', encoding="utf-8")
    assert [p.name for p in load_plugins(Settings(), tmp_path)] == ["modern"]
    assert set_plugin_enabled("modern", False, tmp_path) == scope


def test_plugin_toggle_round_trip_is_clean_and_scoped(tmp_path: Path) -> None:
    """插件启停：禁用只写所属层级；启用清除生效禁用声明后回到默认。"""
    _install(get_user_plugins_dir(), "user-plug", "global-demo")          # 清单默认启用
    _install(get_project_plugins_dir(tmp_path), "proj-plug", "local-demo")
    path = tmp_path / ".illusion" / "permissions.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    # 项目级插件：禁用写项目层，启用清除条目回到干净状态
    assert set_plugin_enabled("local-demo", False, tmp_path) == "project"
    assert json.loads(path.read_text(encoding="utf-8"))["enabled_plugins"] == {"local-demo": False}
    assert "local-demo" not in load_settings().enabled_plugins
    assert set_plugin_enabled("local-demo", True, tmp_path) == "project"
    assert "local-demo" not in json.loads(path.read_text(encoding="utf-8"))["enabled_plugins"]
    assert load_plugins(load_settings(), tmp_path)[0].enabled is True

    # 用户级插件：禁用只写用户配置，项目文件不新增条目
    assert set_plugin_enabled("global-demo", False, tmp_path) == "user"
    assert load_settings().enabled_plugins["global-demo"] is False
    assert "global-demo" not in json.loads(path.read_text(encoding="utf-8"))["enabled_plugins"]
    # 启用清除用户层条目，往返后回到干净状态
    assert set_plugin_enabled("global-demo", True, tmp_path) == "user"
    assert "global-demo" not in load_settings().enabled_plugins

    # 默认关闭的插件：启用需显式 true（写所属层），禁用后回到默认
    _install(get_project_plugins_dir(tmp_path), "off-plug", "off-demo", default=False)
    assert set_plugin_enabled("off-demo", True, tmp_path) == "project"
    assert json.loads(path.read_text(encoding="utf-8"))["enabled_plugins"]["off-demo"] is True
    by_name = {p.name: p for p in load_plugins(load_settings(), tmp_path)}
    assert by_name["off-demo"].enabled is True
    assert set_plugin_enabled("off-demo", False, tmp_path) == "project"
    by_name = {p.name: p for p in load_plugins(load_settings(), tmp_path)}
    assert by_name["off-demo"].enabled is False
