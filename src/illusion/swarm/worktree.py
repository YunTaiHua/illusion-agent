"""
受管 Git 工作树
==============

为会话或子代理提供隔离的执行目录，并在结束时不误删有产出的改动。

核心约定：
    - 每个工作树有一份所有权记录（仓库、原始目录、分支、基准提交、所有者），
      记录放在工作树目录之外，不会把它弄脏
    - 结束执行时只回收“没有变更且 HEAD 未变”的工作树；其余一律保留，
      并把路径、分支与原因回报给调用方
    - 工作树只允许被当前所有者使用；重新进入需先释放占用并校验身份

主要组件：
    - WorktreeManager: 创建、校验、重新进入与安全回收工作树
    - WorktreeInfo: 工作树元数据（可序列化为所有权记录）

使用示例：
    >>> from illusion.swarm.worktree import WorktreeManager
    >>> manager = WorktreeManager()
    >>> info = await manager.create_worktree(repo, "fix-a", owner_id="session-1")
    >>> note = await manager.finish_worktree(info)  # 干净则回收，有产出则保留并说明原因
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from illusion.utils.atomic_write import atomic_write_text

_VALID_SEGMENT = re.compile(r"^[a-zA-Z0-9._-]+$")
_MAX_SLUG_LENGTH = 64

# 进程内活跃占用表：同一工作树不允许被两个会话同时使用。
# 只记录本进程内正在使用的工作树，进程退出即清空，不需要额外的持久化。
_ACTIVE_WORKTREES: dict[str, str] = {}


def _active_key(path: Path) -> str:
    """返回占用表的规范化键（解析为绝对路径，避免大小写/相对路径差异）。"""
    return str(path.resolve())


def mark_worktree_active(path: Path, owner_id: str) -> None:
    """标记工作树被某会话/代理占用。"""
    _ACTIVE_WORKTREES[_active_key(path)] = owner_id


def release_worktree(path: Path, owner_id: str) -> None:
    """释放占用；仅当占用者与被释放者一致时生效。"""
    key = _active_key(path)
    if _ACTIVE_WORKTREES.get(key) == owner_id:
        _ACTIVE_WORKTREES.pop(key, None)


def worktree_holder(path: Path) -> str | None:
    """返回当前占用该工作树的会话/代理标识。"""
    return _ACTIVE_WORKTREES.get(_active_key(path))


def inside_worktree(cwd: Path) -> bool:
    """判断目录是否位于受管工作树内，避免在其内部再嵌套创建工作树。"""
    parts = cwd.resolve().parts
    return any(
        parts[index] == ".illusion" and parts[index + 1] == "worktrees"
        for index in range(len(parts) - 1)
    )


def validate_worktree_slug(slug: str) -> str:
    """验证目录标识，拒绝绝对路径、空段和父目录穿越。"""
    if not slug:
        raise ValueError("Worktree slug must not be empty")
    if len(slug) > _MAX_SLUG_LENGTH:
        raise ValueError("Worktree slug must be 64 characters or fewer")
    if slug.startswith(("/", "\\")):
        raise ValueError("Worktree slug must not be an absolute path")
    if any(part in (".", "..") or not _VALID_SEGMENT.fullmatch(part) for part in slug.split("/")):
        raise ValueError("Worktree slug contains invalid characters or '.' / '..' segments")
    return slug


def _flatten_slug(slug: str) -> str:
    """把目录标识压平为单层目录名（'/' 替换为 '+'，避免嵌套目录）。"""
    return slug.replace("/", "+")


def _worktree_branch(slug: str) -> str:
    """按标识生成工作树分支名（与目录名保持一致，便于人工识别）。"""
    return f"worktree-{_flatten_slug(slug)}"


@dataclass(frozen=True)
class WorktreeInfo:
    """一棵受管工作树的元数据。

    属性：
        slug: 人类可读标识（目录名）
        path: 工作树目录绝对路径
        branch: 对应分支名
        original_path: 进入工作树前的执行目录（退出时精确恢复）
        created_at: 创建时间戳
        agent_id: 子代理标识（如有）
        base_commit: 创建时的 HEAD，用于判断是否产生新提交
        repo_path: 主仓库根目录
        owner_id: 当前所有者（会话或代理标识）
    """

    slug: str
    path: Path
    branch: str
    original_path: Path
    created_at: float
    agent_id: str | None = None
    base_commit: str = ""
    repo_path: Path | None = None
    owner_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为可直接落盘的所有权记录（路径转字符串）。"""
        data = asdict(self)
        for key in ("path", "original_path", "repo_path"):
            if data[key] is not None:
                data[key] = str(data[key])
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorktreeInfo:
        """从所有权记录还原元数据；字段缺失或标识非法时抛 ValueError。"""
        return cls(
            slug=validate_worktree_slug(str(data["slug"])),
            path=Path(data["path"]).resolve(),
            branch=str(data["branch"]),
            original_path=Path(data["original_path"]).resolve(),
            created_at=float(data["created_at"]),
            agent_id=data.get("agent_id"),
            base_commit=str(data["base_commit"]),
            repo_path=Path(data["repo_path"]).resolve(),
            owner_id=str(data["owner_id"]),
        )


