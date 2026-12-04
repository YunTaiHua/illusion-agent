"""工作树生命周期：所有权、产出保留与安全回收。

覆盖六个行为边界：
- 进入/退出回到原始目录，退出后可重新进入
- 有未提交文件或新增提交时拒绝删除，显式丢弃才允许
- 所有权不匹配、占用中、无记录目录都不被接管或删除
- 执行结束只回收干净工作树，保留时回报路径、分支与原因
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from illusion.swarm.worktree import WorktreeInfo, WorktreeManager
from illusion.tools.base import ToolExecutionContext
from illusion.tools.enter_worktree_tool import EnterWorktreeTool, EnterWorktreeToolInput
from illusion.tools.exit_worktree_tool import ExitWorktreeTool, ExitWorktreeToolInput


def _git(cwd: Path, *args: str) -> str:
    """在指定目录运行 git 命令并返回标准输出（测试夹具）。"""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    """创建带初始提交的临时 git 仓库，并保留一个子目录用于验证退出位置。"""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "illusion@example.com")
    _git(repo, "config", "user.name", "Illusion Tests")
    (repo / "src" / "demo.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _context(cwd: Path, session_id: str = "sess-1") -> ToolExecutionContext:
    """构造带会话标识的工具执行上下文（工作树的所有权依赖该标识）。"""
    return ToolExecutionContext(cwd=cwd, metadata={"session_id": session_id})


async def _enter(cwd: Path, session_id: str = "sess-1", name: str = "feature") -> tuple[ToolExecutionContext, WorktreeInfo, Path]:
    """进入工作树并返回上下文、元数据与实际目录。"""
    context = _context(cwd, session_id)
    result = await EnterWorktreeTool().execute(EnterWorktreeToolInput(name=name), context)
    assert result.is_error is False, result.output
    info = WorktreeInfo.from_dict(context.metadata["worktree_session"])
    assert result.metadata["new_cwd"] == str(info.path)
    return context, info, Path(result.metadata["new_cwd"])


@pytest.mark.asyncio
async def test_enter_uses_git_branch_and_returns_exact_original_directory(tmp_path: Path):
    """进入工作树后退出应回到进入前的子目录，并保留分支与文件。"""
    repo = _repo(tmp_path)
    subdir = repo / "src"

    context, info, worktree_path = await _enter(subdir)

    assert worktree_path.is_dir()
    assert info.original_path == subdir
    assert info.owner_id == "sess-1"
    assert _git(repo, "branch", "--list", info.branch)
    assert _git(worktree_path, "rev-parse", "HEAD") == info.base_commit

    entered = info.to_dict()
    context.metadata["worktree_session"] = entered
    result = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="keep"), context)
    assert result.is_error is False, result.output
    # 回到进入前的子目录，而不是仓库根；保留分支和文件。
    assert result.metadata["new_cwd"] == str(subdir)
    assert worktree_path.is_dir()
    assert _git(repo, "branch", "--list", info.branch)
    assert "worktree_session" not in context.metadata


@pytest.mark.asyncio
async def test_exit_remove_cleans_untouched_worktree(tmp_path: Path):
    """未做任何改动时 remove 应删除目录与分支。"""
    repo = _repo(tmp_path)
    context, info, worktree_path = await _enter(repo)

    result = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="remove"), context)

    assert result.is_error is False, result.output
    assert not worktree_path.exists()
    assert not _git(repo, "branch", "--list", info.branch)


@pytest.mark.asyncio
async def test_exit_remove_refuses_untracked_work_and_keeps_it(tmp_path: Path):
    """存在未跟踪文件时拒绝 remove，产出与所有权状态都保留。"""
    repo = _repo(tmp_path)
    context, info, worktree_path = await _enter(repo)
    (worktree_path / "result.txt").write_text("keep me\n", encoding="utf-8")

    result = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="remove"), context)

    assert result.is_error is True
    assert "discard_changes" in result.output
    assert (worktree_path / "result.txt").read_text(encoding="utf-8") == "keep me\n"
    assert "worktree_session" in context.metadata


@pytest.mark.asyncio
async def test_exit_remove_refuses_new_commit_until_discard(tmp_path: Path):
    """新增提交需显式 discard_changes 才能随工作树一起删除。"""
    repo = _repo(tmp_path)
    context, info, worktree_path = await _enter(repo)
    (worktree_path / "demo.txt").write_text("changed\n", encoding="utf-8")
    _git(worktree_path, "add", "-A")
    _git(worktree_path, "commit", "-m", "agent work")

    refused = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="remove"), context)
    assert refused.is_error is True
    assert worktree_path.is_dir()
    assert _git(worktree_path, "log", "-1", "--format=%s") == "agent work"

    discarded = await ExitWorktreeTool().execute(
        ExitWorktreeToolInput(action="remove", discard_changes=True), context
    )
    assert discarded.is_error is False, discarded.output
    assert not worktree_path.exists()
    assert not _git(repo, "branch", "--list", info.branch)


@pytest.mark.asyncio
async def test_exit_is_noop_without_owned_session(tmp_path: Path):
    """无会话归属时不触碰手工创建的工作树；退出工具保持无副作用。"""
    repo = _repo(tmp_path)
    # 手工创建的工作树不属于本会话，工具不得删除。
    manual = tmp_path / "manual"
    _git(repo, "worktree", "add", "-b", "manual-branch", str(manual), "HEAD")

    result = await ExitWorktreeTool().execute(
        ExitWorktreeToolInput(action="remove"), ToolExecutionContext(cwd=manual, metadata={})
    )

    assert result.is_error is False
    assert "No active worktree session" in result.output
    assert manual.is_dir()
    assert _git(repo, "branch", "--list", "manual-branch")


@pytest.mark.asyncio
async def test_exit_refuses_worktree_owned_by_another_session(tmp_path: Path):
    """所有权不匹配时拒绝退出，避免跨会话删除他人工作树。"""
    repo = _repo(tmp_path)
    context, info, worktree_path = await _enter(repo, session_id="sess-1")
    context.metadata["session_id"] = "sess-2"

    result = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="remove"), context)

    assert result.is_error is True
    assert "another session" in result.output
    assert worktree_path.is_dir()


@pytest.mark.asyncio
async def test_active_worktree_cannot_be_taken_over_by_another_session(tmp_path: Path):
    """被占用的工作树不能被另一会话接管，所有权保持不变。"""
    repo = _repo(tmp_path)
    context, info, worktree_path = await _enter(repo, session_id="sess-1", name="busy")

    takeover = await EnterWorktreeTool().execute(
        EnterWorktreeToolInput(name="busy"), _context(repo, session_id="sess-2")
    )

    assert takeover.is_error is True
    assert "in use by session sess-1" in takeover.output
    assert worktree_path.is_dir()
    assert WorktreeInfo.from_dict(context.metadata["worktree_session"]).owner_id == "sess-1"


@pytest.mark.asyncio
async def test_reenter_preserved_worktree_keeps_changes_and_transfers_ownership(tmp_path: Path):
    """保留的工作树可按名重新进入：改动保留，所有权与操作权一并转移。"""
    repo = _repo(tmp_path)
    first, info, worktree_path = await _enter(repo, session_id="sess-1", name="resume-me")
    (worktree_path / "result.txt").write_text("agent output\n", encoding="utf-8")
    left = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="keep"), first)
    assert left.is_error is False, left.output

    # 另一个会话按名称重新进入：改动仍在，所有权转移到该会话。
    second = _context(repo, session_id="sess-2")
    reentered = await EnterWorktreeTool().execute(EnterWorktreeToolInput(name="resume-me"), second)

    assert reentered.is_error is False, reentered.output
    assert "Re-entered worktree" in reentered.output
    assert reentered.metadata["new_cwd"] == str(worktree_path)
    assert (worktree_path / "result.txt").read_text(encoding="utf-8") == "agent output\n"
    attached = WorktreeInfo.from_dict(second.metadata["worktree_session"])
    assert attached.owner_id == "sess-2"
    assert attached.branch == info.branch
    assert attached.base_commit == info.base_commit

    # 新所有者可以正常删除；旧会话已无状态可操作。
    removed = await ExitWorktreeTool().execute(
        ExitWorktreeToolInput(action="remove", discard_changes=True), second
    )
    assert removed.is_error is False, removed.output
    assert not worktree_path.exists()
    stale = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="remove"), first)
    assert "No active worktree session" in stale.output


@pytest.mark.asyncio
async def test_unmanaged_directory_is_never_adopted(tmp_path: Path):
    """同名目录没有所有权记录时绝不被接管，也不会创建分支。"""
    repo = _repo(tmp_path)
    manual = repo / ".illusion" / "worktrees" / "manual"
    manual.mkdir(parents=True)

    result = await EnterWorktreeTool().execute(
        EnterWorktreeToolInput(name="manual"), _context(repo)
    )

    assert result.is_error is True
    assert "not managed by this tool" in result.output
    assert manual.is_dir()
    assert not _git(repo, "branch", "--list", "worktree-manual")


@pytest.mark.asyncio
async def test_entering_while_inside_a_worktree_is_refused(tmp_path: Path):
    """执行目录已在工作树内时拒绝嵌套进入，避免工作树套工作树。"""
    repo = _repo(tmp_path)
    context, _info, worktree_path = await _enter(repo, name="nested-source")
    # 模拟会话状态丢失但执行目录仍在工作树内
    context.metadata.pop("worktree_session", None)

    result = await EnterWorktreeTool().execute(
        EnterWorktreeToolInput(name="nested-target"),
        ToolExecutionContext(cwd=worktree_path, metadata={"session_id": "sess-1"}),
    )

    assert result.is_error is True
    assert "Already inside a worktree" in result.output
    assert not (repo / ".illusion" / "worktrees" / "nested-target").exists()


@pytest.mark.asyncio
async def test_finish_worktree_removes_only_clean_worktree(tmp_path: Path):
    """执行结束只回收干净且无新增提交的工作树，有产出则保留并说明原因。"""
    repo = _repo(tmp_path)
    manager = WorktreeManager()

    clean = await manager.create_worktree(repo, "clean", agent_id="a", owner_id="agent:a")
    dirty = await manager.create_worktree(repo, "dirty", agent_id="b", owner_id="agent:b")
    (dirty.path / "note.txt").write_text("mine\n", encoding="utf-8")

    assert await manager.finish_worktree(clean) == ""
    assert not clean.path.exists()
    note = await manager.finish_worktree(dirty)
    assert "Worktree preserved at" in note
    assert "uncommitted or untracked files" in note
    assert (dirty.path / "note.txt").exists()


@pytest.mark.asyncio
async def test_session_id_is_required_before_creating_worktree(tmp_path: Path):
    """没有会话标识时拒绝创建工作树：所有权必须可追溯到具体会话。"""
    repo = _repo(tmp_path)

    result = await EnterWorktreeTool().execute(
        EnterWorktreeToolInput(name="needs-owner"), ToolExecutionContext(cwd=repo, metadata={})
    )

    assert result.is_error is True
    assert "session ID" in result.output
    assert not (repo / ".illusion" / "worktrees" / "needs-owner").exists()


@pytest.mark.parametrize("same_owner", [False, True])
async def test_concurrent_reentry_has_exactly_one_owner(tmp_path, same_owner):
    """并发检查与占用登记不可分离：两个会话只能一个成功。"""
    import asyncio
    from illusion.swarm.worktree import worktree_holder, release_worktree

    repo = _repo(tmp_path)
    manager = WorktreeManager()
    info = await manager.create_worktree(repo, "race", owner_id="old")
    await manager.detach_worktree(info.slug, "old")
    results = await asyncio.gather(
        manager.attach_worktree("race", "a"), manager.attach_worktree("race", "a" if same_owner else "b"),
        return_exceptions=True,
    )
    successes = [value for value in results if isinstance(value, WorktreeInfo)]
    assert len(successes) == 1
    assert worktree_holder(info.path) == successes[0].owner_id
    release_worktree(info.path, "old")
    assert worktree_holder(info.path) == successes[0].owner_id
    release_worktree(info.path, successes[0].owner_id)


async def test_reentry_returns_to_current_entering_directory(tmp_path):
    """重入时记录本次进入前的目录，不沿用上一所有者的 original_path。"""
    repo = _repo(tmp_path)
    first, info, _ = await _enter(repo / "src", name="null")
    await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="keep"), first)
    second = _context(repo, "second")
    result = await EnterWorktreeTool().execute(EnterWorktreeToolInput(name="null"), second)
    assert not result.is_error
    new_info = WorktreeInfo.from_dict(second.metadata["worktree_session"])
    assert new_info.original_path == repo
    assert new_info.branch == info.branch and new_info.base_commit == info.base_commit
    exit_result = await ExitWorktreeTool().execute(ExitWorktreeToolInput(action="keep"), second)
    assert exit_result.metadata["new_cwd"] == str(repo)


def test_destructive_worktree_flags_require_json_boolean():
    """字符串 true 或整数不能隐式开启丢弃改动。"""
    from pydantic import ValidationError

    for value in ("true", "false", 1, "null", None):
        with pytest.raises(ValidationError):
            ExitWorktreeToolInput.model_validate({"action": "remove", "discard_changes": value})


async def test_worktree_lease_is_cross_process_and_released_on_exit(tmp_path):
    """OS 锁覆盖跨进程占用，持锁进程退出后不依赖超时或 PID 猜测释放。"""
    import asyncio
    import sys
    from illusion.swarm.worktree import release_worktree

    repo = _repo(tmp_path)
    manager = WorktreeManager()
    info = await manager.create_worktree(repo, "cross-process", owner_id="parent")
    code = (
        "import asyncio,sys;from pathlib import Path;"
        "from illusion.swarm.worktree import WorktreeManager;"
        "asyncio.run(WorktreeManager(Path(sys.argv[1])).attach_worktree('cross-process','child'))"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, str(info.path.parent),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate()
    assert process.returncode != 0 and b"in use" in error
    release_worktree(info.path, "parent")
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, str(info.path.parent),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate()
    assert process.returncode == 0, error.decode()
    reacquired = await manager.attach_worktree(info.slug, "after-child")
    assert reacquired.owner_id == "after-child"
    release_worktree(info.path, "after-child")


async def test_stale_owner_cannot_remove_retaken_worktree(tmp_path):
    """旧任务收尾不得删除已转移到另一会话的工作树。"""
    from illusion.swarm.worktree import release_worktree
    repo = _repo(tmp_path)
    manager = WorktreeManager()
    info = await manager.create_worktree(repo, "handoff", owner_id="old")
    release_worktree(info.path, "old")
    latest = await manager.attach_worktree(info.slug, "new")
    release_worktree(latest.path, "new")
    with pytest.raises(ValueError, match="different session"):
        await manager.remove_worktree(info.slug, owner_id="old")
    assert latest.path.exists()
    assert "Worktree preserved" in await manager.finish_worktree(info)
    assert latest.path.exists()


async def test_cancelling_attach_releases_lease_and_preserves_directory(tmp_path, monkeypatch):
    """接管校验中被取消必须释放占用，原有产出不被删除。"""
    import asyncio
    from illusion.swarm.worktree import release_worktree, worktree_holder
    repo = _repo(tmp_path)
    manager = WorktreeManager()
    info = await manager.create_worktree(repo, "cancel-attach", owner_id="old")
    release_worktree(info.path, "old")
    started = asyncio.Event()
    async def waiting(_):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(manager, "verify", waiting)
    task = asyncio.create_task(manager.attach_worktree(info.slug, "new"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert worktree_holder(info.path) is None and info.path.exists()
