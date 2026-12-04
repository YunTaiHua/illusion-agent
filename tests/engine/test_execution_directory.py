"""
执行目录事务测试模块
====================

使用临时 Git 仓库与真实工具链，验证目录切换时权限、提示词、工具注册表、
持久会话位置和工作树占用的一致性，不调用外部模型或操作实际工作区。

覆盖范围：
    - 环境准备失败时不提交部分状态，也不提前删除工作树
    - 同一轮进入、搜索、写入与退出使用正确的执行目录
    - 会话切换、恢复和关闭正确重建环境并释放占用
    - 退出期间被取消时先完成事务，旧实例重复关闭不影响新实例
"""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from illusion.config.settings import PermissionSettings
from illusion.engine.query import _execute_tool_call
from illusion.engine.query_engine import QueryEngine
from illusion.permissions import PermissionChecker, PermissionMode
from illusion.services.checkpoint_store import CheckpointStore
from illusion.swarm.worktree import WorktreeInfo, worktree_holder
from illusion.tools import create_default_tool_registry


def _engine(cwd: Path) -> QueryEngine:
    """用真实工具和权限检查器构造无外部 API 的引擎。"""
    checker = PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO))
    engine = QueryEngine(api_client=MagicMock(), tool_registry=create_default_tool_registry(cwd=str(cwd)),
                         permission_checker=checker, cwd=cwd, model="test", system_prompt="original")
    engine.attach_session(CheckpointStore(cwd.parent / "session", "session-a"))
    return engine


def _repo(path: Path) -> Path:
    """建立测试专用仓库；不操作真实工作区。"""
    import subprocess
    path.mkdir()
    def git(*args):
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    git("init")
    git("config", "user.name", "Tests")
    git("config", "user.email", "test@example.com")
    (path / "demo.txt").write_text("hello", encoding="utf-8")
    git("add", "demo.txt")
    git("commit", "-m", "init")
    return path


async def test_directory_environment_failure_does_not_partially_commit(tmp_path, monkeypatch):
    """提示词构建失败时原 cwd、权限、注册表、持久位置均保留。"""
    repo = _repo(tmp_path / "repo")
    engine = _engine(repo)
    context = engine._build_query_context()
    previous = (engine.cwd, engine.permission_checker, engine._tool_registry, engine.system_prompt)
    def broken(*args, **kwargs):
        raise ValueError("prompt build failed")
    monkeypatch.setattr("illusion.prompts.build_runtime_system_prompt", broken)
    result, _, _ = await _execute_tool_call(context, "enter_worktree", "enter", {"name": "feature"})
    assert result.is_error and "prompt build failed" in result.text_content
    assert (engine.cwd, engine.permission_checker, engine._tool_registry, engine.system_prompt) == previous
    assert context.cwd == repo and "worktree_session" not in context.tool_metadata
    assert not (engine.checkpoint_store.session_dir / "worktree.json").exists()
    assert worktree_holder(repo / ".illusion" / "worktrees" / "feature") is None


async def test_enter_search_exit_and_session_reset_use_real_directory(tmp_path):
    """真实工具链同一轮进入、查询、退出，切会话完整重建环境并释放占用。"""
    repo = _repo(tmp_path / "repo")
    engine = _engine(repo)
    context = engine._build_query_context()
    entered, _, _ = await _execute_tool_call(context, "enter_worktree", "enter", {"name": "null"})
    assert not entered.is_error, entered.text_content
    info = WorktreeInfo.from_dict(engine.tool_metadata["worktree_session"])
    assert engine.cwd == context.cwd == info.path
    assert str(info.path) in engine.system_prompt
    assert engine._tool_registry.get("agent")._cwd == str(info.path)
    for name, data in (("grep", {"pattern": "hello"}), ("glob", {"pattern": "*.txt"})):
        result, _, _ = await _execute_tool_call(context, name, name, data)
        assert not result.is_error and "demo.txt" in result.text_content
    written, _, _ = await _execute_tool_call(context, "write_file", "write", {"file_path": "result.txt", "content": "kept"})
    assert not written.is_error and (info.path / "result.txt").exists()
    kept, _, _ = await _execute_tool_call(context, "exit_worktree", "keep", {"action": "keep"})
    assert not kept.is_error and context.cwd == engine.cwd == repo
    assert "worktree_session" not in engine.tool_metadata and worktree_holder(info.path) is None
    await _execute_tool_call(context, "enter_worktree", "reenter", {"name": "null"})
    engine.attach_session(CheckpointStore(tmp_path / "new-session", "session-b"))
    assert engine.cwd == repo and worktree_holder(info.path) is None
    assert engine._tool_registry.get("agent")._cwd == str(repo)
    assert (info.path / "result.txt").read_text() == "kept"
    await engine.aclose()