async def _run_git(*args: str, cwd: Path) -> tuple[int, str, str]:
    """运行 git 子进程，返回 (返回码, 标准输出, 标准错误)。

    禁用交互式凭据提示，避免无人值守场景卡在终端输入；取消时终止子进程。
    """
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}, **kwargs,
    )
    try:
        stdout, stderr = await proc.communicate()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace").strip(), stderr.decode("utf-8", errors="replace").strip()


async def git_output(cwd: Path, *args: str) -> str:
    """运行 git 命令并返回标准输出；命令失败时抛 RuntimeError（带 stderr）。"""
    code, output, error = await _run_git(*args, cwd=cwd)
    if code:
        raise RuntimeError(error or f"git {' '.join(args)} failed")
    return output


class WorktreeManager:
    """受管工作树的管理器。

    工作树目录位于 ``base_dir``（默认 ``<仓库>/.illusion/worktrees``），
    所有权记录为同名 ``.json`` 文件。所有会改动磁盘的操作都先校验记录与
    git 注册关系，任何校验失败都按“保留”处理，不擅自删除。
    """

    def __init__(self, base_dir: Path | None = None) -> None:
        """创建管理器。

        Args:
            base_dir: 工作树根目录；None 表示在首次创建时按仓库路径推导。
        """
        self.base_dir = base_dir

    def _record_path(self, slug: str) -> Path:
        """返回该标识对应的所有权记录文件路径。"""
        if self.base_dir is None:
            raise ValueError("Worktree base directory is not set")
        return self.base_dir / f"{_flatten_slug(validate_worktree_slug(slug))}.json"

    def path_for(self, slug: str) -> Path:
        """返回工作树目录路径（不创建、不检查存在性）。"""
        if self.base_dir is None:
            raise ValueError("Worktree base directory is not set")
        return self.base_dir / _flatten_slug(validate_worktree_slug(slug))

    async def find_worktree(self, slug: str) -> WorktreeInfo | None:
        """按名称读取所有权记录；记录缺失或损坏时返回 None。"""
        try:
            return await self.get_worktree(slug)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def create_worktree(
        self, repo_path: Path, slug: str, branch: str | None = None,
        agent_id: str | None = None, *, owner_id: str = "",
    ) -> WorktreeInfo:
        """在仓库中新建工作树并写入所有权记录。

        Args:
            repo_path: 任意仓库内目录；向上解析出仓库根目录。
            slug: 工作树标识（同时作为目录名与分支名后缀）。
            branch: 自定义分支名；None 表示 ``worktree-<slug>``。
            agent_id: 子代理标识（如由子代理创建）。
            owner_id: 所有权所有者；缺省继承 agent_id。

        Returns:
            WorktreeInfo: 新建工作树的元数据。

        Raises:
            ValueError: 标识非法、同名目录或记录已存在、分支名不合法。
            RuntimeError: git 命令失败，或工作树已创建但记录写入失败。
        """
        validate_worktree_slug(slug)
        original = repo_path.resolve()
        root = Path(await git_output(original, "rev-parse", "--show-toplevel")).resolve()
        base_commit = await git_output(original, "rev-parse", "HEAD")
        self.base_dir = (self.base_dir or root / ".illusion" / "worktrees").resolve()
        await asyncio.to_thread(self.base_dir.mkdir, parents=True, exist_ok=True)
        path = self.base_dir / _flatten_slug(slug)
        record = self._record_path(slug)
        if path.exists() or record.exists():
            raise ValueError(f"Worktree already exists: {path}")
        branch_name = branch or _worktree_branch(slug)
        # 先校验分支名再创建：git 的失败信息不如这里明确，且避免留下半成品。
        await git_output(root, "check-ref-format", "--branch", branch_name)
        await git_output(root, "worktree", "add", "-b", branch_name, str(path), "HEAD")
        info = WorktreeInfo(slug, path, branch_name, original, time.time(), agent_id,
                            base_commit, root, owner_id or agent_id or "")
        # 元数据位于工作树之外，不会把刚创建的工作树变成脏目录。
        try:
            await asyncio.to_thread(atomic_write_text, record, json.dumps(info.to_dict()))
        except OSError:
            # 创建成功但记录失败时保留目录，不以破坏性回滚掩盖失败。
            raise RuntimeError(f"Worktree created at {path}, but ownership could not be recorded") from None
        mark_worktree_active(path, info.owner_id)
        return info

    async def attach_worktree(self, slug: str, owner_id: str) -> WorktreeInfo:
        """重新进入已保留的工作树，并把所有权移交给当前会话/代理。"""
        if not owner_id:
            raise ValueError("A session ID is required to enter a worktree")
        info = await self.get_worktree(slug)
        await self.verify(info)
        holder = worktree_holder(info.path)
        if holder is not None and holder != owner_id:
            raise ValueError(
                f"Worktree is in use by session {holder}; leave it there before entering again"
            )
        updated = replace(info, owner_id=owner_id)
        await asyncio.to_thread(
            atomic_write_text, self._record_path(slug), json.dumps(updated.to_dict())
        )
        mark_worktree_active(updated.path, owner_id)
        return updated

    async def detach_worktree(self, slug: str, owner_id: str) -> None:
        """离开时释放占用；工作树与所有权记录保持不变。"""
        info = await self.find_worktree(slug)
        if info is not None:
            release_worktree(info.path, owner_id)

    async def get_worktree(self, slug: str) -> WorktreeInfo:
        """读取并校验所有权记录。

        记录必须与预期路径一致、不能是符号链接，且不能指向仓库根目录或
        进入前的原始目录，否则视为记录被篡改。

        Raises:
            FileNotFoundError: 记录不存在。
            ValueError: 记录与预期路径不符，或指向非隔离目录。
        """
        path = self._record_path(slug)
        raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
        info = WorktreeInfo.from_dict(json.loads(raw))
        expected = (path.parent / _flatten_slug(slug)).resolve()
        if info.path != expected or info.path.is_symlink() or info.repo_path is None:
            raise ValueError("Worktree ownership record does not match its path")
        if info.path == info.repo_path or info.path == info.original_path:
            raise ValueError("Worktree path is not an isolated directory")
        return info

    async def verify(self, info: WorktreeInfo) -> None:
        """确认工作树仍存在、仍注册在同一仓库，且记录与分支一致。

        任一项不满足都抛 ValueError：调用方据此放弃删除或接管，改为保留目录。
        """
        recorded = await self.get_worktree(info.slug)
        if recorded != info:
            raise ValueError("Worktree ownership record changed")
        if not info.path.is_dir() or info.repo_path is None:
            raise ValueError("Managed worktree no longer exists")
        listing = await git_output(info.repo_path, "worktree", "list", "--porcelain", "-z")
        registered = any(
            part.startswith("worktree ") and Path(part[9:]).resolve() == info.path
            for part in listing.split("\0")
        )
        if not registered:
            raise ValueError("Directory is not a registered worktree of this repository")
        actual_branch = await git_output(info.path, "symbolic-ref", "--quiet", "--short", "HEAD")
        if actual_branch != info.branch:
            raise ValueError("Worktree branch changed; preserving the directory")

    async def retention_reason(self, info: WorktreeInfo) -> str | None:
        """判断工作树是否必须保留。

        Returns:
            str | None: 需要保留时返回原因（含变更清单或 HEAD 变化）；
            仅当没有未提交/未跟踪文件且 HEAD 未变时返回 None。
        """
        await self.verify(info)
        # 忽略规则内的构建产物不算产出：可重建，且会让干净工作树永远滞留。
        status = await git_output(info.path, "status", "--porcelain", "--untracked-files=normal")
        if status:
            return f"uncommitted or untracked files:\n{status[:1000]}"
        head = await git_output(info.path, "rev-parse", "HEAD")
        if head != info.base_commit:
            return "HEAD differs from the creation commit"
        return None

    async def remove_worktree(self, slug: str, *, discard_changes: bool = False, owner_id: str | None = None) -> bool:
        """删除工作树、对应分支与所有权记录。

        默认先做产出校验：有未提交/未跟踪文件或 HEAD 变化时拒绝删除。
        ``discard_changes=True`` 才会强制删除（用于调用方已获得用户明确授权）。

        Args:
            slug: 工作树标识。
            discard_changes: 是否丢弃改动与新增提交。
            owner_id: 期望的所有者；不匹配时拒绝操作。

        Returns:
            bool: 删除成功为 True。

        Raises:
            ValueError: 所有者不匹配、校验失败或存在需要保留的产出。
        """
        info = await self.get_worktree(slug)
        if owner_id is not None and info.owner_id != owner_id:
            raise ValueError("Worktree belongs to a different session or agent")
        await self.verify(info)
        if not discard_changes:
            reason = await self.retention_reason(info)
            if reason:
                raise ValueError(f"Worktree has retained work ({reason}). Use keep, or confirm discard_changes=true.")
        args = ["worktree", "remove"]
        if discard_changes:
            args.append("--force")
        await git_output(info.repo_path or info.original_path, *args, str(info.path))
        # 基准提交未变才使用安全分支删除；显式丢弃才允许删除新增提交。
        delete_flag = "-D" if discard_changes else "-d"
        await git_output(info.repo_path or info.original_path, "branch", delete_flag, info.branch)
        release_worktree(info.path, info.owner_id)
        await asyncio.to_thread(self._record_path(slug).unlink)
        return True

    async def finish_worktree(self, info: WorktreeInfo) -> str:
        """执行结束后回收无产出的目录；任何检查异常均保留并报告。"""
        try:
            reason = await self.retention_reason(info)
            if reason is None:
                await self.remove_worktree(info.slug, owner_id=info.owner_id)
                return ""
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            reason = f"could not verify safe cleanup: {exc}"
        # 执行体已结束，保留的工作树交还给用户，允许其他会话按名称重新进入。
        release_worktree(info.path, info.owner_id)
        return f"Worktree preserved at {info.path}\nBranch: {info.branch}\nReason: {reason}"

    async def list_worktrees(self) -> list[WorktreeInfo]:
        """列出当前记录目录下校验通过的工作树；损坏记录静默跳过。"""
        if self.base_dir is None or not self.base_dir.exists():
            return []
        paths = await asyncio.to_thread(lambda: list(self.base_dir.glob("*.json")) if self.base_dir else [])
        result = []
        for path in paths:
            try:
                info = await self.get_worktree(path.stem.replace("+", "/"))
                await self.verify(info)
                result.append(info)
            except (OSError, ValueError, RuntimeError, KeyError):
                continue
        return result


def session_worktree(metadata: dict[str, Any]) -> WorktreeInfo | None:
    """从工具元数据中取出当前会话正在使用的工作树（无则 None）。"""
    raw = metadata.get("worktree_session")
    return WorktreeInfo.from_dict(raw) if isinstance(raw, dict) else None
