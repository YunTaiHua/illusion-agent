"""
项目级权限加载模块
================

本模块提供从项目目录加载权限配置的功能。

主要功能：
    - load_project_permissions: 加载项目级权限配置
    - filter_rules_by_permissions: 根据启用映射过滤 rules 文件列表
    - set_project_enabled_entry: 合并写一条项目级 enabled_* 声明

使用示例：
    >>> from illusion.permissions.loader import load_project_permissions, filter_rules_by_permissions
    >>> perms = load_project_permissions("/path/to/project")
    >>> filtered_rules = filter_rules_by_permissions(rule_files, perms)
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from illusion.config.enabled import WILDCARD, resolve
from illusion.config.paths import get_project_config_dir
from illusion.permissions.schemas import PROJECT_ENABLED_KEYS, ProjectPermissions
from illusion.utils.atomic_write import atomic_write_text, file_revision

logger = logging.getLogger(__name__)


def _permissions_document(
    path: Path, *, strict: bool = True
) -> tuple[dict[str, Any], ProjectPermissions]:
    """保留原始对象用于局部更新。只有文件确实不存在才等同空配置。"""
    try:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if path.is_symlink():  # 损坏的链接不能作为新文件覆盖
                raise
            raw = {}
        try:
            permissions = ProjectPermissions.model_validate(raw)
        except ValidationError as exc:
            # 单个（或多个）enabled_* 映射格式错误时，剔除这些键后其余开关
            # 仍生效（不因一个坏字段让整份项目策略退化为空策略）；
            # 严格模式（写路径）仍要求整份文件合法，拒绝在损坏策略上写入
            if strict or not isinstance(raw, dict):
                raise
            bad_keys = {
                str(error["loc"][0]) for error in exc.errors() if error.get("loc")
            } & set(PROJECT_ENABLED_KEYS)
            if not bad_keys:
                raise
            sanitized = {**raw, **{key: {} for key in bad_keys}}
            permissions = ProjectPermissions.model_validate(sanitized)
            logger.warning("Ignoring invalid %s in %s", ", ".join(sorted(bad_keys)), path)
        return raw, permissions
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read project permissions {path}: {exc}") from exc


def load_project_permissions(cwd: str | Path, *, strict: bool = False) -> ProjectPermissions:
    """只读加载项目权限。严格模式禁止将损坏或不可读的策略视为空策略。"""
    path = get_project_config_dir(cwd) / "permissions.json"
    try:
        return _permissions_document(path, strict=strict)[1]
    except ValueError as exc:
        if strict:
            raise
        logger.warning("%s", exc)
        return ProjectPermissions()


def _project_plugin_preference_path(cwd: str | Path) -> Path:
    """在真实工作区内写权限文件，保留已有链接及其指向的策略。"""
    try:
        workspace = Path(cwd).resolve(strict=True)
        config_dir = (workspace / ".illusion").resolve(strict=True)
        if not config_dir.is_relative_to(workspace):
            raise ValueError(f"Cannot write project permissions outside workspace {workspace}: {config_dir}")
        path = config_dir / "permissions.json"
        if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
            raise ValueError(f"Cannot replace linked project permissions: {path}")
        return path
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot locate project permissions for {cwd}: {exc}") from exc


def ensure_project_permissions_writable(cwd: str | Path) -> Path:
    """校验项目权限文件可安全写入（真实工作区内、非链接、非硬链接）。

    Raises:
        ValueError: 目标越界/为链接/不可定位（消息与写路径一致）
    """
    return _project_plugin_preference_path(cwd)


def _mutate_project_enabled(
    cwd: str | Path, key: str, name: str, enabled: bool | None
) -> None:
    """合并写/移除一条项目级 enabled_* 声明（enabled=None 表示移除）。

    保留其余权限和未知字段；写入前 revision 复核 + 原子替换。
    """
    from illusion.config.enabled import remove_entry, set_entry

    if key not in PROJECT_ENABLED_KEYS:
        raise ValueError(f"Unsupported enabled map key: {key}")
    path = _project_plugin_preference_path(cwd)
    try:
        # 单用户本地配置的读改写：写入前 revision 复核 + 原子替换即可，
        # 不再强制创建 .permissions.json.lock 旁路锁文件
        revision = file_revision(path)
        raw, _permissions = _permissions_document(path)
        # POSIX 上目录可写即可 replace，须额外尊重只读的目标文件。
        if path.exists() and (not path.stat().st_mode & 0o222 or not os.access(path, os.W_OK)):
            raise PermissionError("file is read-only")
        mapping = raw.setdefault(key, {})
        if not isinstance(mapping, dict):
            raise TypeError(f"Invalid {key} in {path}: expected an object")
        changed = (
            remove_entry(mapping, name) if enabled is None
            else set_entry(mapping, name, enabled)
        )
        if not changed:
            return
        content = json.dumps(raw, indent=2, ensure_ascii=False) + "\n"
        if _project_plugin_preference_path(cwd) != path or file_revision(path) != revision:
            raise ValueError(f"Project permissions changed during update: {path}. Refresh and retry.")
        atomic_write_text(path, content)
    except OSError as exc:
        raise ValueError(f"Cannot write project permissions {path}: {exc}") from exc


def remove_project_enabled_entry(cwd: str | Path, key: str, name: str) -> None:
    """移除项目级 enabled_* 中的一条声明（启用路径回到默认状态）。"""
    _mutate_project_enabled(cwd, key, name, None)


def set_project_enabled_entry(
    cwd: str | Path, key: str, name: str, enabled: bool
) -> None:
    """合并写一条项目级 ``enabled_*`` 声明，保留其余权限和未知字段。

    供设置面板的资源启停开关复用（键为 enabled_skills / enabled_rules /
    enabled_hooks / enabled_plugins / enabled_mcp_servers / enabled_agents）。
    同名键大小写不敏感复用原键名，避免同一资源出现两条声明。

    Args:
        cwd: 项目工作目录
        key: enabled_* 映射字段名
        name: 资源名（钩子为事件名）
        enabled: 启用状态

    Raises:
        ValueError: key 非法或权限文件读写失败
    """
    _mutate_project_enabled(cwd, key, name, enabled)


def filter_rules_by_permissions(
    rule_files: list[Path],
    project_permissions: ProjectPermissions,
) -> list[Path]:
    """根据权限配置过滤 rules 文件列表

    Args:
        rule_files: rules 文件路径列表
        project_permissions: 项目级权限配置对象

    Returns:
        list[Path]: 过滤后的 rules 文件路径列表
    """
    # enabled_rules 为统一启用映射：{"名称": false} 禁用，"*" 为其余默认
    return [
        f for f in rule_files
        if resolve(f.stem, project_permissions.enabled_rules)
    ]


def is_rules_disabled(project_permissions: ProjectPermissions) -> bool:
    """检查项目级是否整体关闭了 rules（enabled_rules 的 "*" 为 False）

    Args:
        project_permissions: 项目级权限配置对象

    Returns:
        bool: 是否全部关闭
    """
    return project_permissions.enabled_rules.get(WILDCARD) is False
