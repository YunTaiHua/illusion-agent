"""右栏扩展功能单元测试模块

覆盖 ws_web_api 中新增的纯函数辅助：
- 文件树过滤/路径边界校验/目录列举（_tree_entry_visible/_resolve_within_root/_list_dir_entries）
- Git porcelain/numstat 解析与状态快照（_parse_git_porcelain/_parse_git_numstat/_git_status_snapshot）
- 单文件 diff（_git_file_diff）
- 文件预览载荷（_read_file_payload）
- 资源快照中的 agents 收集（_collect_resources）
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from illusion.config.settings import load_settings, save_settings
from illusion.services.module_toggle import (
    set_agent_enabled,
    set_hook_event_enabled,
    set_mcp_server_enabled,
)
from illusion.ui.web.ws_web_api import (
    _build_task_output_payload,
    _collect_agent_tasks,
    _collect_background_shell_commands,
    _collect_resources,
    _git_file_diff,
    _git_status_snapshot,
    _list_dir_entries,
    _parse_git_numstat,
    _parse_git_porcelain,
    _read_file_payload,
    _read_task_log_tail,
    _resolve_within_root,
    _tree_entry_visible,
)

# ---------------------------------------------------------------------------
# 文件树
# ---------------------------------------------------------------------------


class TestTreeEntryVisible:
    """_tree_entry_visible 过滤规则测试"""

    def test_ignored_names_hidden(self):
        """忽略名单（node_modules/.git 等）一律隐藏"""
        assert _tree_entry_visible("node_modules", True) is False
        assert _tree_entry_visible(".git", True) is False
        assert _tree_entry_visible("__pycache__", True) is False
        assert _tree_entry_visible("dist", False) is False

    def test_dotfiles_hidden_except_allowlist_dirs(self):
        """点文件默认隐藏；白名单目录（.github 等）可见"""
        assert _tree_entry_visible(".env", False) is False
        assert _tree_entry_visible(".github", True) is True
        assert _tree_entry_visible(".vscode", True) is True
        assert _tree_entry_visible(".hiddendir", True) is False

    def test_normal_entries_visible(self):
        """普通文件/目录可见"""
        assert _tree_entry_visible("src", True) is True
        assert _tree_entry_visible("main.py", False) is True


class TestResolveWithinRoot:
    """_resolve_within_root 路径边界校验测试"""

    def test_root_and_subpath(self, tmp_path: Path):
        """空 rel 返回根；子路径正常解析"""
        assert _resolve_within_root(str(tmp_path), "") == tmp_path.resolve()
        target = _resolve_within_root(str(tmp_path), "src/app/main.py")
        assert target == (tmp_path / "src" / "app" / "main.py").resolve()

    def test_traversal_rejected(self, tmp_path: Path):
        """../ 逃逸工作区返回 None"""
        assert _resolve_within_root(str(tmp_path), "../outside.txt") is None
        assert _resolve_within_root(str(tmp_path), "src/../../..") is None

    def test_absolute_path_rejected(self, tmp_path: Path):
        """绝对路径不落在 root 下时返回 None"""
        outside = tmp_path.parent / "outside-root"
        assert _resolve_within_root(str(tmp_path), str(outside)) is None

    def test_backslash_normalized(self, tmp_path: Path):
        """反斜杠分隔的相对路径在 Windows 上按分隔符归一化（POSIX 中 \\ 是合法文件名字符）"""
        target = _resolve_within_root(str(tmp_path), "src\\app")
        if os.name == "nt":
            assert target == (tmp_path / "src" / "app").resolve()
        else:
            assert target == (tmp_path / "src\\app").resolve()


class TestListDirEntries:
    """_list_dir_entries 目录列举测试"""

    def test_filter_and_sort(self, tmp_path: Path):
        """过滤隐藏项；目录优先、名称不区分大小写排序；path 为相对路径"""
        (tmp_path / "zebra.py").write_text("z")
        (tmp_path / "Apple.tsx").write_text("a")
        (tmp_path / "src").mkdir()
        (tmp_path / "node_modules").mkdir()
        (tmp_path / ".env").write_text("x")
        entries, truncated = _list_dir_entries(tmp_path, str(tmp_path))
        names = [e["name"] for e in entries]
        assert names == ["src", "Apple.tsx", "zebra.py"]
        assert truncated is False
        assert entries[0]["kind"] == "dir"
        assert entries[1]["kind"] == "file"
        assert entries[1]["size"] == 1

    def test_missing_dir_returns_empty(self, tmp_path: Path):
        """目录不存在时返回空列表而非抛异常"""
        entries, truncated = _list_dir_entries(tmp_path / "nope", str(tmp_path))
        assert entries == []
        assert truncated is False


# ---------------------------------------------------------------------------
# Git 解析
# ---------------------------------------------------------------------------


class TestParseGitPorcelain:
    """_parse_git_porcelain 解析测试"""

    def test_plain_modified(self):
        """普通修改条目：XY + 空格 + 路径"""
        raw = " M src/app.py\0"
        files = _parse_git_porcelain(raw)
        assert len(files) == 1
        assert files[0]["path"] == "src/app.py"
        assert files[0]["status"] == "modified"
        assert files[0]["staged"] is False

    def test_staged_added(self):
        """暂存新增：X=A 视为 staged"""
        files = _parse_git_porcelain("A  new_file.py\0")
        assert files[0]["status"] == "added"
        assert files[0]["staged"] is True

    def test_untracked(self):
        """未跟踪条目：?? 前缀"""
        files = _parse_git_porcelain("?? untracked dir/file.txt\0")
        assert files[0]["status"] == "untracked"
        assert files[0]["staged"] is False

    def test_rename_followed_by_orig(self):
        """重命名条目后跟原始路径记录（-z 格式）"""
        raw = "R  renamed.py\0original.py\0"
        files = _parse_git_porcelain(raw)
        assert len(files) == 1
        assert files[0]["path"] == "renamed.py"
        assert files[0]["orig_path"] == "original.py"
        assert files[0]["status"] == "renamed"

    def test_path_with_spaces(self):
        """-z 模式路径含空格不转义，原样解析"""
        files = _parse_git_porcelain("M  my file with spaces.py\0")
        assert files[0]["path"] == "my file with spaces.py"


class TestParseGitNumstat:
    """_parse_git_numstat 解析测试"""

    def test_normal_and_binary(self):
        """普通条目解析为整数；二进制（-）解析为 None"""
        raw = "12\t3\tsrc/app.py\0-\t-\tlogo.png\0"
        stats = _parse_git_numstat(raw)
        assert stats["src/app.py"] == (12, 3)
        assert stats["logo.png"] == (None, None)

    def test_garbage_skipped(self):
        """无制表符结构的字段（如重命名附带的原始路径）跳过"""
        stats = _parse_git_numstat("1\t1\ta.py\0original.py\0")
        assert stats["a.py"] == (1, 1)
        assert "original.py" not in stats


class TestGitStatusSnapshot:
    """_git_status_snapshot 集成测试（真实临时仓库）"""

    def test_non_repo(self, tmp_path: Path):
        """非 Git 目录返回 is_repo=False"""
        assert _git_status_snapshot(str(tmp_path)) == {"is_repo": False}

    def test_real_repo(self, tmp_path: Path):
        """真实仓库：分支/变更/统计（git 不可用时跳过）"""
        try:
            subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            import pytest

            pytest.skip("git 不可用")
        (tmp_path / "base.txt").write_text("line\n")
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True, timeout=10)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init"],
            cwd=tmp_path, check=True, capture_output=True, timeout=10,
        )
        # 工作区修改 + 新增未跟踪文件
        (tmp_path / "base.txt").write_text("line\nline2\nline3\n")
        (tmp_path / "new.txt").write_text("x")

        snap = _git_status_snapshot(str(tmp_path))
        assert snap["is_repo"] is True
        assert snap["branch"] in ("master", "main")
        by_path = {f["path"]: f for f in snap["files"]}
        assert by_path["base.txt"]["status"] == "modified"
        assert by_path["base.txt"]["insertions"] == 2
        assert by_path["base.txt"]["deletions"] == 0
        assert by_path["new.txt"]["status"] == "untracked"


# ---------------------------------------------------------------------------
# 单文件 diff
# ---------------------------------------------------------------------------


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """构造带一次提交的临时 Git 仓库（git 不可用时跳过）"""
    try:
        subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, timeout=10)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True, capture_output=True, timeout=10)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git 不可用")
    (tmp_path / "base.txt").write_text("line1\nline2\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True, timeout=10)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, timeout=10)
    return tmp_path


class TestGitFileDiff:
    """_git_file_diff 单文件 diff 测试"""

    def test_modified_tracked(self, git_repo: Path):
        """跟踪文件修改：diff 含删除旧行与新增新行"""
        (git_repo / "base.txt").write_text("line1\nline2-changed\n", encoding="utf-8", newline="\n")
        payload = _git_file_diff(str(git_repo), "base.txt")
        assert payload["kind"] == "diff"
        assert "-line2" in payload["content"]
        assert "+line2-changed" in payload["content"]

    def test_untracked_synthesized(self, git_repo: Path):
        """未跟踪文件：--no-index 合成全新增 diff，头部规整为 a/dev/null"""
        (git_repo / "new.txt").write_text("hello\n", encoding="utf-8", newline="\n")
        payload = _git_file_diff(str(git_repo), "new.txt")
        assert payload["kind"] == "diff"
        assert "+hello" in payload["content"]
        assert f"a/{_devnull_name()}" not in payload["content"]

    def test_deleted_file_diff(self, git_repo: Path):
        """已删除文件：diff 仍可获取（文件不存在不阻塞）"""
        (git_repo / "base.txt").unlink()
        payload = _git_file_diff(str(git_repo), "base.txt")
        assert payload["kind"] == "diff"
        assert "-line1" in payload["content"]

    def test_clean_file_empty_diff(self, git_repo: Path):
        """无变更的提交文件：成功但 diff 为空（前端显示暂无变更）"""
        payload = _git_file_diff(str(git_repo), "base.txt")
        assert payload["kind"] == "diff"
        assert payload["content"] == ""

    def test_non_repo_error(self, tmp_path: Path):
        """非 Git 仓库：返回 error 载荷而非抛异常"""
        payload = _git_file_diff(str(tmp_path), "x.txt")
        assert payload["kind"] == "diff"
        assert "error" in payload


def _devnull_name() -> str:
    import os

    return os.devnull


# ---------------------------------------------------------------------------
# 智能体与任务（复用 /agent 双数据源）
# ---------------------------------------------------------------------------


class TestCollectAgentTasks:
    """_collect_agent_tasks 测试（前台 agent + 后台 task-notification）"""

    @staticmethod
    def _messages(blocks_by_role: list[tuple[str, list]]) -> list:
        """构造 ConversationMessage 列表：[(role, [blocks]), ...]"""
        from illusion.engine.messages import ConversationMessage

        return [ConversationMessage(role=role, content=blocks) for role, blocks in blocks_by_role]

    def test_front_agent_result(self):
        """前台 agent：ToolUse + 对应 tool_result → type=agent，取 description 标题"""
        from illusion.engine.messages import ToolResultBlock, ToolUseBlock

        messages = self._messages([
            ("assistant", [ToolUseBlock(id="toolu_1", name="agent", input={"description": "调研配置加载"})]),
            ("user", [ToolResultBlock(tool_use_id="toolu_1", content="调研完成：共 3 处加载点")]),
        ])
        items = _collect_agent_tasks(messages)
        assert len(items) == 1
        assert items[0]["id"] == "toolu_1"
        assert items[0]["type"] == "agent"
        assert items[0]["title"] == "调研配置加载"
        assert items[0]["status"] == "completed"
        assert "调研完成" in items[0]["summary"]

    def test_interrupted_front_and_background_are_distinct_executions(self):
        from illusion.engine.messages import TextBlock, ToolResultBlock, ToolUseBlock

        notification = (
            "<task-notification><task-id>a12345678</task-id><status>killed</status>"
            "<summary>review</summary><termination-reason>user_stop</termination-reason>"
            "<result>Stopped by the user</result></task-notification>"
        )
        messages = self._messages([
            ("assistant", [ToolUseBlock(id="front", name="agent", input={"description": "review"})]),
            ("user", [ToolResultBlock(tool_use_id="front", content="Tool agent interrupted", is_error=True)]),
            ("user", [TextBlock(text=notification), TextBlock(text=notification)]),
        ])
        items = {item["id"]: item for item in _collect_agent_tasks(messages)}
        assert len(items) == 2
        assert items["front"]["execution"] == "background"
        assert items["front"]["status"] == "interrupted"
        assert items["a12345678"]["termination_reason"] == "user_stop"

    def test_agent_launch_receipt_creates_running_item(self):
        """agent 启动回执立即生成后台运行中条目，后续通知按 task-id 归并。"""
        from illusion.engine.messages import ToolResultBlock, ToolUseBlock

        messages = self._messages([
            ("assistant", [ToolUseBlock(id="toolu_2", name="agent", input={"description": "后台任务"})]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_2",
                content="Agent 'x' (agent_id=a12345678) launched in background (task_id=a12345678).",
            )]),
        ])
        items = _collect_agent_tasks(messages)
        assert len(items) == 1
        assert items[0]["id"] == "a12345678"
        assert items[0]["tool_use_id"] == "toolu_2"
        assert items[0]["execution"] == "background"
        assert items[0]["status"] == "running"

    def test_task_notification_types(self):
        """后台通知：agent 前缀 → 智能体；bash → 任务；最近的在最前"""
        from illusion.engine.messages import TextBlock

        def notification(task_id: str, name: str, status: str = "completed") -> str:
            return (
                f"<task-notification>\n<task-id>{task_id}</task-id>\n"
                f"<status>{status}</status>\n<summary>做点事 {task_id}</summary>\n"
                f"<task-name>{name}</task-name>\n<result>done</result>\n</task-notification>"
            )

        messages = self._messages([
            ("user", [TextBlock(text=notification("agent-111", "agent", "completed"))]),
            ("user", [TextBlock(text=notification("bash-222", "bash", "failed"))]),
        ])
        items = _collect_agent_tasks(messages)
        assert len(items) == 2
        # 倒排：最近（bash-222）在最前
        assert items[0]["id"] == "bash-222"
        assert items[0]["type"] == "task"
        assert items[0]["status"] == "failed"
        assert items[1]["id"] == "agent-111"
        assert items[1]["type"] == "agent"

    def test_task_notification_prefix_is_authoritative(self):
        """分类按 task_id 前缀判断（a/r/t=智能体，b=任务），不受名称含 'agent' 干扰。

        真实 id 格式来自 tasks/manager._task_id：a{8hex} / b{8hex}。
        旧实现按 "agent" 子串匹配：含 agent 字样的 bash 命令被误判为
        智能体、类型段不含 agent 的后台智能体被误判为任务——均已修正。
        """
        from illusion.engine.messages import TextBlock

        def notification(task_id: str, name: str) -> str:
            return (
                f"<task-notification>\n<task-id>{task_id}</task-id>\n"
                f"<status>completed</status>\n<summary>s {task_id}</summary>\n"
                f"<task-name>{name}</task-name>\n<result>done</result>\n</task-notification>"
            )

        messages = self._messages([
            # 后台 bash 任务：命令文本恰含 "agent"（如 grep agent src/）→ 仍是任务
            ("user", [TextBlock(text=notification("b3k9x2qf", "grep -rn agent src/ · ·"))]),
            # 后台智能体：类型段为 PascalCase，不含 "agent" 字样 → 是智能体
            ("user", [TextBlock(text=notification("ar7m1z0p", "调研配置 · GeneralPurpose"))]),
            # 团队队友（t 前缀）→ 智能体；远程代理（r 前缀）→ 智能体
            ("user", [TextBlock(text=notification("t0a1b2c3d", "队友任务"))]),
            ("user", [TextBlock(text=notification("rdeadbeef", "远程调研"))]),
        ])
        by_id = {item["id"]: item["type"] for item in _collect_agent_tasks(messages)}
        assert by_id == {
            "b3k9x2qf": "task",
            "ar7m1z0p": "agent",
            "t0a1b2c3d": "agent",
            "rdeadbeef": "agent",
        }

    def test_legacy_task_name_type_normalized(self):
        """历史通知的类型段为原始 subagent_type 时展示前规范化为 PascalCase。

        生成端（agent_tool）已统一驼峰；此处保证旧会话数据在右栏与
        /agent 列表显示一致。已是 PascalCase 的输入幂等不变形。
        """
        from illusion.engine.messages import TextBlock

        def notification(task_id: str, name: str) -> str:
            return (
                f"<task-notification>\n<task-id>{task_id}</task-id>\n"
                f"<status>completed</status>\n<summary>s {task_id}</summary>\n"
                f"<task-name>{name}</task-name>\n<result>done</result>\n</task-notification>"
            )

        messages = self._messages([
            # 旧格式：类型段未转换
            ("user", [TextBlock(text=notification("a00000001", "研究代码 · general-purpose"))]),
            ("user", [TextBlock(text=notification("a00000002", "检查环境 · explore"))]),
            # 新格式：已驼峰，幂等保持
            ("user", [TextBlock(text=notification("a00000003", "写文档 · GeneralPurpose"))]),
        ])
        titles = {item["id"]: item["title"] for item in _collect_agent_tasks(messages)}
        assert titles == {
            "a00000001": "研究代码 · GeneralPurpose",
            "a00000002": "检查环境 · Explore",
            "a00000003": "写文档 · GeneralPurpose",
        }

    @pytest.mark.asyncio
    async def test_web_stop_uses_real_task_state_and_preserves_other_tasks(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from illusion.engine.background import BackgroundWorkTracker
        from illusion.tasks.manager import get_task_manager
        from illusion.ui.protocol import FrontendRequest
        from illusion.ui.runtime import _on_task_complete
        from illusion.ui.web.ws_web_api import WebApiDispatcher

        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        manager = get_task_manager()
        tracker = BackgroundWorkTracker()
        first = manager.register_in_process_agent_task(description="review", cwd=tmp_path)
        second = manager.register_in_process_agent_task(description="other", cwd=tmp_path)
        for task in (first, second):
            task.metadata["owner_session_id"] = "s1"
            tracker.register(task.id)
        first.metadata["source_tool_use_id"] = "same-call"
        from illusion.engine.messages import ToolResultBlock, ToolUseBlock
        messages = self._messages([
            ("assistant", [ToolUseBlock(id="same-call", name="agent", input={"description": "review"})]),
            ("user", [ToolResultBlock(tool_use_id="same-call", content="Tool agent interrupted", is_error=True)]),
        ])
        session = SimpleNamespace(engine=SimpleNamespace(messages=messages, _background_tracker=tracker))
        host = SimpleNamespace(_bundle=object(), _active_session_id="s1", _sessions={"s1": session}, _emit=AsyncMock())
        manager.on_task_complete = lambda task_id, task: _on_task_complete(task_id, task, tracker)
        dispatcher = WebApiDispatcher(host)
        await dispatcher.handle_web_stop_task(FrontendRequest(type="web_stop_task", session_id="s1", task_id=first.id))
        events = [call.args[0] for call in host._emit.call_args_list]
        stopped = next(event for event in events if event.type == "web_task_stopped")
        assert stopped.success is True
        assert first.status == "killed"
        assert first.termination_reason == "user_stop"
        assert second.status == "running"
        tasks = next(event.web_agent_tasks for event in events if event.type == "web_agent_tasks")
        assert {task["id"] for task in tasks} == {first.id, second.id}
        assert not tracker.has_completions()

    def test_empty(self):
        """空会话返回空列表"""
        assert _collect_agent_tasks([]) == []


# ---------------------------------------------------------------------------
# 文件预览
# ---------------------------------------------------------------------------


class TestReadFilePayload:
    """_read_file_payload 预览载荷测试"""

    def test_text_file(self, tmp_path: Path):
        """文本文件返回内容与大小"""
        target = tmp_path / "a.txt"
        target.write_text("hello\nworld", encoding="utf-8", newline="\n")
        payload = _read_file_payload(target, "a.txt")
        assert payload["binary"] is False
        assert payload["content"] == "hello\nworld"
        assert payload["size"] == 11
        assert payload["truncated"] is False

    def test_binary_file(self, tmp_path: Path):
        """前 8KB 含 NUL 判定二进制，不返回内容"""
        target = tmp_path / "b.bin"
        target.write_bytes(b"ab\x00cd")
        payload = _read_file_payload(target, "b.bin")
        assert payload["binary"] is True
        assert payload["content"] == ""

    def test_truncation_by_lines(self, tmp_path: Path):
        """超过行数上限截断并标记"""
        target = tmp_path / "big.txt"
        target.write_text("\n".join(str(i) for i in range(9000)), encoding="utf-8")
        payload = _read_file_payload(target, "big.txt")
        assert payload["truncated"] is True
        assert payload["content"].count("\n") == 7999

    def test_missing_file_error(self, tmp_path: Path):
        """文件消失时返回 error 载荷而非抛异常"""
        payload = _read_file_payload(tmp_path / "gone.txt", "gone.txt")
        assert "error" in payload


# ---------------------------------------------------------------------------
# 资源快照（agents）
# ---------------------------------------------------------------------------


class TestCollectResourcesAgents:
    """_collect_resources 的 agents 收集测试"""

    def test_agents_included(self, tmp_path: Path):
        """快照包含 agents 键且内置代理可见（builtin 来源）"""
        bundle = MagicMock()
        bundle.cwd = str(tmp_path)
        bundle.current_plugins = MagicMock(return_value=[])
        bundle.mcp_manager.list_statuses = MagicMock(return_value=[])
        resources = _collect_resources(bundle)
        assert "agents" in resources
        names = {a["name"] for a in resources["agents"]}
        assert "general-purpose" in names
        assert "explore" in names
        for agent in resources["agents"]:
            assert agent["source"] in ("builtin", "user", "project", "plugin")
            assert isinstance(agent["description"], str)


# ---------------------------------------------------------------------------
# 资源快照（启停回显 + 钩子清单）
# ---------------------------------------------------------------------------


class TestCollectResourcesEnabledAndHooks:
    """_collect_resources 的 enabled 回显与 hooks 清单测试"""

    @staticmethod
    def _bundle(tmp_path: Path, settings, hooks_payload) -> MagicMock:
        bundle = MagicMock()
        bundle.cwd = str(tmp_path)
        bundle.current_plugins = MagicMock(return_value=[])
        bundle.mcp_manager.list_statuses = MagicMock(return_value=[])
        bundle.current_settings = MagicMock(return_value=settings)
        # 钩子注册表收集需要 settings.hooks（MagicMock 迭代行为由真实 settings 承担）
        bundle.current_settings.return_value.hooks = hooks_payload
        return bundle

    def test_agents_report_enabled(self, tmp_path: Path):
        """代理条目携带 enabled 回显（默认全启用）"""
        settings = load_settings()
        resources = _collect_resources(self._bundle(tmp_path, settings, {}))
        agents = {a["name"]: a for a in resources["agents"]}
        assert agents["explore"]["enabled"] is True

        set_agent_enabled("explore", False)
        resources = _collect_resources(self._bundle(tmp_path, load_settings(), {}))
        agents = {a["name"]: a for a in resources["agents"]}
        assert agents["explore"]["enabled"] is False
        assert agents["general-purpose"]["enabled"] is True
        set_agent_enabled("explore", True)

    def test_skills_report_enabled(self, tmp_path: Path):
        """技能条目携带 enabled 回显：内置默认启用，禁用后回显 False"""
        settings = load_settings()
        resources = _collect_resources(self._bundle(tmp_path, settings, {}))
        skills = {s["name"]: s for s in resources["skills"]}
        # 内置技能（illusion-usage 等）默认启用
        builtin_names = [name for name, s in skills.items() if s["source"] == "bundled"]
        assert builtin_names, "内置技能应存在于快照中"
        assert all(skills[name]["enabled"] is True for name in builtin_names)

        target = builtin_names[0]
        save_settings(load_settings().model_copy(update={"enabled_skills": {target: False}}))
        resources = _collect_resources(self._bundle(tmp_path, load_settings(), {}))
        skills = {s["name"]: s for s in resources["skills"]}
        assert skills[target]["enabled"] is False

    def test_hooks_listing(self, tmp_path: Path):
        """web_resources 携带 hooks 清单：来源/事件/enabled 回显"""
        settings = load_settings()
        settings.hooks = {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo hi"}]}],
        }
        save_settings(settings)
        resources = _collect_resources(self._bundle(tmp_path, load_settings(), settings.hooks))
        hooks = resources.get("hooks", [])
        assert len(hooks) == 1
        entry = hooks[0]
        assert entry["event"] == "PreToolUse"
        assert entry["matcher"] == "Bash"
        assert entry["source"] == "user"
        assert entry["enabled"] is True
        assert entry["detail"] == "echo hi"

        # 事件级禁用 → enabled False（条目仍可见，供重新启用）
        set_hook_event_enabled("PreToolUse", False, source="user")
        resources = _collect_resources(self._bundle(tmp_path, load_settings(), settings.hooks))
        assert resources["hooks"][0]["enabled"] is False
        set_hook_event_enabled("PreToolUse", True, source="user")

    def test_mcp_catalog_reports_scope_and_enabled(self, tmp_path: Path):
        """MCP 清单携带 scope/enabled，禁用的 settings 服务器以 disabled 状态回显"""
        from illusion.mcp.types import McpStdioServerConfig

        settings = load_settings()
        settings.mcp_servers = {"weather": McpStdioServerConfig(type="stdio", command="echo", args=[])}
        save_settings(settings)
        set_mcp_server_enabled("weather", False, scope="user")

        resources = _collect_resources(self._bundle(tmp_path, load_settings(), {}))
        servers = {s["name"]: s for s in resources["mcp_servers"]}
        assert servers["weather"]["scope"] == "user"
        assert servers["weather"]["enabled"] is False
        assert servers["weather"]["state"] == "disabled"


class TestResourceDefinitionPaths:
    """资源快照携带来源文件路径（前端点击在预览面板打开对应文件）"""

    @staticmethod
    def _bundle(tmp_path: Path, settings, plugins=None) -> MagicMock:
        bundle = MagicMock()
        bundle.cwd = str(tmp_path)
        bundle.current_plugins = MagicMock(return_value=plugins or [])
        bundle.mcp_manager.list_statuses = MagicMock(return_value=[])
        bundle.current_settings = MagicMock(return_value=settings)
        bundle.current_settings.return_value.hooks = {}
        return bundle

    def test_skill_path_points_to_definition_file(self, tmp_path: Path):
        """技能 path 指向 SKILL.md（统一 / 分隔）"""
        skill_dir = tmp_path / ".illusion" / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: demo skill\n---\n\nBody\n",
            encoding="utf-8",
        )
        resources = _collect_resources(self._bundle(tmp_path, load_settings()))
        entry = next(s for s in resources["skills"] if s["name"] == "demo")
        assert entry["path"] == str(skill_dir / "SKILL.md").replace("\\", "/")

    def test_rule_path_points_to_markdown_file(self, tmp_path: Path):
        """规则 path 指向 .illusion/rules 下的 md 文件"""
        rules_dir = tmp_path / ".illusion" / "rules"
        rules_dir.mkdir(parents=True)
        rule = rules_dir / "alpha.md"
        rule.write_text("# Alpha\n", encoding="utf-8")
        resources = _collect_resources(self._bundle(tmp_path, load_settings()))
        entry = next(r for r in resources["rules"] if r["name"] == "alpha")
        assert entry["path"] == str(rule).replace("\\", "/")

    def test_plugin_path_points_to_manifest(self, tmp_path: Path):
        """插件 path 指向实际读取的清单文件"""
        import json

        from illusion.plugins.loader import load_plugins

        plugin_dir = tmp_path / ".illusion" / "plugins" / "demo"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "demo", "description": "d"}), encoding="utf-8",
        )
        settings = load_settings()
        plugins = load_plugins(settings, str(tmp_path))
        resources = _collect_resources(self._bundle(tmp_path, settings, plugins))
        entry = next(p for p in resources["plugins"] if p["name"] == "demo")
        assert entry["path"] == str(plugin_dir / "plugin.json").replace("\\", "/")

    def test_mcp_project_path_points_to_config_file(self, tmp_path: Path):
        """项目级 MCP 条目 path 指向 .illusion/mcp.json"""
        import json

        project_mcp = tmp_path / ".illusion" / "mcp.json"
        project_mcp.parent.mkdir(parents=True)
        project_mcp.write_text(
            json.dumps({"mcpServers": {"weather": {"command": "echo", "args": []}}}),
            encoding="utf-8",
        )
        resources = _collect_resources(self._bundle(tmp_path, load_settings()))
        entry = next(s for s in resources["mcp_servers"] if s["name"] == "weather")
        assert entry["path"] == str(project_mcp).replace("\\", "/")

    def test_mcp_settings_path_points_to_settings_file(self, tmp_path: Path):
        """settings.mcp_servers 条目 path 指向 settings.json"""
        from illusion.config.paths import get_config_file_path
        from illusion.mcp.types import McpStdioServerConfig

        settings = load_settings()
        settings.mcp_servers = {
            "inline": McpStdioServerConfig(type="stdio", command="echo", args=[]),
        }
        resources = _collect_resources(self._bundle(tmp_path, settings))
        entry = next(s for s in resources["mcp_servers"] if s["name"] == "inline")
        assert entry["path"] == str(get_config_file_path()).replace("\\", "/")


class TestMcpSnapshotState:
    """MCP 快照状态：配置禁用优先于实时连接状态。"""

    def test_disabled_wins_over_live_connected_status(self, tmp_path: Path):
        import json
        from types import SimpleNamespace

        from illusion.config.settings import load_settings
        from illusion.permissions.loader import set_project_enabled_entry
        from illusion.ui.web.ws_web_api import _collect_mcp_catalog

        cwd = tmp_path / "ws"
        (cwd / ".illusion").mkdir(parents=True)
        (cwd / ".illusion" / "mcp.json").write_text(json.dumps({
            "mcpServers": {"weather": {"command": "echo", "args": []}},
        }), encoding="utf-8")
        set_project_enabled_entry(cwd, "enabled_mcp_servers", "weather", False)

        bundle = MagicMock()
        bundle.cwd = str(cwd)
        bundle.mcp_manager.list_statuses = MagicMock(return_value=[
            SimpleNamespace(name="weather", state="connected", tools=["t1", "t2"]),
        ])

        row = next(
            r for r in _collect_mcp_catalog(bundle, load_settings(), [])
            if r["name"] == "weather"
        )
        # 旧连接仍报 connected，但配置已禁用 → 快照按 disabled 回显且不报工具数
        assert row["enabled"] is False
        assert row["state"] == "disabled"
        assert row["tool_count"] == 0


# ---------------------------------------------------------------------------
# 后台任务详情（右栏任务输出卡片数据源）
# ---------------------------------------------------------------------------


class TestTaskOutputPayload:
    """_collect_background_shell_commands / _build_task_output_payload 测试"""

    @staticmethod
    def _messages(blocks_by_role: list[tuple[str, list]]) -> list:
        from illusion.engine.messages import ConversationMessage

        return [ConversationMessage(role=role, content=blocks) for role, blocks in blocks_by_role]

    def test_collect_background_shell_commands(self):
        """bash/powershell 启动回执中的 task_id 与命令参数配对"""
        from illusion.engine.messages import ToolResultBlock, ToolUseBlock

        messages = self._messages([
            ("assistant", [ToolUseBlock(
                id="toolu_bash", name="bash",
                input={"command": "python -m http.server 8000", "run_in_background": True},
            )]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_bash",
                content="Command launched in background (task_id=b2f8a1c3d).\nOutput file: ...",
            )]),
            # 非 shell 工具的任务回执不应被误收录
            ("assistant", [ToolUseBlock(id="toolu_agent", name="agent", input={"prompt": "x"})]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_agent",
                content="Agent launched in background (task_id=a12345678).",
            )]),
            # 前台命令输出里偶然出现 task_id= 不应被当成后台启动命令
            ("assistant", [ToolUseBlock(
                id="toolu_fg", name="bash",
                input={"command": "grep task_id= logs.txt", "run_in_background": False},
            )]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_fg",
                content="Command launched in background (task_id=bdeadbeef).",
            )]),
            # powershell 同款回执
            ("assistant", [ToolUseBlock(
                id="toolu_ps", name="powershell",
                input={"command": "Get-Content big.log -Wait", "run_in_background": True},
            )]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_ps",
                content="Command launched in background (task_id=bp0w3r5h3).",
            )]),
        ])
        assert _collect_background_shell_commands(messages) == {
            "b2f8a1c3d": "python -m http.server 8000",
            "bp0w3r5h3": "Get-Content big.log -Wait",
        }

    def test_history_payload_from_notification(self, tmp_path: Path, monkeypatch):
        """非内存任务回退 transcript 通知：状态/终止原因/输出/命令均带出"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        from illusion.engine.messages import TextBlock, ToolResultBlock, ToolUseBlock

        task_id = "b2f8a1c3d"
        notification = (
            f"<task-notification><task-id>{task_id}</task-id><status>failed</status>"
            "<summary>run server</summary><task-name>python -m http.server · Task</task-name>"
            "<termination-reason>nonzero_exit</termination-reason>"
            "<result>Traceback: boom</result></task-notification>"
        )
        messages = self._messages([
            ("assistant", [ToolUseBlock(
                id="toolu_bash", name="bash",
                input={"command": "python -m http.server 8000", "run_in_background": True},
            )]),
            ("user", [ToolResultBlock(
                tool_use_id="toolu_bash",
                content=f"Command launched in background (task_id={task_id}).",
            )]),
            ("user", [TextBlock(text=notification)]),
        ])
        session = SimpleNamespace(
            session_id="s1",
            engine=SimpleNamespace(messages=messages),
        )

        payload = _build_task_output_payload(session, task_id)
        assert payload is not None
        assert payload["source"] == "history"
        assert payload["task_type"] == "local_bash"
        assert payload["status"] == "failed"
        assert payload["termination_reason"] == "nonzero_exit"
        assert payload["output"] == "Traceback: boom"
        assert payload["command"] == "python -m http.server 8000"
        assert payload["truncated"] is False

    def test_unknown_task_returns_none(self, tmp_path: Path, monkeypatch):
        """不属于本会话或不存在时返回 None（前端显示未找到）"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        session = SimpleNamespace(session_id="s1", engine=SimpleNamespace(messages=[]))
        assert _build_task_output_payload(session, "bdeadbeef") is None

    def test_invalid_task_id_returns_none(self, tmp_path: Path, monkeypatch):
        """伪造任务 ID（路径片段）不得进入日志路径拼接"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        session = SimpleNamespace(session_id="s1", engine=SimpleNamespace(messages=[]))
        assert _build_task_output_payload(session, "../secret") is None
        assert _build_task_output_payload(session, "a/../../b") is None
        assert _build_task_output_payload(session, "") is None

    @pytest.mark.asyncio
    async def test_live_payload_from_manager(self, tmp_path: Path, monkeypatch):
        """内存任务：命令/状态/退出码/task_type 直接从任务记录带出"""
        import asyncio
        from types import SimpleNamespace

        from illusion.tasks.manager import get_task_manager

        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        manager = get_task_manager()
        record = await manager.create_shell_task(
            description="live task",
            cwd=str(tmp_path),
            command="printf 'live-out'",
        )
        record.metadata["owner_session_id"] = "s-live"
        await asyncio.wait_for(manager._waiters[record.id], timeout=5)  # type: ignore[attr-defined]

        session = SimpleNamespace(session_id="s-live", engine=SimpleNamespace(messages=[]))
        payload = _build_task_output_payload(session, record.id)
        assert payload is not None
        assert payload["source"] == "live"
        assert payload["task_type"] == "local_bash"
        assert payload["status"] == "completed"
        assert payload["command"] == "printf 'live-out'"
        assert payload["exit_code"] == 0
        assert "live-out" in payload["output"]
        assert payload["truncated"] is False

    @pytest.mark.asyncio
    async def test_live_payload_rejects_other_session(self, tmp_path: Path, monkeypatch):
        """他人会话的任务不得通过 live 分支读取"""
        import asyncio
        from types import SimpleNamespace

        from illusion.tasks.manager import get_task_manager

        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        manager = get_task_manager()
        record = await manager.create_shell_task(
            description="private task",
            cwd=str(tmp_path),
            command="printf 'secret'",
        )
        record.metadata["owner_session_id"] = "s-owner"
        await asyncio.wait_for(manager._waiters[record.id], timeout=5)  # type: ignore[attr-defined]

        session = SimpleNamespace(session_id="s-other", engine=SimpleNamespace(messages=[]))
        assert _build_task_output_payload(session, record.id) is None

    def test_history_log_fallback_marks_truncated(self, tmp_path: Path, monkeypatch):
        """通知缺 <result>：回退日志尾部并如实标记截断"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        from illusion.config.paths import get_tasks_dir
        from illusion.engine.messages import TextBlock

        task_id = "blogtail01"
        (get_tasks_dir() / f"{task_id}.log").write_bytes(b"x" * 20000)
        notification = (
            f"<task-notification><task-id>{task_id}</task-id><status>killed</status>"
            "<summary>big log</summary><result></result></task-notification>"
        )
        session = SimpleNamespace(
            session_id="s1",
            engine=SimpleNamespace(messages=self._messages([
                ("user", [TextBlock(text=notification)]),
            ])),
        )

        payload = _build_task_output_payload(session, task_id)
        assert payload is not None
        assert payload["truncated"] is True
        assert payload["output"].endswith("x")
        assert len(payload["output"]) <= 12000

    def test_history_truncated_notification_result_marks_truncated(self, tmp_path: Path, monkeypatch):
        """runtime 已按字符截断的 <result>（长度达上限）同样标记截断，不得谎报完整"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        from illusion.engine.messages import TextBlock

        task_id = "bnotiftrunc"
        notification = (
            f"<task-notification><task-id>{task_id}</task-id><status>completed</status>"
            f"<summary>long</summary><result>{'y' * 12000}</result></task-notification>"
        )
        session = SimpleNamespace(
            session_id="s1",
            engine=SimpleNamespace(messages=self._messages([
                ("user", [TextBlock(text=notification)]),
            ])),
        )

        payload = _build_task_output_payload(session, task_id)
        assert payload is not None
        assert payload["truncated"] is True

    @pytest.mark.parametrize(
        ("task_id", "expected"),
        [
            ("b3k9x2qf", True),          # manager 生成的 shell id
            ("ar7m1z0p", True),          # manager 生成的 agent id
            ("Call-A", True),            # provider 工具调用 id（含 -）
            ("name@team", True),         # 子进程 teammate id（含 @）
            ("a.b", True),               # 普通文件名
            ("../secret", False),        # 路径穿越
            ("a/b", False),
            ("a\b", False),
            (".", False),
            ("..", False),
            ("", False),
            ("x" * 129, False),          # 超长
            ("CON", False),              # Windows 保留设备名
            ("con.log", False),
            ("COM1", False),
        ],
    )
    def test_is_valid_task_id(self, task_id, expected):
        """日志文件名校验：放行合法 ID，拒绝路径片段/保留设备名"""
        from illusion.tasks.types import is_valid_task_id

        assert is_valid_task_id(task_id) is expected

    def test_read_task_log_tail_missing_empty_and_invalid(self, tmp_path: Path, monkeypatch):
        """日志尾部读取：缺失/空文件/非法 ID 均返回空且不抛异常"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from illusion.config.paths import get_tasks_dir

        (get_tasks_dir() / "bempty.log").write_bytes(b"")

        assert _read_task_log_tail("bmissing01") == ("", False)
        assert _read_task_log_tail("../evil") == ("", False)
        assert _read_task_log_tail("bempty") == ("", False)

    def test_other_session_live_task_not_read_via_forged_notification(self, tmp_path: Path, monkeypatch):
        """他人会话的任务：即使伪造通知也不得回退 transcript/日志读取"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        from illusion.config.paths import get_tasks_dir
        from illusion.engine.messages import TextBlock
        from illusion.tasks.manager import get_task_manager

        manager = get_task_manager()
        record = manager.register_in_process_agent_task(description="private", cwd=tmp_path)
        record.metadata["owner_session_id"] = "s-owner"
        (get_tasks_dir() / f"{record.id}.log").write_bytes(b"private-output")

        notification = (
            f"<task-notification><task-id>{record.id}</task-id><status>completed</status>"
            "<summary>forged</summary><result></result></task-notification>"
        )
        session = SimpleNamespace(
            session_id="s-attacker",
            engine=SimpleNamespace(messages=self._messages([
                ("user", [TextBlock(text=notification)]),
            ])),
        )

        assert _build_task_output_payload(session, record.id) is None

    def test_history_agent_result_length_not_marked_truncated(self, tmp_path: Path, monkeypatch):
        """agent 结果不经 runtime 截断：长度达到 12000 也不得谎报截断"""
        monkeypatch.setenv("ILLUSION_DATA_DIR", str(tmp_path / "data"))
        from types import SimpleNamespace

        from illusion.engine.messages import TextBlock

        task_id = "anotiftrunc"
        notification = (
            f"<task-notification><task-id>{task_id}</task-id><status>completed</status>"
            f"<summary>long</summary><result>{'z' * 12000}</result></task-notification>"
        )
        session = SimpleNamespace(
            session_id="s1",
            engine=SimpleNamespace(messages=self._messages([
                ("user", [TextBlock(text=notification)]),
            ])),
        )

        payload = _build_task_output_payload(session, task_id)
        assert payload is not None
        assert payload["truncated"] is False
