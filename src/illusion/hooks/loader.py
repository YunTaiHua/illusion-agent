"""
钩子加载器模块
==============

从设置和插件加载钩子注册表。
格式：{ "PreToolUse": [{ "matcher": "Bash", "hooks": [...] }] }
"""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

from illusion.config.enabled import resolve
from illusion.config.paths import get_project_hooks_dir, get_user_hooks_dir
from illusion.hooks.events import HookEvent
from illusion.hooks.schemas import (
    HookDefinition,
    HookMatcherDefinition,
    parse_hook_definition,
)

logger = logging.getLogger(__name__)


class HookRegistry:
    """钩子注册表，按事件存储 HookMatcherDefinition 列表。"""

    def __init__(self) -> None:
        self._hooks: dict[HookEvent, list[HookMatcherDefinition]] = defaultdict(list)

    def register(self, event: HookEvent, matcher: HookMatcherDefinition) -> None:
        """注册一个钩子匹配器。"""
        self._hooks[event].append(matcher)

    def register_hook(self, event: HookEvent, hook: HookDefinition, matcher: str = "") -> None:
        """注册单个钩子（便捷方法）。"""
        self._hooks[event].append(HookMatcherDefinition(matcher=matcher, hooks=[hook]))

    def get(self, event: HookEvent) -> list[HookMatcherDefinition]:
        """获取指定事件的所有匹配器。"""
        return list(self._hooks.get(event, []))

    def get_hooks_flat(self, event: HookEvent) -> list[HookDefinition]:
        """获取指定事件的所有钩子（扁平列表）。"""
        hooks = []
        for matcher in self.get(event):
            hooks.extend(matcher.hooks)
        return hooks

    def summary(self) -> str:
        """生成人类可读的钩子摘要。"""
        lines: list[str] = []
        for event in HookEvent:
            matchers = self.get(event)
            if not matchers:
                continue
            lines.append(f"{event.value}:")
            for m in matchers:
                for hook in m.hooks:
                    detail = getattr(hook, "command", None) or getattr(hook, "prompt", None) or getattr(hook, "url", None) or ""
                    suffix = f" matcher={m.matcher}" if m.matcher else ""
                    lines.append(f"  - {hook.type}{suffix}: {detail}")
        return "\n".join(lines)


def _normalize_hooks_value(value: Any) -> list[HookMatcherDefinition]:
    """将事件对应的值规范化为 HookMatcherDefinition 列表。"""
    if not isinstance(value, list):
        return []
    result: list[HookMatcherDefinition] = []
    for item in value:
        if not isinstance(item, dict) or item.get("enabled", True) is False:
            continue
        if "hooks" not in item or not isinstance(item.get("hooks"), list):
            continue
        matcher = item.get("matcher", "")
        if matcher is None:
            matcher = ""
        if not isinstance(matcher, str):
            continue
        hooks: list[HookDefinition] = []
        for raw_hook in item["hooks"]:
            if not isinstance(raw_hook, dict) or raw_hook.get("enabled", True) is False:
                continue
            try:
                hooks.append(parse_hook_definition(raw_hook))
            except (TypeError, ValueError):
                continue
        if hooks:
            result.append(HookMatcherDefinition(matcher=matcher, hooks=hooks))
    return result


def _normalize_hook_config(value: Any) -> dict[str, list[HookMatcherDefinition]]:
    """解析事件映射或带 hooks 根节点的本地声明。"""
    if not isinstance(value, dict) or value.get("enabled", True) is False:
        return {}
    events = value.get("hooks", value)
    if not isinstance(events, dict):
        return {}
    result: dict[str, list[HookMatcherDefinition]] = {}
    for raw_event, hooks_value in events.items():
        if not isinstance(raw_event, str):
            continue
        matchers = _normalize_hooks_value(hooks_value)
        if matchers:
            result[raw_event] = matchers
    return result


def _local_hook_config_paths(root: Path) -> list[Path]:
    """返回一个配置根目录下的本地 Hook JSON 候选路径。

    只计算候选路径并读取现有文件，不创建 ``hooks`` 或配置根目录。
    """
    hooks_dir = root / "hooks"
    paths = [root / "hooks.json", hooks_dir / "hooks.json"]
    try:
        paths.extend(sorted(path for path in hooks_dir.glob("*.json") if path.name != "hooks.json"))
    except OSError as exc:
        logger.warning("Failed to scan Hook config directory %s: %s", hooks_dir, exc)
    return paths


def _load_local_hook_configs(cwd: str | Path | None) -> list[dict[str, list[HookMatcherDefinition]]]:
    """从用户配置根和目标项目根读取本地 Hook 声明，不创建目录。"""
    roots = [get_user_hooks_dir().parent]
    if cwd is not None:
        roots.append(get_project_hooks_dir(cwd).parent)

    configs: list[dict[str, list[HookMatcherDefinition]]] = []
    seen_paths: set[str] = set()
    for root in roots:
        for path in _local_hook_config_paths(root):
            try:
                key = os.path.normcase(str(path.resolve()))
            except OSError:
                key = os.path.normcase(str(path.absolute()))
            if key in seen_paths:
                continue
            try:
                is_file = path.is_file()
            except OSError as exc:
                logger.warning("Failed to inspect Hook config %s: %s", path, exc)
                continue
            if not is_file:
                continue
            seen_paths.add(key)
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Failed to load Hook config %s: %s", path, exc)
                continue
            parsed = _normalize_hook_config(raw)
            if parsed:
                configs.append(parsed)
    return configs


