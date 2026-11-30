"""
配置根目录迁移模块
==================

把用户配置根目录整体迁移到新位置并更新配置根目录指针文件。

迁移语义（与 config/paths.py 的目录派生口径一致）：
    - 搬运当前配置根下的全部条目（settings.json、credentials.json、
      mcp.json、channels.json、workspaces.json、plugins/、skills/、
      agents/、hooks/、commands/、data/、logs/、channels/ 等）；
    - 指针文件常驻默认根目录（``~/.illusion/.config-root.json``），
      不参与搬运：迁移回默认根时它保留在原地，迁移完成后被清除；
    - 迁移到默认根（恢复默认）时迁移完成后删除指针文件。

安全约束：
    - ``ILLUSION_CONFIG_DIR`` 环境变量显式指定时拒绝迁移（环境变量
      是用户/启动器的显式意图，界面设置不得覆盖）；
    - 目标目录必须为空（指针文件除外），拒绝覆盖现有配置；
    - 拒绝在新旧根互为父子目录时迁移（把根迁进自己的子树会吞掉自身）；
    - ``settings.json`` 优先搬运且必须成功，否则整体放弃（不切换指针）；
    - 其余条目逐项搬运，失败项收集后如实上报，不中断整体迁移。

迁移完成后指针立即生效（``get_config_dir`` 按调用即时解析），当前
进程后续的配置读写落在新根；已启动的其他进程（CLI/桌面壳/渠道守护）
需重启后才会解析到新根。
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from illusion.config.paths import (
    clear_config_root_pointer,
    get_config_dir,
    get_config_dir_override,
    get_config_root_pointer_path,
    get_default_config_dir,
    write_config_root_pointer,
)

logger = logging.getLogger(__name__)

# 关键文件：搬运失败时整体放弃迁移（新根缺少 settings.json 等于丢配置）
_CRITICAL_ENTRIES = ("settings.json", "credentials.json")


class ConfigRootError(ValueError):
    """配置根目录迁移校验失败（Web 层转 400 返回给前端）。"""


def _normalize_dir(candidate: str) -> Path:
    """把用户输入规范化为绝对目录路径（支持 ~/ 前缀）。"""
    raw = (candidate or "").strip()
    if not raw:
        raise ConfigRootError("配置根目录不能为空")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ConfigRootError(f"配置根目录必须是绝对路径: {raw}")
    try:
        return path.resolve()
    except OSError as exc:
        raise ConfigRootError(f"配置根目录无法解析: {raw} ({exc})") from exc


def _is_relative_to(child: Path, parent: Path) -> bool:
    """判断 child 是否位于 parent 目录之内（含相等）。"""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def migrate_config_root(target_raw: str) -> dict[str, Any]:
    """把当前配置根整体迁移到新目录并切换指针文件。

    Args:
        target_raw: 用户输入的目标目录（绝对路径，支持 ~/ 前缀）

    Returns:
        dict[str, Any]: {"root": 新根路径, "previous_root": 旧根路径,
            "moved": 成功搬运的条目名, "failed": 失败条目 [{"name", "error"}],
            "restored_default": 是否恢复为默认根}

    Raises:
        ConfigRootError: 环境变量覆盖 / 目标非法 / 目标非空 / 目录嵌套等校验失败
    """
    if get_config_dir_override():
        raise ConfigRootError(
            "配置根目录当前由环境变量 ILLUSION_CONFIG_DIR 指定，无法在界面中修改"
        )

    target = _normalize_dir(target_raw)
    current = get_config_dir()
    default_root = get_default_config_dir()
    pointer_path = get_config_root_pointer_path()

    if target == current:
        # 目标与当前一致：无迁移必要，按成功返回现状（幂等）
        return {
            "root": str(current), "previous_root": str(current),
            "moved": [], "failed": [], "restored_default": current == default_root,
        }

    # 拒绝互为父子目录：把根迁进自己的子树（或反向）会让 shutil.move
    # 把目录搬进自身，产生不可恢复的嵌套损坏
    if _is_relative_to(target, current) or _is_relative_to(current, target):
        raise ConfigRootError("目标目录不能是当前配置根的子目录（或其父目录）")

    if target.exists() and not target.is_dir():
        raise ConfigRootError(f"目标路径已存在且不是目录: {target}")

    if not current.is_dir():
        # 当前根尚不存在（全新安装）：无内容可搬，直接切换指针
        if target == default_root:
            clear_config_root_pointer()
        else:
            write_config_root_pointer(target)
        return {
            "root": str(target), "previous_root": str(current),
            "moved": [], "failed": [], "restored_default": target == default_root,
        }

    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigRootError(f"目标目录无法创建: {target} ({exc})") from exc

    # 目标必须为空（指针文件常驻默认根，属基础设施，豁免检查）
    try:
        existing = [p for p in target.iterdir() if p != pointer_path]
    except OSError as exc:
        raise ConfigRootError(f"目标目录不可读: {target} ({exc})") from exc
    if existing:
        names = ", ".join(p.name for p in existing[:5])
        raise ConfigRootError(
            f"目标目录非空，拒绝迁移以避免覆盖现有配置: {names}"
            + (" …" if len(existing) > 5 else "")
        )

    restore_default = target == default_root
    moved: list[str] = []
    failed: list[dict[str, str]] = []
    entries = sorted(p for p in current.iterdir() if p != pointer_path)

    # 关键文件先行：settings.json / credentials.json 搬运失败时整体放弃，
    # 此时其余条目尚未移动，新旧根保持完整一致（无半迁移状态）
    pending: list[Path] = []
    for entry in entries:
        if entry.name in _CRITICAL_ENTRIES:
            dest = target / entry.name
            try:
                shutil.move(str(entry), str(dest))
                moved.append(entry.name)
            except OSError as exc:
                raise ConfigRootError(
                    f"关键文件 {entry.name} 搬运失败，迁移已放弃: {exc}"
                ) from exc
        else:
            pending.append(entry)

    # 其余条目逐项搬运：Windows 下被进程占用的文件（日志句柄等）可能
    # 失败，收集后如实上报，不阻塞指针切换
    for entry in pending:
        dest = target / entry.name
        try:
            shutil.move(str(entry), str(dest))
            moved.append(entry.name)
        except OSError as exc:
            failed.append({"name": entry.name, "error": str(exc)})
            logger.warning("配置根迁移条目失败: %s: %s", entry, exc)

    # 切换指针：恢复默认根时删除指针文件（解析顺序回退到默认根）
    if restore_default:
        clear_config_root_pointer()
    else:
        write_config_root_pointer(target)

    logger.info(
        "配置根目录已迁移: %s -> %s (moved=%d failed=%d restored_default=%s)",
        current, target, len(moved), len(failed), restore_default,
    )
    return {
        "root": str(target),
        "previous_root": str(current),
        "moved": moved,
        "failed": failed,
        "restored_default": restore_default,
    }