async def test_worktree_restores_on_new_engine_and_close_releases_lease(tmp_path):
    """重启后恢复持久位置，关闭引擎只释放 lease 而不删除文件。"""
    repo = _repo(tmp_path / "repo")
    engine = _engine(repo)
    context = engine._build_query_context()
    await _execute_tool_call(context, "enter_worktree", "enter", {"name": "restore"})
    info = WorktreeInfo.from_dict(engine.tool_metadata["worktree_session"])
    await engine.aclose()
    assert worktree_holder(info.path) is None and info.path.exists()
    restored = _engine(repo)
    await restored.restore_worktree_directory()
    assert restored.cwd == info.path
    assert worktree_holder(info.path) == restored.session_id
    await engine.aclose()
    assert worktree_holder(info.path) == restored.session_id
    restored.full_reset()
    assert restored.cwd == repo and worktree_holder(info.path) is None
    assert "worktree_session" not in restored.tool_metadata
    await restored.aclose()


async def test_exit_cancellation_settles_directory_transaction(tmp_path, monkeypatch):
    """退出执行中被取消，等待事务收尾后保持引擎与查询目录一致。"""
    import asyncio
    from illusion.swarm.worktree import WorktreeManager
    repo = _repo(tmp_path / "repo")
    engine = _engine(repo)
    context = engine._build_query_context()
    await _execute_tool_call(context, "enter_worktree", "enter", {"name": "cancel-exit"})
    info = WorktreeInfo.from_dict(engine.tool_metadata["worktree_session"])
    started, proceed = asyncio.Event(), asyncio.Event()
    original = WorktreeManager.detach_worktree
    async def waiting(manager, *args):
        started.set()
        await proceed.wait()
        await original(manager, *args)
    monkeypatch.setattr(WorktreeManager, "detach_worktree", waiting)
    task = asyncio.create_task(_execute_tool_call(context, "exit_worktree", "exit", {"action": "keep"}))
    await started.wait()
    task.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.cwd == context.cwd == repo
    assert "worktree_session" not in engine.tool_metadata
    assert worktree_holder(info.path) is None and info.path.exists()
    await engine.aclose()


async def test_exit_action_is_not_run_when_environment_cannot_be_prepared(tmp_path, monkeypatch):
    """退出环境准备失败不能先删除工作树，再让当前执行目录失效。"""
    repo = _repo(tmp_path / "repo")
    engine = _engine(repo)
    context = engine._build_query_context()
    await _execute_tool_call(context, "enter_worktree", "enter", {"name": "clean"})
    info = WorktreeInfo.from_dict(engine.tool_metadata["worktree_session"])
    engine.permission_checker.reset_mode(PermissionMode.YOLO)
    def broken(*args, **kwargs):
        raise ValueError("cannot prepare exit")
    monkeypatch.setattr("illusion.prompts.build_runtime_system_prompt", broken)
    result, _, _ = await _execute_tool_call(context, "exit_worktree", "remove", {"action": "remove"})
    assert result.is_error and "cannot prepare exit" in result.text_content
    assert info.path.exists() and engine.cwd == context.cwd == info.path
    assert "worktree_session" in context.tool_metadata
    await engine.aclose()