def get_hook_enabled_preferences(
    settings: Any, cwd: str | Path | None = None,
) -> tuple[dict[str, bool], dict[str, bool]]:
    """返回钩子事件启用映射（项目级, 用户级）。

    统一 ``enabled_hooks`` 语义：键为 HookEvent 事件名，``{"PreToolUse": false}``
    禁用该事件，"*" 为其余事件默认值；项目级覆盖用户级。
    """
    project_prefs: dict[str, bool] = {}
    if cwd is not None:
        from illusion.permissions.loader import load_project_permissions

        project_permissions = load_project_permissions(cwd)
        project_prefs = dict(project_permissions.enabled_hooks)
    return project_prefs, dict(getattr(settings, "enabled_hooks", None) or {})


def load_hook_registry(settings: Any, plugins: Any = None, cwd: str | Path | None = None) -> HookRegistry:
    """从设置、本地 JSON 声明和已启用插件加载钩子注册表。"""
    registry = HookRegistry()

    project_prefs, user_prefs = get_hook_enabled_preferences(settings, cwd)

    def event_allowed(event_value: str) -> bool:
        return resolve(event_value, project_prefs, user_prefs)

    settings_hooks = _normalize_hook_config(getattr(settings, "hooks", {}))
    for raw_event, matchers in settings_hooks.items():
        try:
            event = HookEvent(str(raw_event))
        except ValueError:
            continue
        if not event_allowed(event.value):
            continue
        for matcher_def in matchers:
            registry.register(event, matcher_def)

    for local_config in _load_local_hook_configs(cwd):
        for raw_event, matchers in local_config.items():
            try:
                event = HookEvent(str(raw_event))
            except ValueError:
                continue
            if not event_allowed(event.value):
                continue
            for matcher_def in matchers:
                registry.register(event, matcher_def)

    for plugin in plugins or []:
        if not getattr(plugin, "enabled", True):
            continue
        plugin_hooks = _normalize_hook_config(getattr(plugin, "hooks", {}))
        for raw_event, matchers in plugin_hooks.items():
            try:
                event = HookEvent(str(raw_event))
            except ValueError:
                continue
            if not event_allowed(event.value):
                continue
            for matcher_def in matchers:
                registry.register(event, matcher_def)

    return registry


def collect_hook_catalog(settings: Any, plugins: Any = None, cwd: str | Path | None = None) -> list[dict[str, Any]]:
    """收集全部钩子声明（含禁用项），供设置面板展示与启停状态回显。

    与 :func:`load_hook_registry` 的发现口径一致（settings.hooks → 用户级
    本地 JSON → 项目级本地 JSON → 已启用插件），但保留来源与内联禁用
    标记，并按统一 ``enabled_hooks`` 映射（项目级 + 用户级）回显事件级
    enabled 状态；``enabled`` 为事件级粒度（与会话钩子过滤粒度一致）。
    """
    project_prefs, user_prefs = get_hook_enabled_preferences(settings, cwd)

    def event_enabled(event_value: str) -> bool:
        return resolve(event_value, project_prefs, user_prefs)

    entries: list[dict[str, Any]] = []

    def collect(raw_value: Any, source: str, store_scope: str) -> None:
        if not isinstance(raw_value, dict) or raw_value.get("enabled", True) is False:
            return
        events = raw_value.get("hooks", raw_value)
        if not isinstance(events, dict):
            return
        for raw_event, matchers_value in events.items():
            if not isinstance(raw_event, str):
                continue
            try:
                HookEvent(raw_event)
            except ValueError:
                continue
            for item in matchers_value if isinstance(matchers_value, list) else []:
                if not isinstance(item, dict):
                    continue
                inline_enabled = item.get("enabled", True) is not False
                matcher = item.get("matcher") if isinstance(item.get("matcher"), str) else ""
                item_hooks = item.get("hooks")
                hooks = item_hooks if isinstance(item_hooks, list) else []
                for raw_hook in hooks:
                    if not isinstance(raw_hook, dict) or raw_hook.get("enabled", True) is False:
                        continue
                    detail = (
                        raw_hook.get("command")
                        or raw_hook.get("prompt")
                        or raw_hook.get("url")
                        or ""
                    )
                    entries.append({
                        "event": raw_event,
                        "matcher": matcher,
                        "type": str(raw_hook.get("type", "")),
                        "detail": str(detail),
                        "source": source,
                        # 存储作用域：项目级声明/项目级插件写项目文件，其余写用户 settings
                        "scope": store_scope,
                        # 事件级开关（用户级/项目级禁用）；内联 enabled:false
                        # 的条目单独标记，不参与事件级启停
                        "enabled": event_enabled(raw_event) and inline_enabled,
                        "inline_disabled": not inline_enabled,
                    })

    # settings.hooks（用户级）
    collect(getattr(settings, "hooks", {}), "user", "user")

    # 本地 JSON 声明：用户根 → user，项目根 → project
    roots: list[tuple[Path, str]] = [(get_user_hooks_dir().parent, "user")]
    if cwd is not None:
        roots.append((get_project_hooks_dir(cwd).parent, "project"))
    seen_paths: set[str] = set()
    for root, source in roots:
        for path in _local_hook_config_paths(root):
            try:
                key = os.path.normcase(str(path.resolve()))
            except OSError:
                key = os.path.normcase(str(path.absolute()))
            if key in seen_paths or not path.is_file():
                continue
            seen_paths.add(key)
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Failed to load Hook config %s: %s", path, exc)
                continue
            collect(raw, source, "project" if source == "project" else "user")

    # 已启用插件的 hooks 声明
    for plugin in plugins or []:
        if not getattr(plugin, "enabled", True):
            continue
        collect(
            getattr(plugin, "hooks", {}),
            "plugin",
            "project" if getattr(plugin, "scope", "user") == "project" else "user",
        )

    return entries
