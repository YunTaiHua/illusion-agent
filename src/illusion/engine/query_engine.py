"""高级对话引擎。

本模块提供高级对话引擎，管理对话历史和工具感知的模型循环。

主要功能：
    - 管理对话历史
    - 执行用户消息提交
    - 支持待续工具调用继续
    - 跟踪令牌使用成本

主要类：
    - QueryEngine: 对话引擎主类

使用示例：
    >>> from illusion.engine import QueryEngine
    >>> engine = QueryEngine(
    ...     api_client=client,
    ...     tool_registry=registry,
    ...     permission_checker=checker,
    ...     cwd=".",
    ...     model="claude-3-opus",
    ...     system_prompt="你是一个助手"
    ... )
    >>> async for event in engine.submit_message("你好"):
    ...     print(event)
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from illusion.api.client import SupportsStreamingMessages
from illusion.api.effort import EffortLevel
from illusion.api.usage import UsageSnapshot
from illusion.config.capabilities import ModelCapabilities
from illusion.engine.background import BackgroundWorkTracker
from illusion.engine.cost_tracker import CostTracker
from illusion.engine.messages import (
    ConversationMessage,
    ImageAttachment,
    SlashResourceBlock,
    ToolResultBlock,
)
from illusion.engine.query import (
    AskUserPrompt,
    PermissionPrompt,
    PlanApprovalPrompt,
    QueryContext,
    run_query,
)
from illusion.engine.stream_events import GoalStatusEvent, StreamEvent
from illusion.goal.model import PAUSE_REASON_ROUND_LIMIT, PAUSE_REASON_VERIFICATION_FAILED
from illusion.goal.prompts import (
    is_goal_system_message,
    render_goal_continuation_prompt,
)
from illusion.goal.service import GoalService
from illusion.goal.verifier import verify_goal_completion
from illusion.hooks import HookEvent, HookExecutor
from illusion.permissions.checker import PermissionChecker
from illusion.permissions.modes import PermissionMode
from illusion.services.compact import AutoCompactState, estimate_conversation_tokens
from illusion.services.compact.usage import (
    DEFAULT_ESTIMATE_RATIO,
    ContextUsage,
    build_context_usage,
    update_estimate_ratio,
)
from illusion.services.file_history import (
    FileHistoryState,
    make_snapshot,
    track_edit,
)
from illusion.services.file_history import (
    load as _file_history_load,
)
from illusion.services.token_estimation import estimate_tokens
from illusion.skills.types import SlashReferences
from illusion.tools.base import DirectoryAction, ToolRegistry
from illusion.utils.file_state_cache import FileStateCache

if TYPE_CHECKING:
    from illusion.services.checkpoint_store import CheckpointStore, RestoreResult
    from illusion.swarm.agent_sessions import AgentSessionManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ExecutionEnvironment:
    """一起准备和提交的目录相关引用，避免 cwd 与权限处于不同版本。"""

    cwd: Path
    checker: PermissionChecker
    registry: ToolRegistry
    hooks: HookExecutor | None
    prompt: str


@dataclass
class GoalDecision:
    """一次 goal 空闲检查的结果。

    Attributes:
        prompt: 需要执行的续跑消息；None 表示本轮无续跑回合
        event: 目标状态变化事件（完成/暂停/超预算/续跑开始）
    """

    prompt: str | None = None
    event: GoalStatusEvent | None = None


def _collect_task_context(
    messages: list[ConversationMessage], goal_service: Any
) -> str | None:
    """提取权限自动审批的任务上下文。

    goal objective 优先（活跃目标即当前任务的权威描述）；无目标时取最近
    三条真实 user 消息（过滤口径与 turn_count 一致：排除后台任务通知与
    goal 系统注入）。

    Returns:
        str | None: 任务上下文文本；无可提取内容时为 None
    """
    if goal_service is not None:
        record = getattr(goal_service, "record", None)
        objective = getattr(record, "objective", "") if record is not None else ""
        if objective:
            return f"Current goal objective: {objective}"
    from illusion.engine.messages import ToolResultBlock
    from illusion.memory.log import truncate
    from illusion.services.session_reference import is_session_reference_snapshot
    from illusion.tasks.types import is_task_notification

    recent: list[str] = []
    for msg in reversed(messages):
        if msg.role != "user":
            continue
        text = msg.text.strip()
        if not text or is_task_notification(text) or is_goal_system_message(text):
            continue
        # 会话引用快照是注入的背景上下文，不是用户输入
        if is_session_reference_snapshot(text):
            continue
        # 含工具结果的 user 消息（hook additionalContext 以 system-reminder
        # 附于其上）不是真实用户输入，跳过——对齐 auto_title._user_messages 口径
        if any(isinstance(b, ToolResultBlock) for b in msg.content):
            continue
        # 单条消息截断并单行化：用户粘贴大日志/文件时避免每次审批付全量
        # 输入成本；单行化同时去除可被利用的文本格式伪装
        recent.append(truncate(text, limit=2000))
        if len(recent) >= 3:
            break
    if not recent:
        return None
    return "\n".join(f"- {t}" for t in reversed(recent))


class QueryEngine:
    """拥有对话历史和工具感知模型循环的高级引擎。

    管理整个对话生命周期，包括消息提交、工具执行、成本跟踪等。

    Attributes:
        messages: 当前对话历史（只读）
        max_turns: 每个用户输入的最大智能体轮次数
        total_usage: 跨所有轮次的总使用量

    使用示例：
        >>> engine = QueryEngine(
        ...     api_client=client,
        ...     tool_registry=registry,
        ...     permission_checker=checker,
        ...     cwd=".",
        ...     model="claude-3-opus",
        ...     system_prompt="你是一个助手"
        ... )
    """

    # 后台标题生成完成回调：Web 宿主按会话注入，None 表示未注入。
    # 标题生成后调用，用于刷新会话列表使自动命名即时显现。
    _title_on_generated: Callable[[str], Awaitable[None]] | None = None
    # 后台 agent 在轮次结束后继续上报进度时由宿主注入
    progress_sink: Callable[[str, str, str], Awaitable[None]] | None = None

    # 子代理守卫标记（防级联）：由记忆提取/整合、标题生成、权限审核等
    # 后台子代理置位，其回合结束不得再触发提取/整合/标题生成。
    _is_memory_subagent: bool = False
    _is_title_subagent: bool = False

    def __init__(
        self,
        *,
        api_client: SupportsStreamingMessages,
        tool_registry: ToolRegistry,
        permission_checker: PermissionChecker,
        cwd: str | Path,
        model: str,
        system_prompt: str,
        max_tokens: int = 4096,
        max_turns: int | None = 8,
        permission_prompt: PermissionPrompt | None = None,
        ask_user_prompt: AskUserPrompt | None = None,
        plan_approval_prompt: PlanApprovalPrompt | None = None,
        hook_executor: HookExecutor | None = None,
        tool_metadata: dict[str, object] | None = None,
        effort: EffortLevel | None = None,
        session_id: str = "",
        print_mode: bool = False,
        sandbox_permission_prompt: PermissionPrompt | None = None,
        goal_service: GoalService | None = None,
        capabilities_resolver: Callable[[], ModelCapabilities] | None = None,
    ) -> None:
        self._api_client = api_client  # API客户端
        self._tool_registry = tool_registry  # 工具注册表
        self._permission_checker = permission_checker  # 权限检查器
        self._cwd = Path(cwd).resolve()  # 当前工作目录
        # 会话所属工作区目录（不随 worktree 切换变化），用于会话切换时复位。
        self._workspace_cwd = self._cwd
        # 已尝试恢复工作树目录的会话标识，避免每轮重复读盘校验。
        self._worktree_restore_session = ""
        self._model = model  # 模型名称
        self._system_prompt = system_prompt  # 系统提示词
        self._max_tokens = max_tokens  # 最大令牌数
        self._max_turns = max_turns  # 最大轮次
        self._permission_prompt = permission_prompt  # 权限提示回调
        self._ask_user_prompt = ask_user_prompt  # 用户询问回调
        self._plan_approval_prompt = plan_approval_prompt  # 计划审批回调
        self._hook_executor = hook_executor  # 钩子执行器
        self._tool_metadata = tool_metadata or {}  # 工具元数据
        self._effort = effort  # effort 级别
        self._messages: list[ConversationMessage] = []  # 对话消息历史
        self._cost_tracker = CostTracker()  # 成本跟踪器
        # 最后一次 API 调用的真实用量（含缓存分项），None 表示尚未调用或已失效
        self._last_api_usage: UsageSnapshot | None = None
        # last_api_usage 记录时的消息数快照，用于计算"自上次 API 调用以来新增消息"的增量
        self._last_api_usage_message_count: int = 0
        # 本地估算到 provider 用量的校准比例；无实测时用保守初值。
        self._estimate_ratio: float = DEFAULT_ESTIMATE_RATIO
        # 工具定义序列化后的估算缓存（工具目录在会话内固定）
        self._tools_tokens_cache: int | None = None
        self._background_tracker = BackgroundWorkTracker()  # 后台工作通知队列
        self._agent_sessions: AgentSessionManager | None = None
        self._compact_state = AutoCompactState()  # 自动压缩状态（跨会话持久）
        self._file_history: FileHistoryState | None = None  # 文件历史状态
        self._session_id: str = session_id or ""  # 会话 ID（用于文件历史目录）
        self._print_mode: bool = print_mode  # 是否为 print 模式（非交互多轮退出）
        self._sandbox_permission_prompt = sandbox_permission_prompt  # print 模式沙箱两选项回调
        self._file_state_cache = FileStateCache()  # 文件状态缓存（用于读写去重）
        self._checkpoint_store: CheckpointStore | None = None  # 持久化存储
        self._goal_service = goal_service  # goal 域服务（None = 未启用）
        # 媒体能力解析器：每次查询开始（_build_query_context）时调用一次，
        # 从 settings 现查当前激活模型的能力——/model set 后无需任何同步
        # 即可让后续请求生效（同 env 内切换模型亦是如此）
        self._capabilities_resolver = capabilities_resolver

    def _resolve_capabilities(self) -> ModelCapabilities | None:
        """解析当前模型的媒体能力（未提供解析器返回 None = fail-closed）。

        getattr 防御轻量桩/旧版子类（如测试中的 _FakeEngine）未设置
        解析器属性的场景。
        """
        resolver = getattr(self, "_capabilities_resolver", None)
        if resolver is None:
            return None
        try:
            return resolver()  # type: ignore[no-any-return]
        except Exception:
            logger.exception("Failed to resolve model capabilities")
            return None

    @property
    def effort(self) -> EffortLevel | None:
        """返回当前的 effort 级别。

        Returns:
            EffortLevel | None: 当前的 effort 级别
        """
        return self._effort

    @effort.setter
    def effort(self, value: EffortLevel | None) -> None:
        """设置 effort 级别。

        Args:
            value: 新的 effort 级别
        """
        self._effort = value

    @property
    def max_tokens(self) -> int:
        """返回当前的最大令牌数。

        Returns:
            int: 最大令牌数
        """
        return self._max_tokens

    @max_tokens.setter
    def max_tokens(self, value: int) -> None:
        """设置最大令牌数。

        Args:
            value: 新的最大令牌数
        """
        self._max_tokens = value

    @property
    def messages(self) -> list[ConversationMessage]:
        """返回当前对话历史。

        Returns:
            list[ConversationMessage]: 消息列表的副本
        """
        return list(self._messages)

    @property
    def max_turns(self) -> int | None:
        """返回每个用户输入的最大智能体轮次数（如果有上限）。

        Returns:
            int | None: 最大轮次数或None（无限制）
        """
        return self._max_turns

    @property
    def total_usage(self) -> UsageSnapshot:
        """返回跨所有轮次的总使用量。

        Returns:
            UsageSnapshot: 累积的使用量快照
        """
        return self._cost_tracker.total

    @property
    def system_prompt(self) -> str:
        """返回当前系统提示词。

        Returns:
            str: 当前 system prompt 文本
        """
        return self._system_prompt or ""

    @property
    def api_client(self) -> SupportsStreamingMessages:
        """返回当前 API 客户端（只读）。

        Returns:
            SupportsStreamingMessages: 当前 API 客户端实例
        """
        return self._api_client

    @property
    def model(self) -> str:
        """返回当前模型名（只读）。

        Returns:
            str: 当前模型名称
        """
        return self._model

    @property
    def last_api_usage(self) -> UsageSnapshot | None:
        """返回最后一次 API 调用的真实用量（含缓存分项）。

        压缩后会被清除，直到下一次 API 调用重新填充。

        Returns:
            UsageSnapshot | None: 最后一次调用的用量，None 表示无数据
        """
        return self._last_api_usage

    def invalidate_last_api_usage(self) -> None:
        """清除 last_api_usage 快照（压缩后调用）。

        压缩后压缩前的真实用量已不代表压缩后的上下文，清除后
        current_context_tokens() 回退到纯估算，直到下一次 API 调用
        提供新的真实值。
        """
        self._last_api_usage = None
        self._last_api_usage_message_count = 0

    def _on_conversation_compacted(self, messages: list[ConversationMessage]) -> None:
        """压缩成功后同步引擎状态：清除真实锚点并替换消息列表。

        宿主在压缩完成时会立即读取引擎状态回推 UI；若 _messages 仍是压缩前的
        旧列表，估算会停在压缩前的高占用，与完成提示矛盾。
        """
        self.invalidate_last_api_usage()
        self._messages = messages

    def current_context_tokens(self) -> int:
        """返回当前上下文占用（真实锚点 + 校准后的增量估算）。

        Returns:
            int: 当前上下文占用 token 估算
        """
        return self.context_usage().total_tokens

    def context_usage(self) -> ContextUsage:
        """构建当前上下文用量快照。

        真实用量来自最后一次 API 调用，其后新增的消息与系统提示、工具定义按
        校准比例折算；压缩后无锚点时整体回退为估算。
        """
        from illusion.services.compact.token_utils import (
            get_autocompact_threshold,
            get_context_window,
        )

        return build_context_usage(
            self._messages,
            system_prompt=self._system_prompt or "",
            tools_tokens=self._system_tools_tokens(),
            context_window=get_context_window(),
            trigger_tokens=get_autocompact_threshold(self._model),
            last_usage=self._last_api_usage,
            anchor_count=self._last_api_usage_message_count,
            ratio=self._estimate_ratio,
        )

    def _system_tools_tokens(self) -> int:
        """估算工具定义开销（会话内缓存）。"""
        if self._tools_tokens_cache is None:
            import json

            try:
                schema = self._tool_registry.to_api_schema()
                self._tools_tokens_cache = estimate_tokens(
                    json.dumps(schema, ensure_ascii=False)
                )
            except Exception:  # noqa: BLE001 - 估算失败不应影响上下文显示
                self._tools_tokens_cache = 0
        return self._tools_tokens_cache

    @property
    def tool_registry(self) -> ToolRegistry:
        """返回工具注册表（只读）。

        供外部服务复用 engine 的工具集，无需重复构建。
        """
        return self._tool_registry

    @property
    def permission_checker(self) -> PermissionChecker:
        """返回权限检查器（只读）。

        供外部服务复用 engine 的权限配置。
        """
        return self._permission_checker

    @property
    def cwd(self) -> Path:
        """返回当前工作目录（只读）。"""
        return self._cwd

    @property
    def tool_metadata(self) -> dict[str, object]:
        """返回工具元数据（只读）。"""
        return self._tool_metadata

    @property
    def agent_sessions(self) -> AgentSessionManager:
        """按父引擎持有子代理会话（历史/追问/隔离资源）。

        惰性创建；进程内 agent 执行结束后仍可经 send_message 续聊，
        aclose 时统一回收。不依赖进程级活跃代理注册表，也不把已完成的
        agent 伪装成运行中。
        """
        if self._agent_sessions is None:
            from illusion.swarm.agent_sessions import AgentSessionManager
            self._agent_sessions = AgentSessionManager(self)
        return self._agent_sessions

    @property
    def goal_service(self) -> GoalService | None:
        """返回 goal 域服务（未启用时 None）。"""
        return self._goal_service

    def goal_status_payload(self) -> dict[str, Any] | None:
        """返回前端状态栏的 goal 视图载荷（无目标时 None）。"""
        if self._goal_service is None:
            return None
        return self._goal_service.to_payload()

    def clear(self) -> None:
        """清除内存中的对话历史。

        同时重置成本跟踪器、last_api_usage 和文件状态缓存。
        注意：不清除 _checkpoint_store 和 _session_id，由 full_reset 处理。
        """
        self._messages.clear()
        self._cost_tracker = CostTracker()
        self._last_api_usage = None
        self._last_api_usage_message_count = 0
        self._file_state_cache.clear()

    def set_checkpoint_store(self, store: CheckpointStore | None) -> None:
        """设置或清除 CheckpointStore。

        Deprecated: 新代码应使用 attach_session()（以 store 为唯一权威并
        同步 session_id/file_history/tool_metadata）。本方法仅保留给无会话
        切换语义的初始化，且不校验 store 与 session_id 的一致性。

        Args:
            store: CheckpointStore 实例或 None
        """
        self._checkpoint_store = store

    def attach_session(self, store: CheckpointStore) -> None:
        """原子绑定会话存储：以 store 为会话数据唯一权威。

        同时设置 checkpoint_store / session_id，并重置 file_history
        （旧会话的文件编辑记录不跨会话迁移，否则 /resume 会把当前会话
        的 file_history 写到目标会话目录）。file_history 由后续
        load_file_history 或 submit_message 按新会话目录懒加载/重建。

        所有会话切换点（启动、/new、/resume、web 新建/删除）都应调用
        本方法，而不是分别调用 set_checkpoint_store + set_session_id——
        后者一旦漏调任一，文件就会散落到不同目录。

        Args:
            store: 新会话的 CheckpointStore（延迟创建，目录可尚不存在）
        """
        self._reset_execution_directory(store.session_id)
        self._checkpoint_store = store
        self._session_id = store.session_id
        self._file_history = None
        # 新会话无 goal；持久化 goal 由后续 restore → apply_restore 恢复
        if self._goal_service is not None:
            self._goal_service.reset()
        # 同步 tool_metadata 中的 session_id，供工具上下文
        # （skill_tool 等经 query.py 展开）读取
        self._tool_metadata["session_id"] = store.session_id
        # 会话切换后不沿用上一会话的执行目录与工作树状态；下次执行前由
        # restore_worktree_directory 按新会话记录决定是否恢复。
        self._tool_metadata.pop("worktree_session", None)
        self._cwd = self._workspace_cwd
        self._worktree_restore_session = ""

    @property
    def session_id(self) -> str:
        """返回当前会话 ID（由 attach_session / set_session_id 维护）。

        会话数据目录的唯一权威是 CheckpointStore.session_dir，
        本属性仅用于读取当前会话标识（如 bundle.session_id 同步）。

        Returns:
            str: 当前会话 ID，未绑定会话时为空字符串
        """
        return self._session_id

    def set_session_id(self, session_id: str) -> None:
        """更新引擎内部的 session_id（用于 /new、/resume 后同步）。

        Deprecated: 新代码应使用 attach_session()（session_id 由 store 派生，
        杜绝不同步）。本方法保留给外部插件等无法构造 store 的只读场景。

        同时同步已加载的 file_history.session_id，避免 file_history.json
        写入与 session_dir 不匹配的孤立目录。

        Args:
            session_id: 新的会话 ID
        """
        self._session_id = session_id
        if self._file_history is not None and self._file_history.session_id != session_id:
            self._file_history.session_id = session_id
            # 同步会话数据目录（由 checkpoint_store 派生，保持唯一权威）
            if self._checkpoint_store is not None:
                self._file_history.session_dir = self._checkpoint_store.session_dir
            # 若旧 session_id 下已落盘，则按新 session_id 再保存一次，
            # 确保后续 track_edit/rewind_to 写入正确目录
            from illusion.services.file_history import save as _fh_save
            _fh_save(self._file_history)

    def full_reset(self) -> None:
        """完全重置引擎状态（用于 /new）。

        清空消息历史、cost_tracker、last_api_usage、file_history、
        file_state_cache、session_id 和 checkpoint_store。
        同时重置记忆强化状态（_dream_checked 等），使新会话
        重新参与 Auto Dream 会话计数。
        """
        self._reset_execution_directory("")
        self._messages.clear()
        self._cost_tracker = CostTracker()
        self._last_api_usage = None
        self._last_api_usage_message_count = 0
        self._file_history = None
        self._file_state_cache.clear()
        self._session_id = ""
        # 新会话从工作区根目录开始，不继承上一会话的工作树位置。
        self._cwd = self._workspace_cwd
        self._tool_metadata.pop("worktree_session", None)
        self._worktree_restore_session = ""
        self._checkpoint_store = None
        self._dream_checked = False
        self._memory_extract_state = None
        if self._goal_service is not None:
            self._goal_service.reset()

    def apply_restore(self, result: RestoreResult) -> None:
        """从 CheckpointStore.restore() 结果恢复所有状态。

        system_prompt 不从持久化恢复——下一轮 handle_line 会通过
        build_runtime_system_prompt 重新构建。
        last_api_usage 从 checkpoint 中的单次分项恢复（若有），
        使 rewind/resume 后 StatusBar / context 显示立即恢复。

        Args:
            result: restore 结果
        """
        self._messages = list(result.messages)
        self._cost_tracker.apply_restore(result)
        # 恢复最后一次 API 调用的单次用量（含缓存分项），
        # 使 rewind/resume 后 StatusBar / context 显示立即恢复
        # （checkpoint 中无该数据时回退到 None → 纯估算）
        self._last_api_usage = result.last_usage
        self._last_api_usage_message_count = result.last_usage_message_count
        # 恢复持久化 goal
        goal_service = getattr(self, "_goal_service", None)
        if goal_service is not None:
            goal_service.restore_from(result.goal_state)
        # 清空文件状态缓存：rewind/resume 回退后模型上下文不再持有此前
        # read 注入的内容，缓存若保留会导致 read_file 去重命中而正文不
        # 重新注入（"File unchanged since last read" 失配，terminal/web 同病）
        self._file_state_cache.clear()

    def load_file_history(self, checkpoint_count: int | None = None) -> None:
        """显式加载文件历史状态（用于 /resume 后）。

        在 apply_restore 之后调用，确保 /rewind 前状态已就绪。
        若磁盘上无 file_history.json 则保持现有状态不变。
        file_history.json 以 checkpoint_store.session_dir 定位
        （会话目录唯一权威），避免与 context.jsonl 目录不一致。

        Args:
            checkpoint_count: 当前 CheckpointStore.next_checkpoint_id，
                用于崩溃恢复对齐。None 时不做对齐。
        """
        if not self._session_id:
            return
        store = self._checkpoint_store
        session_dir = store.session_dir if store is not None else None
        loaded = _file_history_load(
            str(self._cwd),
            self._session_id,
            checkpoint_count=checkpoint_count,
            session_dir=session_dir,
        )
        if loaded is not None:
            self._file_history = loaded

    @property
    def checkpoint_store(self) -> CheckpointStore | None:
        """返回当前 CheckpointStore。"""
        return self._checkpoint_store

    async def aclose(self) -> None:
        """关闭查询引擎，cancel 所有未完成后台 task。

        调用 BackgroundWorkTracker.shutdown() 取消 pending task，
        并等待最多 5 秒让 task 完成清理，避免 engine 退出后
        wait_for_completion 永久阻塞。
        """
        if self._agent_sessions is not None:
            await self._agent_sessions.aclose()
        # 落盘剩余执行过程，避免退出时丢失末尾事件
        from illusion.ui.execution_progress import close_execution_progress
        await close_execution_progress(self)
        self._background_tracker.shutdown()
        try:
            await self._background_tracker.wait_for_completion(timeout=5.0)
        finally:
            self._release_execution_worktree()

    def set_system_prompt(self, prompt: str) -> None:
        """更新未来轮次的活跃系统提示词。

        Args:
            prompt: 新的系统提示词
        """
        self._system_prompt = prompt

    def set_model(self, model: str) -> None:
        """更新未来轮次的活跃模型。

        Args:
            model: 新的模型名称
        """
        self._model = model

    def set_api_client(self, api_client: SupportsStreamingMessages) -> None:
        """更新未来轮次的活跃API客户端。

        Args:
            api_client: 新的API客户端
        """
        self._api_client = api_client

    def set_max_turns(self, max_turns: int | None) -> None:
        """更新每个用户输入的最大智能体轮次数。

        Args:
            max_turns: 最大轮次数，None表示无限制
        """
        self._max_turns = None if max_turns is None else max(1, int(max_turns))

    def set_permission_checker(self, checker: PermissionChecker) -> None:
        """更新未来轮次的活跃权限检查器。

        Args:
            checker: 新的权限检查器
        """
        self._permission_checker = checker

    def load_messages(self, messages: list[ConversationMessage]) -> None:
        """替换内存中的对话历史。

        Args:
            messages: 新的消息列表
        """
        self._messages = list(messages)
        # 对话历史被替换（compact/恢复）后，旧的文件状态缓存不再可靠：
        # 早期 read 注入的内容已从上下文移除，缓存若保留会导致 read_file
        # 去重命中只回提示不回正文（与 apply_restore 清缓存同一语义）
        self._file_state_cache.clear()

    @property
    def file_history(self) -> FileHistoryState | None:
        """返回文件历史状态。"""
        return self._file_history

    def _ensure_file_history(self) -> None:
        """懒初始化文件历史状态（load 优先，无则新建）。

        会话目录以 checkpoint_store 为唯一权威（session_id/session_dir
        均由 store 派生），file_history.json 与 context.jsonl 必然同目录。
        submit_message 与 goal 续跑回合共用。

        session_id 为空时不初始化，避免写入随机 id 的孤立目录。
        """
        if self._file_history is not None:
            return
        store = self._checkpoint_store
        sid = store.session_id if store is not None else self._session_id
        session_dir = store.session_dir if store is not None else None
        if not sid:
            return
        loaded = _file_history_load(str(self._cwd), sid, session_dir=session_dir)
        self._file_history = (
            loaded
            if loaded is not None
            else FileHistoryState(
                session_id=sid,
                cwd=str(self._cwd),
                session_dir=session_dir,
            )
        )

    def on_before_tool_execute(self, tool_name: str, tool_input: dict[str, Any]) -> None:
        """工具执行前回调：备份即将被修改的文件（copy-on-write）。

        供主引擎和子 agent 共用：子 agent 通过 QueryContext 继承此回调，
        其文件修改也会备份到主 engine 的 file_history，确保 rewind 能覆盖
        子 agent 的修改。

        Args:
            tool_name: 工具名称
            tool_input: 工具输入参数
        """
        if self._file_history is None:
            return
        # 跳过只读工具（如 grep、glob），它们不会修改文件
        tool = self._tool_registry.get(tool_name)
        if tool is not None:
            try:
                parsed_input = tool.input_model.model_validate(tool_input)
                if tool.is_read_only(parsed_input):
                    return
            except ValidationError:
                pass
        for fpath in self._extract_file_paths(tool_name, tool_input):
            track_edit(self._file_history, fpath)

    def _extract_file_paths(self, tool_name: str, tool_input: dict[str, Any]) -> list[str]:
        """从工具输入中提取文件路径。"""
        path_keys = ("path", "file_path", "notebook_path")
        paths = []
        for key in path_keys:
            if key in tool_input and isinstance(tool_input[key], str):
                paths.append(tool_input[key])
        return paths

    def has_pending_continuation(self) -> bool:
        """当对话以等待后续模型轮次的工具结果结束时返回True。

        用于检查是否有待续的工具调用需要继续执行。

        Returns:
            bool: 是否有待续的继续
        """
        if not self._messages:
            return False
        last = self._messages[-1]
        if last.role != "user":
            return False
        if not any(isinstance(block, ToolResultBlock) for block in last.content):
            return False
        for msg in reversed(self._messages[:-1]):
            if msg.role != "assistant":
                continue
            return bool(msg.tool_uses)
        return False

    async def submit_message(
        self, prompt: str, *, slash_context: str = "", slash_references: SlashReferences | None = None,
        images: list[ImageAttachment] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """追加用户消息并执行查询循环。

        Args:
            prompt: 用户输入原文（供引用解析、钩子和转录使用）
            slash_context: 本次显式激活的资源正文与位置

        Yields:
            StreamEvent: 流式事件

        使用示例：
            >>> async for event in engine.submit_message("你好"):
            ...     print(event)
        """
        # system_prompt 不再持久化：system_prompt 不含 tools 描述，
        # hash 无法完整代表系统级开销变化。改为每轮反推自校正
        # （update_from_usage 无条件覆盖），resume 后用持久化的 overhead
        # 值显示，第一轮 API 调用后用实测值覆盖。
        # append checkpoint 到 JSONL（替代旧 push_checkpoint）
        checkpoint_id = 0
        if self._checkpoint_store is not None:
            checkpoint_id = await self._checkpoint_store.append_checkpoint()
        # 初始化文件历史状态（load 优先，无则新建）
        # 会话目录以 checkpoint_store 为唯一权威（session_id/session_dir
        # 均由 store 派生），file_history.json 与 context.jsonl 必然同目录，
        # 不再依赖 runtime 手动同步 session_id。
        self._ensure_file_history()

        # 解析 @ 会话提及（跨会话只读快照）：用户消息保持规范提及文本
        # @[label](illusion-session:<id>) 原样入库（输入框/重放转录/与
        # context.jsonl 一致），紧随注入一条源会话快照消息（不可信背景
        # 上下文，捕获时点定稿并持久化，重放一致）。读取失败仅记录日志，
        # 不阻断消息提交。
        snapshot_text: str | None = None
        try:
            from illusion.services.session_reference import resolve_session_references
            prompt, snapshot_text = await resolve_session_references(
                prompt,
                current_session_id=self._session_id,
                current_cwd=str(self._cwd),
            )
        except Exception:
            logger.exception("解析会话提及失败")

        # 一条真实用户消息、一个 checkpoint。资源和原文分块，恢复后继续使用
        # 提交时捕获的正文；重放、回填和 @ 引用读取的仍是普通文本块。
        user_message = ConversationMessage.from_user_text(prompt, slash_references=slash_references)
        if images:
            user_message.content.extend(image.to_media_block() for image in images)
        if slash_context:
            user_message.content.append(SlashResourceBlock(text="\n\n" + slash_context))
        self._messages.append(user_message)
        if self._checkpoint_store is not None:
            await self._checkpoint_store.append_message(user_message)

        # 注入会话引用快照（紧随直接消息的第二条 user 消息，
        # 一次性捕获，此后不可变）
        if snapshot_text is not None:
            self._messages.append(ConversationMessage.from_user_text(snapshot_text))
            if self._checkpoint_store is not None:
                await self._checkpoint_store.append_message(self._messages[-1])

        # 执行 UserPromptSubmit 钩子
        if self._hook_executor is not None:
            ups_result = await self._hook_executor.execute(
                HookEvent.USER_PROMPT_SUBMIT,
                {"prompt": prompt},
            )
            # 阻止处理
            if ups_result.blocked:
                from illusion.hooks.utils import wrap_in_system_reminder
                error_msg = ups_result.reason or "UserPromptSubmit hook blocked"
                self._messages.append(ConversationMessage.from_user_text(
                    wrap_in_system_reminder(f"Hook blocked: {error_msg}")
                ))
                return
            # preventContinuation
            if ups_result.prevent_continuation:
                return
            # 注入 additionalContext
            for ctx in ups_result.additional_contexts:
                if ctx:
                    from illusion.hooks.utils import wrap_in_system_reminder
                    self._messages.append(ConversationMessage.from_user_text(
                        wrap_in_system_reminder(ctx)
                    ))

        # 为这条用户消息创建文件历史快照（用消息列表长度作为 ID）
        # 仅当 file_history 已初始化（session_id 可用）时才创建快照
        if self._file_history is not None:
            make_snapshot(self._file_history, str(len(self._messages)), checkpoint_id)

        # 文件历史回调：工具执行前备份文件（使用方法，供子 agent 继承复用）
        context = self._build_query_context()
        # 记录循环前的消息数量，用于循环结束后持久化新增消息
        # run_query 内部会直接 append assistant/tool 消息到 self._messages，
        # 这些消息必须持久化，否则 resume 后只看到用户消息，丢失 LLM 回复
        messages_before = len(self._messages)
        turn_started = time.monotonic()
        turn_tokens = 0
        budget_limited = False
        try:
            async for event, usage in run_query(context, self._messages):
                if usage is not None:
                    turn_tokens += usage.total_tokens
                    await self._track_usage(usage)
                yield event
        finally:
            await self._persist_checkpoint_after_run(context, messages_before)
            budget_limited = await self._record_goal_turn_usage(
                turn_tokens, time.monotonic() - turn_started
            )
        # 同步工具导致的 CWD 变更（如 enter/exit_worktree）
        if context.cwd != self._cwd:
            self._cwd = context.cwd
        if budget_limited:
            yield GoalStatusEvent(kind="budget_limited")

        # 记忆强化
        # 1. 首次回合触发 Auto Dream 会话计数/整合检查
        # 2. 每轮回合结束后调度后台记忆提取（不阻塞主循环）
        try:
            from illusion.memory.auto_dream import record_session_start
            from illusion.memory.extract import maybe_schedule_extract

            if not getattr(self, "_dream_checked", False):
                self._dream_checked = True
                record_session_start(self)
            maybe_schedule_extract(self)
        except Exception:
            logger.exception("Memory reinforcement scheduling failed")

        # 会话自动标题：回合结束后后台生成简洁标题（不阻塞主循环）
        try:
            from illusion.title.auto_title import maybe_schedule_title

            maybe_schedule_title(self)
        except Exception:
            logger.exception("Auto title scheduling failed")

    def _prepare_execution_environment(self, cwd: Path, session_id: str) -> _ExecutionEnvironment:
        """准备独立的目录环境；全部构建成功前不修改当前引擎。"""
        import copy

        from illusion.config.settings import load_settings
        from illusion.hooks.loader import load_hook_registry
        from illusion.plugins.loader import load_plugins
        from illusion.prompts import build_runtime_system_prompt
        from illusion.tools.agent_tool import AgentTool

        destination = cwd.resolve()
        if not destination.is_dir():
            raise ValueError(f"Execution directory is unavailable: {destination}")
        checker = self._permission_checker.for_working_directory(destination)
        settings = load_settings()
        registry = ToolRegistry()
        for tool in self._tool_registry.list_tools():
            registry.register(AgentTool(str(destination)) if tool.name == "agent" else tool)
        executor = None
        if self._hook_executor is not None:
            executor = copy.copy(self._hook_executor)
            executor._context = copy.copy(executor._context)
            executor._context.cwd = destination
            executor._context.session_id = session_id
            executor.update_registry(load_hook_registry(settings, load_plugins(settings, str(destination)), str(destination)))
        last_user = next((m.text for m in reversed(self._messages) if m.is_user_submission and m.text.strip()), None)
        prompt = build_runtime_system_prompt(
            settings, cwd=str(destination), latest_user_prompt=last_user,
            permission_mode=checker.effective_mode, plan_session_id=session_id or None,
        )
        return _ExecutionEnvironment(destination, checker, registry, executor, prompt)

    def _commit_execution_environment(self, environment: _ExecutionEnvironment) -> None:
        """无 await 地提交目录、权限、工具、钩子和提示词，随后清除读缓存。"""
        self._cwd = environment.cwd
        self._permission_checker = environment.checker
        self._tool_registry = environment.registry
        self._hook_executor = environment.hooks
        self._system_prompt = environment.prompt
        # 工具目录可能随目录/工作树切换变化，工具定义估算缓存需要失效。
        self._tools_tokens_cache = None
        self._file_state_cache.clear()

    def _release_execution_worktree(self) -> None:
        """释放当前会话 lease，保留目录、分支和持久会话位置。"""
        from illusion.swarm.worktree import release_worktree, session_worktree
        info = session_worktree(self._tool_metadata)
        if info is not None:
            release_worktree(info.path, info.owner_id)
            # 清除本实例的运行时持有状态，重复 close 不能释放重建实例的新 lease。
            self._tool_metadata.pop("worktree_session", None)

    def _reset_execution_directory(self, session_id: str) -> None:
        """切换会话时完整返回工作区环境，不沿用旧工作树的权限与钩子。"""
        if self._cwd == self._workspace_cwd and "worktree_session" not in self._tool_metadata:
            return
        environment = self._prepare_execution_environment(self._workspace_cwd, session_id)
        self._release_execution_worktree()
        self._commit_execution_environment(environment)
        self._tool_metadata.pop("worktree_session", None)

    async def _change_execution_directory(
        self, cwd: Path, worktree: dict[str, Any] | None, action: DirectoryAction | None = None,
    ) -> None:
        """准备新环境和持久位置，再执行退出动作，成功后原子提交引用。

        环境或钩子构建失败时不删除工作树；动作失败则恢复持久位置，当前
        引擎及查询仍使用完整旧环境。只有成功提交后才让后续工具使用新目录。
        """
        import json

        from illusion.utils.atomic_write import atomic_write_text

        environment = self._prepare_execution_environment(cwd, self._session_id)
        if environment.hooks is not None:
            result = await environment.hooks.execute(
                HookEvent.CWD_CHANGED, {"cwd": str(environment.cwd), "old_cwd": str(self._cwd)},
            )
            if result.blocked:
                raise ValueError(result.reason or "CwdChanged hook blocked the directory change")
        store = self._checkpoint_store
        path = store.session_dir / "worktree.json" if store is not None else None
        previous = None
        if path is not None:
            try:
                previous = await asyncio.to_thread(path.read_text, encoding="utf-8")
            except FileNotFoundError:
                pass
            if worktree is None:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            else:
                await asyncio.to_thread(atomic_write_text, path, json.dumps(worktree))
        try:
            if action is not None:
                await action()
        except BaseException:
            if path is not None:
                if previous is None:
                    await asyncio.to_thread(path.unlink, missing_ok=True)
                else:
                    await asyncio.to_thread(atomic_write_text, path, previous)
            raise
        self._commit_execution_environment(environment)
        if worktree is None:
            self._tool_metadata.pop("worktree_session", None)
        else:
            self._tool_metadata["worktree_session"] = worktree
        self._worktree_restore_session = self._session_id

    async def restore_worktree_directory(self) -> None:
        """恢复会话上次所在的工作树目录（每个会话只尝试一次）。

        恢复前重新校验所有权记录、占用者、git 注册关系与分支；任一项不通过
        都保持在工作区目录并记录告警，绝不擅自接管或删除。无记录时直接返回。
        """
        import json

        from illusion.swarm.worktree import WorktreeInfo, WorktreeManager, release_worktree

        store = self._checkpoint_store
        if store is None or self._worktree_restore_session == self._session_id:
            return
        self._worktree_restore_session = self._session_id
        path = store.session_dir / "worktree.json"
        try:
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
        except FileNotFoundError:
            return
        info = None
        acquired = False
        try:
            info = WorktreeInfo.from_dict(json.loads(raw))
            if info.owner_id != self._session_id:
                raise ValueError("Worktree belongs to another session")
            await WorktreeManager(info.path.parent).restore_worktree(info)
            acquired = True
            await self._change_execution_directory(info.path, info.to_dict())
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            logger.warning("Cannot restore managed worktree; preserving the recorded directory", exc_info=True)
            if acquired and info is not None:
                release_worktree(info.path, info.owner_id)
        except BaseException:
            if acquired and info is not None:
                release_worktree(info.path, info.owner_id)
            raise

    async def _on_execution_directory_changed(
        self, context: QueryContext, cwd: Path, state: dict[str, Any] | None, action: DirectoryAction | None = None,
    ) -> None:
        """工具切换执行目录后的回调：重建状态并把新引用同步回当前上下文。

        查询上下文在构建时持有提示词、检查器与注册表的快照；这里把重建后的
        引用写回，保证同一轮后续工具调用立即使用新目录对应的规则。
        """
        await self._change_execution_directory(cwd, state, action)
        context.cwd = self._cwd
        context.tool_registry = self._tool_registry
        context.permission_checker = self._permission_checker
        context.system_prompt = self._system_prompt
        context.hook_executor = self._hook_executor

    def _build_query_context(self, *, max_turns: int | None = None) -> QueryContext:
        """以引擎当前状态构建 QueryContext（三条执行路径共享）。"""
        return QueryContext(
            api_client=self._api_client,
            tool_registry=self._tool_registry,
            permission_checker=self._permission_checker,
            cwd=self._cwd,
            model=self._model,
            system_prompt=self._system_prompt,
            max_tokens=self._max_tokens,
            max_turns=max_turns if max_turns is not None else self._max_turns,
            permission_prompt=self._permission_prompt,
            ask_user_prompt=self._ask_user_prompt,
            plan_approval_prompt=self._plan_approval_prompt,
            print_mode=self._print_mode,
            sandbox_permission_prompt=self._sandbox_permission_prompt,
            hook_executor=self._hook_executor,
            tool_metadata=self._tool_metadata,
            effort=self._effort,
            # 提示缓存路由键（仅 Kimi 消费）：会话 ID 稳定前缀缓存命中
            prompt_cache_key=self._session_id or None,
            background_tracker=self._background_tracker,
            # idle 超时阈值：后台 agent 持续有活动（工具调用、文本生成）时
            # 主循环保持 busy；仅当 300s 无任何活动才退出 busy（agent 仍存活，
            # 下轮 handle_line 续接）。与前台 IDLE_TIMEOUT 一致。
            bg_agent_wait_timeout=300.0,
            compact_state=self._compact_state,
            last_api_usage=self._last_api_usage,
            last_api_usage_message_count=self._last_api_usage_message_count,
            estimate_ratio=self._estimate_ratio,
            context_baseline_tokens=(
                self._system_tools_tokens()
                + (estimate_tokens(self._system_prompt) if self._system_prompt else 0)
            ),
            on_compacted=self._on_conversation_compacted,
            on_before_tool_execute=self.on_before_tool_execute,
            on_cwd_changed=self._on_execution_directory_changed,
            file_state_cache=self._file_state_cache,
            # 当前模型媒体能力（惰性求值：查询开始时解析一次，跟随 /model set
            # 与 settings 变更；请求与工具层据此决定媒体块处理）
            capabilities=self._resolve_capabilities(),
            # 权限自动审批任务上下文：goal objective 优先，否则最近三条真实
            # user 消息（过滤口径与 turn_count 一致）
            task_context_provider=lambda: _collect_task_context(
                self._messages, self._goal_service
            ),
            progress_sink=getattr(self, "progress_sink", None),
        )


    async def _track_usage(self, usage: UsageSnapshot) -> None:
        """记录一次 API 调用用量：累加、快照、持久化。"""
        self._cost_tracker.add(usage)
        # 记录最后一次 API 调用的真实用量（含缓存分项）及消息数快照
        self._last_api_usage = usage
        self._last_api_usage_message_count = len(self._messages)
        # 用本次实测校准本地估算比例：系统提示、工具定义与消息一同参与比较，
        # 避免固定系数在不同 tokenizer 上系统性偏高或偏低。
        estimated_total = (
            estimate_conversation_tokens(self._messages)
            + self._system_tools_tokens()
            + (estimate_tokens(self._system_prompt) if self._system_prompt else 0)
        )
        self._estimate_ratio = update_estimate_ratio(
            self._estimate_ratio, usage.context_size, estimated_total
        )
        # 持久化累积 usage + 最后一次调用的单次分项
        # （单次分项用于 rewind/resume 后恢复 StatusBar 显示）
        if self._checkpoint_store is not None:
            await self._checkpoint_store.append_usage(
                input_tokens=self._cost_tracker.total.input_tokens,
                output_tokens=self._cost_tracker.total.output_tokens,
                cache_read_input_tokens=self._cost_tracker.total.cache_read_input_tokens,
                cache_creation_input_tokens=self._cost_tracker.total.cache_creation_input_tokens,
                last_usage=usage,
                last_message_count=len(self._messages),
            )

    async def _append_injected_user_message(self, text: str, *, slash_references: SlashReferences | None = None) -> None:
        """追加一条 harness 注入的 user 消息并持久化（goal 续跑）。"""
        message = ConversationMessage.from_user_text(text, slash_references=slash_references)
        self._messages.append(message)
        if self._checkpoint_store is not None:
            await self._checkpoint_store.append_message(message)

    async def record_goal_command(self, text: str) -> None:
        """将 /goal 命令原文作为真实 user 消息追加并持久化。

        命令本身由 handle_line 命令分支执行（不进 engine.messages），但
        /goal 创建目标时用户意图蕴含在命令原文里，需作为首条可见消息：
        - 前端实时转录与重放均按 user 消息渲染
        - 自动标题生成（_user_messages）能捕获它作为标题素材
        - 轮次统计 / 会话摘要 / rewind 将其视为真实一轮

        rewind 一致性：命令路径不经过 submit_message 的 checkpoint 边界，
        这里显式 append_checkpoint，使 rewind 能按轮次回退到 /goal 之前
        （否则 checkpoints 只覆盖普通消息轮，回退会越过 /goal 直接删到
        第一条普通消息）。

        Args:
            text: 用户输入的 /goal 命令原文
        """
        if self._checkpoint_store is not None:
            await self._checkpoint_store.append_checkpoint()
        await self._append_injected_user_message(text, slash_references={})
        await self._flush_goal_state(force=True)

    async def _flush_goal_state(self, *, force: bool = False) -> None:
        """将 goal 状态以 last-wins 行写入 checkpoint。

        压缩会重建 context.jsonl（rebuild_after_compact 丢弃非消息行），
        因此压缩后即使无变更也强制补写一次。
        """
        service = self._goal_service
        if service is None or self._checkpoint_store is None:
            return
        if service.dirty or force:
            await self._checkpoint_store.append_goal(service.persisted_state())

    async def flush_goal_state(self) -> None:
        """公开的目标状态落盘入口（命令/UI 操作后调用）。"""
        await self._flush_goal_state(force=True)

    async def _record_goal_turn_usage(self, tokens: int, duration_seconds: float) -> bool:
        """将本轮用量计入 active goal；返回本轮是否触发 budget_limited。"""
        service = self._goal_service
        if service is None or service.record is None:
            return False
        if service.record.status != "active":
            return False
        service.record_turn_usage(tokens=tokens, duration_seconds=duration_seconds)
        limited = str(service.record.status) == "budget_limited"
        await self._flush_goal_state(force=True)
        return limited

    def _is_plan_mode(self) -> bool:
        checker = getattr(self, "_permission_checker", None)
        return getattr(checker, "effective_mode", None) == PermissionMode.PLAN

    def can_prepare_goal_continuation(self) -> bool:
        """同步判断当前是否具备 goal 自动续跑条件（不触发完成验证）。

        与 prepare_goal_continuation 的前置检查共用同一判定；供会话
        驱动器在可能耗时的验证前预判自动工作类型。
        """
        service = self._goal_service
        if service is None or service.record is None:
            return False
        record = service.record
        if record.status != "active":
            return False
        if self._is_plan_mode():
            return False
        tracker = self._background_tracker
        return not (
            tracker is not None
            and (tracker.has_pending() or tracker.has_completions())
        )

    async def prepare_goal_continuation(self) -> GoalDecision | None:
        """检查 active goal 并准备下一轮自动续跑。

        返回 GoalDecision：prompt 非空表示存在续跑回合；prompt 为空时
        event 可能携带完成/暂停/超预算状态事件；无目标或需推迟时返回 None。
        """
        if not self.can_prepare_goal_continuation():
            return None
        service = self._goal_service
        assert service is not None
        record = service.record
        assert record is not None
        tracker = self._background_tracker
        block_reason = service.continuation_block_reason()
        if block_reason == "budget":
            service.mark_budget_limited()
            await self._flush_goal_state(force=True)
            return GoalDecision(event=GoalStatusEvent(kind="budget_limited"))
        if block_reason == "round_limit":
            service.pause(PAUSE_REASON_ROUND_LIMIT)
            await self._flush_goal_state(force=True)
            return GoalDecision(event=GoalStatusEvent(kind="paused", reason=PAUSE_REASON_ROUND_LIMIT))
        # 新建/刚恢复且尚未产生任何目标工作：先跑第一轮工作，结束后再验证。
        # 避免目标刚创建就必然失败一次验证，也缩短启动等待。
        if record.continuations == 0 and record.last_verification is None:
            iteration = service.admit_continuation()
            prompt = render_goal_continuation_prompt(record)
            await self._flush_goal_state(force=True)
            return GoalDecision(
                prompt=prompt,
                event=GoalStatusEvent(kind="continued", iteration=iteration),
            )
        objective_before = record.objective
        verification, usage = await verify_goal_completion(self, record)
        if usage is not None:
            await self._track_usage(usage)
        # 验证期间用户可能 pause/clear/replace/edit，或切换了 goal 服务：
        # 旧验证结果只对发起时的目标有效，否则会完成/续跑错误目标。
        if (
            self._goal_service is not service
            or service.record is not record
            or record.status != "active"
            or record.objective != objective_before
            or self._is_plan_mode()
            or (
                tracker is not None
                and (tracker.has_pending() or tracker.has_completions())
            )
        ):
            return None
        service.set_verification(verification)
        if verification.passed:
            service.complete()
            await self._flush_goal_state(force=True)
            return GoalDecision(event=GoalStatusEvent(kind="completed", reason=verification.reason))
        if not verification.next_action:
            service.pause(PAUSE_REASON_VERIFICATION_FAILED)
            await self._flush_goal_state(force=True)
            return GoalDecision(
                event=GoalStatusEvent(
                    kind="paused",
                    reason=PAUSE_REASON_VERIFICATION_FAILED,
                    message=verification.reason,
                )
            )
        iteration = service.admit_continuation()
        prompt = render_goal_continuation_prompt(record, verification)
        await self._flush_goal_state(force=True)
        return GoalDecision(
            prompt=prompt,
            event=GoalStatusEvent(kind="continued", iteration=iteration),
        )

    async def continue_goal_turn(self, prompt: str) -> AsyncIterator[StreamEvent]:
        """执行一轮 goal 自动续跑：注入 model-only 消息并运行查询循环。"""
        self._ensure_file_history()
        if self._file_history is not None and not self._file_history.snapshots:
            checkpoint_id = (
                max(0, self._checkpoint_store.next_checkpoint_id - 1)
                if self._checkpoint_store is not None
                else 0
            )
            make_snapshot(self._file_history, str(len(self._messages)), checkpoint_id)
        await self._append_injected_user_message(prompt)
        context = self._build_query_context()
        messages_before = len(self._messages)
        turn_started = time.monotonic()
        turn_tokens = 0
        budget_limited = False
        try:
            async for event, usage in run_query(context, self._messages):
                if usage is not None:
                    turn_tokens += usage.total_tokens
                    await self._track_usage(usage)
                yield event
        finally:
            await self._persist_checkpoint_after_run(context, messages_before)
            budget_limited = await self._record_goal_turn_usage(
                turn_tokens, time.monotonic() - turn_started
            )
        if context.cwd != self._cwd:
            self._cwd = context.cwd
        if budget_limited:
            yield GoalStatusEvent(kind="budget_limited")

    async def _persist_checkpoint_after_run(
        self, context: QueryContext, messages_before: int
    ) -> None:
        """run_query 结束后同步 checkpoint。

        压缩是不可逆操作：若 run_query 内发生过压缩，重建 checkpoint
        为压缩后的消息（否则 resume/rewind 会恢复到压缩前的完整历史）；
        否则追加 run_query 期间新增的消息。压缩后若有后续 API 调用，
        保留其真实单次分项，resume 后状态栏立即恢复；若无（last_usage
        仍是压缩前旧值），回退估算。

        Args:
            context: 本次 run_query 的 QueryContext
            messages_before: run_query 开始时的消息数
        """
        # 同步压缩后的消息列表（full compact 后 messages 指向新列表）
        if context.final_messages is not None and context.final_messages is not self._messages:
            self._messages = context.final_messages
        if self._checkpoint_store is None:
            return
        if context.compacted:
            # 压缩后是否有后续 API 调用：有则保留其真实单次分项
            if (
                self._last_api_usage is not None
                and self._last_api_usage_message_count
                >= context.compacted_message_count
            ):
                last_usage = self._last_api_usage
                last_count = self._last_api_usage_message_count
            else:
                last_usage = None
                last_count = 0
            await self._checkpoint_store.rebuild_after_compact(
                self._messages,
                usage_input=self._cost_tracker.total.input_tokens,
                usage_output=self._cost_tracker.total.output_tokens,
                usage_cache_read=self._cost_tracker.total.cache_read_input_tokens,
                usage_cache_creation=self._cost_tracker.total.cache_creation_input_tokens,
                last_usage=last_usage,
                last_message_count=last_count,
            )
        else:
            # 持久化 run_query 期间新增的所有消息（assistant 回复、tool 结果、
            # hook 注入的 user 消息等）。使用 finally 确保即使异常/中断也能
            # 保存已生成的消息，避免 resume 后对话历史缺失。
            for msg in self._messages[messages_before:]:
                await self._checkpoint_store.append_message(msg)
        # goal 状态落盘：压缩重建会丢弃非消息行，需强制补写
        await self._flush_goal_state(force=context.compacted)

    async def continue_pending(self, *, max_turns: int | None = None) -> AsyncIterator[StreamEvent]:
        """继续被中断的工具循环，而不追加新的用户消息。

        用于恢复之前因工具执行而中断的对话。

        Args:
            max_turns: 轮次数（可选，默认使用引擎设置）

        Yields:
            StreamEvent: 流式事件
        """
        context = self._build_query_context(
            max_turns=max_turns if max_turns is not None else self._max_turns
        )
        # 记录循环前的消息数量，用于循环结束后持久化新增消息
        # continue_pending 不 append checkpoint，但 run_query 内部仍会
        # append assistant/tool 消息，需要持久化以支持 resume
        messages_before = len(self._messages)
        turn_started = time.monotonic()
        turn_tokens = 0
        budget_limited = False
        try:
            async for event, usage in run_query(context, self._messages):
                if usage is not None:
                    turn_tokens += usage.total_tokens
                    await self._track_usage(usage)
                yield event
        finally:
            await self._persist_checkpoint_after_run(context, messages_before)
            budget_limited = await self._record_goal_turn_usage(
                turn_tokens, time.monotonic() - turn_started
            )
        # 同步工具导致的 CWD 变更（如 enter/exit_worktree）
        if context.cwd != self._cwd:
            self._cwd = context.cwd
        if budget_limited:
            yield GoalStatusEvent(kind="budget_limited")

    async def process_background_completions(self) -> AsyncIterator[StreamEvent]:
        """处理积压的后台完成通知（自动进入 busy），不新增用户输入。

        主循环空闲期间（如后台任务等待的 idle 超时或用户主动退出）后台任务
        完成时，通知堆积在 BackgroundWorkTracker。本方法先 drain 这些通知
        注入为 user 消息，再让模型继续处理；期间若又派发新后台任务，
        run_query 的 wait_for_completion 保持原有续接语义。

        Yields:
            StreamEvent: 流式事件
        """
        context = self._build_query_context()
        # 记录循环前的消息数量，用于循环结束后持久化新增消息
        # process_background_completions 不 append checkpoint，run_query 内部
        # 注入的通知与 assistant/tool 消息由 _persist_checkpoint_after_run 兜底持久化
        messages_before = len(self._messages)
        turn_started = time.monotonic()
        turn_tokens = 0
        budget_limited = False
        try:
            async for event, usage in run_query(context, self._messages, bg_auto_drain=True):
                if usage is not None:
                    turn_tokens += usage.total_tokens
                    await self._track_usage(usage)
                yield event
        finally:
            await self._persist_checkpoint_after_run(context, messages_before)
            budget_limited = await self._record_goal_turn_usage(
                turn_tokens, time.monotonic() - turn_started
            )
        # 同步工具导致的 CWD 变更（如 enter/exit_worktree）
        if context.cwd != self._cwd:
            self._cwd = context.cwd
        if budget_limited:
            yield GoalStatusEvent(kind="budget_limited")
