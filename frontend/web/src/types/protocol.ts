/**
 * @fileoverview 前后端通信协议类型定义
 *
 * 与 src/illusion/ui/protocol.py 中的模型一一对应。
 * 定义了 Web 前端与后端之间通信所使用的所有数据类型。
 *
 * @module protocol
 */

// ---- 转录项 ----

/**
 * 转录项接口
 *
 * 表示对话中的一个消息项，可以是用户消息、助手回复、工具调用等。
 */
export interface ImageAttachment {
  id: string;
  filename: string;
  mime: 'image/png' | 'image/jpeg' | 'image/gif' | 'image/webp';
  data: string;
  size: number;
}

export interface UserSubmission {
  text: string;
  images: ImageAttachment[];
}

/** 待发送队列项（任务运行中提交的消息，不含图片 base64 数据） */
export interface QueuedInputItem {
  id: string;
  text: string;
  /** 提交方客户端生成的请求 ID（用于多客户端场景识别本端入队项） */
  request_id?: string;
  images: { id: string; filename: string; mime: string; size: number }[];
}

/** 待发送队列操作类型 */
export type QueueAction = 'remove' | 'send_now';

export interface TranscriptItem {
  /**
   * 消息角色类型：
   * - 'system': 系统消息
   * - 'user': 用户消息
   * - 'assistant': 助手回复
   * - 'tool': 工具调用
   * - 'tool_result': 工具执行结果
   * - 'log': 日志消息
   * - 'plan': 计划内容
   */
  role: 'system' | 'user' | 'assistant' | 'tool' | 'tool_result' | 'log' | 'plan';
  /** 消息文本内容 */
  text: string;
  images?: ImageAttachment[];
  /** 该条 user 消息实际调用的原文 token。空表表示无命中，老会话可以没有此字段。 */
  slash_references?: Record<string, 'skill' | 'command'>;
  /** 工具名称（仅在 role 为 'tool' 或 'tool_result' 时存在） */
  tool_name?: string;
  /** 工具输入参数（仅在 role 为 'tool' 时存在） */
  tool_input?: Record<string, unknown>;
  /** 是否为错误消息（仅在 role 为 'tool_result' 时存在） */
  is_error?: boolean;
  /** 助手的思考/推理过程（仅在 role 为 'assistant' 时存在） */
  reasoning?: string;
  /** 工具调用的唯一标识符（仅在 role 为 'tool' 或 'tool_result' 时存在） */
  tool_use_id?: string;
  /** 工具执行期间的流式进度消息（仅在 role 为 'tool_result' 时存在，
   *  由前端在 tool_completed 时从 pending 状态转移保留——agent 子任务的
   *  思考过程在完成后折叠展示，不随 pending 移除而丢失） */
  progress_messages?: Array<{message: string; type?: string}>;
  /** 命令产物标记：命令选择器产生的转录（如 /compact 压缩历史），非真实用户输入 */
  is_command?: boolean;
  /** 流式工具锚点的原始 wire tool_use_id（本地临时 id 时用于结果对账） */
  sourceToolId?: string;
  /** 工具结构化输出（tool_completed 携带；变更工具含增减行数等统计） */
  structured_output?: Record<string, unknown>;
  /** 附带媒体（可选；browser_screenshot 等工具的截图，聊天工具卡片渲染） */
  media?: { mime: string; data: string };
}

// ---- 任务快照 ----

/**
 * 任务快照接口
 *
 * 表示后台任务的当前状态快照。
 */
export interface TaskSnapshot {
  /** 任务唯一标识符 */
  id: string;
  /** 任务类型 */
  type: string;
  /** 任务状态 */
  status: string;
  /** 任务描述 */
  description: string;
  /** 任务元数据 */
  metadata: Record<string, string>;
}

// ---- 选择 / 模态框 ----

/**
 * 选择选项接口
 *
 * 用于选择模态对话框中的单个选项。
 */
export interface SelectOption {
  /** 选项值（提交到后端的值） */
  value: string;
  /** 选项显示标签 */
  label: string;
  /** 选项描述（可选） */
  description?: string;
  /** 是否为当前活跃选项（可选） */
  active?: boolean;
}

/**
 * 选择请求载荷接口
 *
 * 后端发送到前端的选择请求，用于显示选择模态对话框。
 */
export interface SelectRequestPayload {
  /** 对话框标题 */
  title: string;
  /** 关联的命令名称 */
  command: string;
  /** 可选项列表 */
  options: SelectOption[];
}

/**
 * 待处理工具调用接口
 *
 * 表示一个已经开始但尚未完成的工具调用。
 */
export interface PendingToolCall {
  /** 工具名称 */
  tool_name: string;
  /** 工具调用的唯一标识符 */
  tool_use_id: string;
  /** 工具输入参数（可选） */
  tool_input?: Record<string, unknown>;
  /** 流式进度消息列表（可选，由 tool_progress 事件累积；message 为内容，type 为进度类型） */
  progressMessages?: Array<{message: string; type?: string}>;
}

/**
 * 待办事项快照接口
 *
 * 表示单个待办事项的当前状态。
 */
export interface TodoItemSnapshot {
  /** 待办事项内容 */
  content: string;
  /** 待办事项状态：'pending'（待处理）、'in_progress'（进行中）、'completed'（已完成） */
  status: string;
  /** 当前活动形式描述（如 "正在编写代码"） */
  activeForm: string;
}

/**
 * MCP 服务器快照接口
 *
 * 表示 MCP（Model Context Protocol）服务器的当前状态快照。
 */
export interface McpServerSnapshot {
  /** 服务器名称 */
  name: string;
  /** 服务器状态（如 'connected', 'disconnected' 等） */
  state: string;
  /** 状态详情（可选） */
  detail?: string;
  /** 传输协议类型（可选，如 'stdio', 'sse' 等） */
  transport?: string;
  /** 是否已配置认证（可选） */
  auth_configured?: boolean;
  /** 可用工具数量（可选） */
  tool_count?: number;
  /** 可用资源数量（可选） */
  resource_count?: number;
  /** 配置作用域（可选：'user' 用户级 / 'project' 项目级 / 'plugin' 插件命名空间） */
  scope?: string;
  /** 配置类型（可选：'stdio' / 'http' / 'sse'） */
  type?: string;
  /** 是否启用（含禁用项的全量清单回显；缺省视为启用） */
  enabled?: boolean;
  /** 声明该服务器的配置文件绝对路径（settings.json / mcp.json / 插件清单） */
  path?: string | null;
}

/**
 * 群体协作者快照接口
 *
 * 表示群体协作模式中的一个协作者的当前状态。
 */
export interface SwarmTeammateSnapshot {
  /** 协作者唯一标识符 */
  id: string;
  /** 协作者名称 */
  name: string;
  /** 协作者状态：'running'（运行中）、'idle'（空闲）、'done'（完成）、'error'（错误） */
  status: string;
}

/**
 * 群体协作通知快照接口
 *
 * 表示群体协作模式中的一个通知消息。
 */
export interface SwarmNotificationSnapshot {
  /** 通知消息内容 */
  message: string;
  /** 通知时间戳（Unix 时间戳，毫秒，可选） */
  timestamp?: number;
}

/**
 * 技能快照接口
 *
 * 表示一个可用的技能。
 */
export interface SkillSnapshot {
  /** 技能名称 */
  name: string;
  /** 技能描述 */
  description: string;
  /** 技能来源：'project'（项目级）、'user'（用户级）、'builtin'（内置）、'plugin'（插件） */
  source: string;
  /** 条目类别：'skill'（真技能）| 'command'（插件斜杠命令）；缺省视为技能 */
  kind?: string;
  /** 启停写入的存储作用域：'user'（settings.json）| 'project'（permissions.json） */
  scope?: string;
  /** 是否启用（含禁用项的全量清单回显；缺省视为启用） */
  enabled?: boolean;
  /** 定义文件绝对路径（SKILL.md / 命令 md），点击在预览面板打开 */
  path?: string | null;
}

/**
 * 钩子条目接口
 *
 * web_resources 推送的单个钩子声明（settings.hooks / 本地 JSON / 插件
 * 的合并视图，含禁用项；enabled 为事件级粒度）。
 */
export interface HookEntry {
  /** 钩子事件名（HookEvent 字符串，如 PreToolUse） */
  event: string;
  /** 工具名匹配器（空串表示匹配全部） */
  matcher: string;
  /** 钩子类型（command/prompt 等） */
  type: string;
  /** 钩子详情（命令/提示词/URL） */
  detail: string;
  /** 来源：'user'（用户级）、'project'（项目级）、'plugin'（插件） */
  source: string;
  /** 启停写入的存储作用域：'user' | 'project'（插件按安装作用域归属） */
  scope?: string;
  /** 是否启用（事件级开关 + 内联 enabled 综合） */
  enabled: boolean;
  /** 是否被声明内联禁用（enabled:false 写死在声明里，需改配置文件） */
  inline_disabled?: boolean;
}

/**
 * 插件快照接口
 *
 * 表示一个已安装的插件。
 */
export interface PluginSnapshot {
  /** 安装来源，内置插件安装在用户配置根。 */
  scope?: 'user' | 'project';
  /** 此安装提供宿主的内置浏览器，关闭时也保留该标记。 */
  is_builtin_browser?: boolean;
  /** 插件名称 */
  name: string;
  /** 插件描述 */
  description: string;
  /** 是否已启用 */
  enabled: boolean;
  /** 技能数量 */
  skill_count: number;
  /** MCP 服务器数量 */
  mcp_count: number;
  /** 命令数量 */
  command_count: number;
  /** 代理定义数量 */
  agent_count?: number;
  /** 插件清单绝对路径（plugin.json），点击在预览面板打开 */
  path?: string | null;
}

/**
 * 规则快照接口
 *
 * 表示一个已加载的规则。
 */
export interface RuleSnapshot {
  /** 规则名称 */
  name: string;
  /** 规则来源：'project'（项目级）、'user'（用户级）、'builtin'（内置） */
  source: string;
  /** 是否启用（含禁用项的全量清单回显；缺省视为启用） */
  enabled?: boolean;
  /** 规则文件绝对路径（.illusion/rules/*.md），点击在预览面板打开 */
  path?: string | null;
}

/**
 * 代理（子代理定义）快照接口
 *
 * web_resources 推送的单个代理条目（内置 + 用户级 + 项目级 + 插件的合并视图）。
 */
export interface AgentSnapshot {
  /** 代理名称 */
  name: string;
  /** 使用时机描述 */
  description: string;
  /** 来源：'builtin'（内置）、'user'（用户级）、'plugin'（插件） */
  source: string;
  /** UI 颜色名（可选，AGENT_COLORS 之一） */
  color?: string | null;
  /** 模型覆盖（可选，null 表示继承默认） */
  model?: string | null;
  /** 是否启用（用户级禁用列表回显；缺省视为启用） */
  enabled?: boolean;
}

/**
 * 智能体与任务条目接口
 *
 * web_agent_tasks 推送的单个条目（agent 启动回执 + task-notification）。
 */
export interface AgentTaskItem {
  /** 条目 ID（agent 或后台任务 ID，可传给 /agent 查摘要） */
  id: string;
  /** 展示标题（agent 的 description/name 或任务名） */
  title: string;
  /** 类型：'agent'（智能体）| 'task'（任务） */
  type: 'agent' | 'task';
  /** 状态：completed / failed / 运行中等原始状态 */
  status: string;
  /** 摘要（截断到 160 字） */
  summary: string;
  /** 后端确认该任务仍可取消（历史记录无此字段） */
  can_stop?: boolean;
  execution?: 'background';
  termination_reason?: string | null;
  /** 右栏执行详情关联的工具调用 ID（仅 agent） */
  tool_use_id?: string;
}

/**
 * 后台任务详情载荷（web_task_output 事件携带）
 *
 * 右栏任务卡片的唯一数据源：状态/命令/输出尾部。内存任务优先，
 * 历史任务回退 transcript 通知与任务日志尾部。
 */
export interface TaskOutputPayload {
  task_id: string;
  /** 展示标题（任务名或启动命令摘要） */
  title: string;
  /** 后端任务类型（local_bash / in_process_agent / ...） */
  task_type: string;
  /** 原始状态（completed / failed / killed / running / pending） */
  status: string;
  /** 是否仍在运行 */
  running?: boolean;
  /** 启动命令（历史任务可能缺失） */
  command?: string | null;
  exit_code?: number | null;
  termination_reason?: string | null;
  termination_detail?: string | null;
  /** 输出正文：shell 日志读取尾部（最多 12000 字节），agent 结果原样返回 */
  output: string;
  /** 输出是否被截断（只保留尾部） */
  truncated?: boolean;
  /** 数据来源：live=进程内任务管理器；history=transcript/日志回退 */
  source?: 'live' | 'history';
}

/**
 * 文件树节点接口
 *
 * web_file_tree 推送的单个目录条目（单层，前端按需逐层拉取）。
 */
export interface FileTreeNode {
  /** 条目名（不含路径） */
  name: string;
  /** 工作区内相对路径（/ 分隔） */
  path: string;
  /** 条目类型：'dir' | 'file' */
  kind: 'dir' | 'file';
  /** 文件字节大小（仅 file） */
  size?: number;
}

/** 当前工作区的可调用资源。名称（含插件命名空间）和类型来自资源注册表。 */
export interface SlashCommandEntry {
  name: string;
  kind: 'skill' | 'command';
  description: string;
  source?: string;
  accepts_short_name?: boolean;
}

/**
 * @ 提及补全候选接口
 *
 * web_file_mentions 推送的单个候选（仅名称/路径文本，不读内容）。
 */
export interface FileMentionCandidate {
  /** 工作区内相对路径（/ 分隔），或会话标题 */
  path: string;
  kind: 'dir' | 'file' | 'session';
  /** 会话描述「轮次 · 时间」 */
  description?: string;
  /** 源会话 ID（仅 session 类型，插入提及文本用） */
  sessionId?: string;
}

/**
 * 会话内修改文件条目接口
 *
 * web_session_files 推送的单个条目（会话文件区块数据源）。
 * 该列表独立于 Git 与工作区边界：可包含未纳入 Git 追踪、项目目录之外、
 * 无 Git 环境的文件（均可经 web_read_session_file 直接预览）。
 */
export interface SessionFileItem {
  /** 文件绝对路径（读取与安全校验的唯一键） */
  path: string;
  /** 展示路径（统一绝对路径，/ 分隔） */
  display: string;
  /** 修改该文件的工具名（如 edit_file / write_file） */
  tool: string;
}

/**
 * 轮次大纲条目接口
 *
 * web_restore_completed 的 turn_outline 携带的全量轮次摘要（含未载入
 * 轮次），左侧轮次导航据此提供预览与跳转。turn 与已载入轮次（本地
 * turns + firstLoadedTurn 偏移）共用同一 1-based 序号空间。
 */
export interface TurnOutlineEntry {
  /** 轮号（1-based，会话内全序） */
  turn: number;
  /** 该轮首条用户消息预览（后端折叠空白并截断） */
  prompt: string;
  /** 该轮最后一条助手回复预览（进行中/无回复为空串） */
  response: string;
}

/**
 * 历史轮次分页接口
 *
 * web_history 事件载荷：紧邻 before_turn 之前的一页轮次条目，前端
 * 前插到当前转录并更新 firstLoadedTurn。
 */
export interface WebHistoryPage {
  /** 该页条目（无更多历史或出错时为空数组） */
  items: TranscriptItem[];
  /** 该页起始轮号（1-based；无条目时为 null） */
  first_turn: number | null;
  /** 是否还有更早的轮次 */
  has_more: boolean;
  /** 会话总轮数（含未载入） */
  total_turns?: number;
  /** 出错信息（会话不存在/物化失败等） */
  error?: string;
}

/**
 * Git 变更文件接口
 *
 * web_git_status 推送的单个变更文件。
 */
export interface GitFileStatus {
  /** 工作区内相对路径 */
  path: string;
  /** 变更状态：'added' | 'modified' | 'deleted' | 'renamed' | 'untracked' | 'unmerged' */
  status: string;
  /** 是否已暂存 */
  staged: boolean;
  /** 重命名原始路径（仅 renamed） */
  orig_path?: string | null;
  /** 新增行数（可选，二进制/未跟踪为 null） */
  insertions?: number | null;
  /** 删除行数（可选） */
  deletions?: number | null;
}

/**
 * Git 状态快照接口
 *
 * web_git_status 推送的整份快照。
 */
export interface GitStatusSnapshot {
  /** 是否为 Git 仓库（false 时前端隐藏区块） */
  is_repo: boolean;
  /** 当前分支（分离 HEAD 时为短提交号） */
  branch?: string | null;
  /** 上游分支名（可选） */
  upstream?: string | null;
  /** 领先上游的提交数（可选） */
  ahead?: number | null;
  /** 落后上游的提交数（可选） */
  behind?: number | null;
  /** 变更文件列表 */
  files?: GitFileStatus[];
}

/**
 * 文件预览载荷接口
 *
 * web_file_content 推送的内容快照（error 非空表示读取失败）。
 */
export interface FileContentPayload {
  /** 工作区内相对路径，或任意绝对路径（预览列按路径打开外部文件） */
  path: string;
  /**
   * 视图/文件类型：'content' 文件当前内容（默认）| 'diff' 相对 HEAD 的变更 |
   * 'markdown' markdown 文档（渲染/源码双视图）| 'svg' 矢量图（双视图）|
   * 'image'/'video'/'audio'/'pdf'/'docx'/'pptx' 富文本二进制（data_b64 载荷）
   */
  kind?: 'content' | 'diff' | 'markdown' | 'svg' | 'image' | 'video' | 'audio' | 'pdf' | 'docx' | 'pptx';
  /** 文件内容（文本类；二进制为空串；diff 视图为 unified diff 文本） */
  content?: string;
  /** 是否为二进制文件（可渲染二进制同时携带 data_b64） */
  binary?: boolean;
  /** 文件字节大小 */
  size?: number;
  /** 是否因超过上限截断 */
  truncated?: boolean;
  /** 读取失败信息 */
  error?: string;
  /** 二进制数据 base64（image/video/audio/pdf/docx/pptx 渲染载荷） */
  data_b64?: string;
  /** MIME 类型（与 data_b64 配套） */
  mime?: string;
}

/**
 * 预览标签页接口
 *
 * 预览列顶部的多文件标签页：每个 tab 绑定
 * 「视图类型 + 路径」，缓存自己的载荷；同一时刻只显示激活 tab 的内容。
 * tab 随会话隔离（切换会话/目录时全部关闭）。
 */
export interface PreviewTab {
  /** 唯一键：`${kind}|${path}`（与请求/响应关联键一致；浏览器 tab 为 `browser|<后端 tab id>`） */
  key: string;
  /** 文件路径（工作区内相对路径或绝对路径，请求原串；浏览器 tab 为页面标题或 URL） */
  path: string;
  /** 视图类型：'content' | 'diff' | 'browser' | 'execution' | 'task'（后台任务输出） */
  kind: 'content' | 'diff' | 'browser' | 'execution' | 'task';
  /** 预览载荷（读取完成前为 null；执行详情/任务输出为 null） */
  payload: FileContentPayload | null;
  /** 读取中（首个载荷到达前为 true） */
  loading: boolean;
  /** 合成 tab（智能体摘要等直接注入文本、无后端文件读取） */
  synthetic?: boolean;
  /** 浏览器 tab 的后端 tab id（kind==='browser'；每个浏览器
   *  tab 一个顶栏标签页、各自挂载 guest 的模型） */
  browserTabId?: string;
  /** 执行详情关联的工具调用 ID（kind==='execution'） */
  toolUseId?: string;
  /** 执行详情的工具名称：agent / bash / powershell */
  toolName?: string;
  /** 后台任务 ID（kind==='task'） */
  taskId?: string;
}

/** 执行过程侧车事件（仅用于人类查看，不进入模型上下文）。 */
export interface ExecutionEvent {
  ts?: number;
  type: 'start' | 'progress' | 'result';
  tool_name?: string;
  tool_input?: Record<string, unknown>;
  message?: string;
  progress_type?: string;
  output?: string;
  is_error?: boolean;
  structured_output?: Record<string, unknown>;
}

// ---- 前端请求 ----

/**
 * 前端请求类型
 *
 * 前端发送到后端的所有可能请求类型。
 * web_* 类型为 Web 前端专属通道（A/B 通道），与 terminal 共用的
 * submit_line/apply_select_command 等类型隔离。
 */
export type FrontendRequest =
  | { type: 'submit_line'; line: string; treat_as_text?: boolean; delivery?: 'queue' | 'now'; request_id?: string; session_id?: string }
  | { type: 'stop'; session_id?: string }
  | { type: 'permission_response'; request_id: string; allowed: boolean; session_allow?: boolean; tool_name?: string; session_id?: string }
  | { type: 'question_response'; request_id: string; answer: string; session_id?: string }
  | { type: 'list_sessions' }
  | { type: 'select_command'; command: string; session_id?: string }
  | { type: 'apply_select_command'; command: string; value: string; request_id?: string; session_id?: string }
  | { type: 'shutdown' }
  // === Web 前端专属通道（web_* 命名空间）===
  | { type: 'web_new_session'; cwd?: string }
  | { type: 'web_restore_session'; session_id: string; cwd?: string }
  | { type: 'web_fork_session'; session_id?: string; turns?: number; cwd?: string }
  | { type: 'web_request_history'; before_turn: number; session_id?: string; cwd?: string }
  | { type: 'web_delete_sessions'; session_ids?: string[]; delete_all?: boolean; cwd?: string }
  | { type: 'web_set_setting'; setting_key: string; setting_value: string | number | boolean }
  | { type: 'web_request_sessions'; limit?: number; offset?: number }
  | { type: 'web_request_models' }
  | { type: 'web_refresh_status' }
  | { type: 'web_request_resources'; session_id?: string; cwd?: string }
  | { type: 'web_request_file_tree'; path?: string; session_id?: string; cwd?: string }
  | { type: 'web_request_git_status'; session_id?: string; cwd?: string }
  | { type: 'web_read_file'; path: string; session_id?: string; cwd?: string }
  | { type: 'web_file_diff'; path: string; session_id?: string; cwd?: string }
  | { type: 'web_request_agent_tasks'; session_id?: string }
  | { type: 'web_execution_events'; tool_use_id: string; session_id?: string }
  | { type: 'web_task_output'; task_id: string; session_id?: string }
  | { type: 'web_request_session_files'; session_id?: string }
  | { type: 'web_read_session_file'; path: string; session_id?: string }
  | { type: 'web_request_file_mentions'; query?: string; request_id?: string; session_id?: string; cwd?: string }
  | { type: 'web_query'; command: string; args?: string; request_id: string; session_id?: string }
  | { type: 'web_queue_action'; queue_action: QueueAction; queue_item_id: string; session_id?: string }
  | { type: 'web_request_workspaces' }
  | { type: 'web_add_workspace'; path: string }
  | { type: 'web_remove_workspace'; path: string }
  // === agent 管理（web 设置表单 AgentsTab）===
  | { type: 'web_request_agents' }
  | { type: 'web_update_agent'; fields: Record<string, unknown> }
  | { type: 'web_delete_agent'; fields: Record<string, unknown> }
  // === agent 向导（terminal + web 共用）===
  | { type: 'agent_wizard_init' }
  | { type: 'agent_generate_request'; prompt: string; model: string; request_id: string; session_id?: string }
  | { type: 'agent_generate_cancel'; request_id: string }
  | { type: 'agent_wizard_submit'; fields: Record<string, unknown>; scope: 'user' | 'project'; cwd?: string }
  // === Goal 状态栏操作（GoalBar 的 pause/resume/edit/clear）===
  | { type: 'goal_action'; goal_action: 'pause' | 'resume' | 'edit' | 'clear'; objective?: string; session_id?: string }
  // === 内置浏览器（右栏可视化面板；browser-use 插件）===
  | { type: 'web_browser_open' }
  | { type: 'web_browser_close' }
  | { type: 'web_browser_navigate'; url: string; tab_id?: string }
  | { type: 'web_browser_back'; tab_id?: string }
  | { type: 'web_browser_forward'; tab_id?: string }
  | { type: 'web_browser_reload'; tab_id?: string }
  | { type: 'web_browser_pick_start'; /** 拾取脚本（前端下发的 Promise 式选择器，注入激活 tab） */ value?: string }
  | { type: 'web_browser_pick_cancel' }
  | { type: 'web_browser_capture'; tab_id?: string }
  | { type: 'web_browser_devtools'; tab_id?: string }
  | { type: 'web_browser_tabs'; browser_action: 'list' | 'new' | 'close' | 'select'; tab_id?: string; url?: string }
  | { type: 'web_browser_resize'; width: number; height: number }
  | { type: 'web_browser_interact'; browser_action: 'move' | 'click' | 'dblclick' | 'scroll' | 'key' | 'input'; x?: number; y?: number; dx?: number; dy?: number; /** key 交互的键名（Playwright 语法，复用 value 字段） */ value?: string; /** input 交互的追加文本（复用 query 字段） */ query?: string }
  // === 插件启用/禁用开关（右栏插件列表 + 设置页插件 Tab）===
  | { type: 'web_plugin_toggle'; setting_key: string; setting_value: boolean; plugin_scope?: PluginSnapshot['scope']; cwd?: string; session_id?: string }
  // === 七大扩展模块启停开关（设置页 plugin/skill/command/rule/hook/mcp/agent Tab）===
  // scope 承载资源来源（skill/command/hook 用 builtin/user/project/plugin；
  // mcp 用 user/project/plugin；agent 忽略），setting_key 为资源名（钩子为事件名）
  | { type: 'web_module_toggle'; module: 'skill' | 'command' | 'rule' | 'hook' | 'mcp' | 'agent'; setting_key: string; setting_value: boolean; scope?: string; cwd?: string; session_id?: string };

// ---- 内置浏览器载荷 ----

/** 浏览器状态（browser_state 事件携带） */
export interface BrowserState {
  /** 面板/浏览器是否打开 */
  open: boolean;
  /** 后端模式：desktop（Electron webview）/ managed（Playwright 托管） */
  mode: 'desktop' | 'managed' | string;
  /** 受控标签页列表 */
  tabs: BrowserTabInfo[];
  /** 当前视口宽度 */
  viewport_width?: number;
  /** 当前视口高度 */
  viewport_height?: number;
  /** 最近一次导航失败信息（成功导航后的推送不携带，前端据此清除错误条） */
  error?: string;
}

/** 受控标签页元数据 */
export interface BrowserTabInfo {
  id: string;
  url: string;
  title: string;
  active: boolean;
  /** 导航边界（工具栏回退/前进按钮置灰依据） */
  can_go_back?: boolean;
  can_go_forward?: boolean;
}

/** 拾取的页面元素信息（browser_pick_result 事件携带） */
export interface BrowserPickResult {
  tag: string;
  role?: string;
  name?: string;
  /** 已写入页面 data-illusion-ref 的引用，agent 可直接 browser_click/browser_type */
  ref: string;
  selector: string;
  editable: boolean;
  url?: string;
  title?: string;
}

/** 浏览器画面帧（browser_frame 事件携带） */
export interface BrowserFrame {
  tab_id?: string;
  url?: string;
  title?: string;
  /** JPEG base64 编码 */
  jpeg_base64: string;
  /** 帧来源：tool（工具截图）= agent 操作产生；panel（面板主动捕获） */
  source?: 'tool' | 'panel' | string;
  tool_name?: string;
}

// ---- 后端事件 ----

/**
 * Toast 通知载荷（toast 事件携带）
 *
 * 后端在任务完成/终止、询问、权限等待时按 settings.json 的
 * notifications 开关过滤后下发；标题与正文已按 ui_language 本地化。
 * 前端据此决定呈现方式：监管中丢弃，其余状态一律仅走系统级通知
 * + 提示音——生命周期事件不再有应用内卡片。
 */
export interface ToastPayload {
  /** 通知类别：任务完成 / 任务终止 / 询问 / 权限 / 上下文压缩 */
  kind: 'task_complete' | 'task_stopped' | 'ask' | 'permission' | 'compact';
  /** 展示级别：决定 toast 颜色与提示音样式 */
  level: 'success' | 'error' | 'info' | 'warning';
  /** 已本地化的标题 */
  title: string;
  /** 已本地化的正文（任务完成时为最终答案预览） */
  body: string;
  /** 是否播放提示音效（后端已联动 notifications.enabled/sound） */
  play_sound: boolean;
  /** 是否常驻直到手动关闭（失败/熔断类提示） */
  persistent?: boolean;
}

/**
 * 后端事件接口
 *
 * 后端通过 WebSocket 发送到前端的所有可能事件类型。
 * 不同类型的事件包含不同的载荷字段。
 */
export interface BackendEvent {
  /** 事件类型标识符 */
  type: string;
  /** 事件消息（可选） */
  message?: string;
  /** 转录项（可选） */
  item?: TranscriptItem;
  /** 转录项列表（可选，用于批量更新） */
  items?: TranscriptItem[];
  /** 状态信息（可选） */
  state?: Record<string, unknown>;
  /** 任务列表快照（可选） */
  tasks?: TaskSnapshot[];
  /** MCP 服务器列表快照（可选） */
  mcp_servers?: McpServerSnapshot[];
  /** 可用命令列表（可选） */
  commands?: string[];
  /** 模态对话框配置（可选） */
  modal?: Record<string, unknown> | null;
  /** 选择选项列表（可选） */
  select_options?: SelectOption[];
  /** 工具名称（可选） */
  tool_name?: string;
  /** 工具输入参数（可选） */
  tool_input?: Record<string, unknown>;
  /** 工具调用唯一标识符（可选） */
  tool_use_id?: string;
  /** 输出内容（可选） */
  output?: string;
  /** 是否为错误（可选） */
  is_error?: boolean;
  /** 工具结构化输出（tool_completed 携带；变更工具含 insertions/deletions 等统计） */
  structured_output?: Record<string, unknown> | null;
  /** 工具数量（可选） */
  tool_count?: number;
  /** tool_progress 事件的进度类型（可选，如 'stdout'/'status'/'custom'） */
  progress_type?: string;
  /** 助手的思考/推理过程（可选） */
  reasoning?: string;
  /** assistant_complete 携带：该助手回合后是否跟随工具链（true=中间步骤，false=最终答案） */
  tool_chain_follows?: boolean;
  /** 计划模式状态（可选） */
  plan_mode?: string;
  /** 待办事项列表快照（可选） */
  todo_items?: TodoItemSnapshot[];
  /** 待办事项 Markdown 文本（可选） */
  todo_markdown?: string;
  /** 群体协作者列表快照（可选） */
  swarm_teammates?: SwarmTeammateSnapshot[];
  /** 群体协作通知列表快照（可选） */
  swarm_notifications?: SwarmNotificationSnapshot[];
  /** 指令结果数据（可选） */
  command_result_data?: { message: string; type: 'success' | 'error' | 'info'; request_id?: string; suppress_toast?: boolean };
  // === rewind / 会话回退事件字段 ===
  /** session_rewind 携带的被回退 user 消息（回填输入框用） */
  restored_text?: string;
  restored_images?: ImageAttachment[];
  // === 内置浏览器（右栏可视化面板）===
  /** browser_state 载荷（open/mode/tabs/viewport） */
  browser?: BrowserState;
  /** browser_frame 载荷（tab_id/url/jpeg_base64） */
  frame?: BrowserFrame;
  /** browser_pick_result 载荷（拾取的元素信息 + ref；error 表示拾取失败） */
  pick?: BrowserPickResult | { error: string };

  // === web_* 推送事件字段 ===
  /** web_retry_status 载荷（attempt/max/message；模型请求重试进度） */
  retry_status?: { attempt: number; max: number; message?: string };
  /** web_compaction_status 载荷（stage/message/before/after；上下文压缩生命周期） */
  compaction_status?: {
    stage: 'started' | 'finished' | 'failed';
    message?: string;
    before_tokens?: number | null;
    after_tokens?: number | null;
  };
  /** web_restore_started/completed 等会话级事件的归属会话 ID（可选，前端按此路由到会话视图） */
  session_id?: string;
  /** web_sessions 推送的会话列表（可选） */
  web_sessions?: WebSessionItem[];
  /** web_sessions 携带的活跃会话 ID（可选） */
  active_session_id?: string;
  /** web_workspaces 推送的工作区列表（可选，默认目录恒在首位） */
  web_workspaces?: WebWorkspaceItem[];
  /** web_resources 携带的所属工作区目录（可选） */
  cwd?: string;
  /** web_resources 推送的资源快照（可选） */
  web_resources?: {
    skills: SkillSnapshot[];
    /** 当前工作区可由 Web 输入框调用的动态斜杠候选。 */
    slash_commands?: SlashCommandEntry[];
    agents: AgentSnapshot[];
    plugins: PluginSnapshot[];
    rules: RuleSnapshot[];
    mcp_servers: McpServerSnapshot[];
    /** 钩子声明全量清单（设置页钩子 Tab 数据源；缺省视为空） */
    hooks?: HookEntry[];
  };
  /** web_file_tree 推送的目录条目（可选；path 为请求的相对目录，空串为根） */
  web_file_tree?: { path: string; entries: FileTreeNode[]; truncated?: boolean };
  /** web_file_mentions 推送的 @ 提及补全候选（query 为规范化后的查询串；
   *  request_id 在事件顶层字段回显，不在本载荷内） */
  web_file_mentions?: {
    query: string;
    candidates: FileMentionCandidate[];
    sessions?: { sessionId: string; path: string; description?: string; cwd?: string }[];
    truncated?: boolean;
  };
  /** web_git_status 推送的 Git 状态快照（可选） */
  web_git_status?: GitStatusSnapshot;
  /** web_file_content 推送的文件预览载荷（可选） */
  web_file_content?: FileContentPayload;
  /** web_media_content 推送的 Markdown 内嵌媒体资源（按 request_id 关联） */
  web_media_content?: FileContentPayload & { error?: string };
  /** web_agent_tasks 推送的智能体与后台任务列表（可选） */
  web_agent_tasks?: AgentTaskItem[];
  /** web_execution_events 推送的已保存过程事件（可选） */
  execution_events?: ExecutionEvent[];
  /** web_task_output 推送的后台任务详情（可选；null=任务不存在或不属于该会话） */
  web_task_output?: TaskOutputPayload | null;
  task_id?: string;
  /** web_agents 推送的代理分组列表（global + projects，可选） */
  web_agents?: AgentCatalog;
  /** web_agent_op_result 的操作名（update/delete，可选） */
  web_agent_op?: string;
  /** web_session_files 推送的会话内修改文件列表（可选，会话文件区块数据源） */
  web_session_files?: SessionFileItem[];
  /** web_restore_completed 携带的全量轮次大纲（可选，含未载入轮次预览；null 清空导航） */
  turn_outline?: TurnOutlineEntry[] | null;
  /** web_restore_completed 携带的已载入最小轮号（可选，1-based） */
  first_loaded_turn?: number | null;
  /** web_restore_completed / web_history 携带的总轮数（可选） */
  total_turns?: number | null;
  /** web_history 推送的更早轮次分页（可选；items 前插到当前转录） */
  web_history?: WebHistoryPage;
  /** web_models 推送的模型选项（可选） */
  web_models?: SelectOption[];
  /** web_setting_changed 的键名（可选） */
  setting_key?: string;
  /** web_setting_changed 的值（可选） */
  setting_value?: string | number | boolean;
  /** web_query_result 的结果类型（可选） */
  web_query_kind?: 'text' | 'transcript_replace' | 'download';
  /** web_query_result 的载荷（可选） */
  web_query_payload?: unknown;
  /** web_query_result 关联的请求 ID（可选） */
  web_request_id?: string;
  /** web_query_result 关联的命令名（可选） */
  web_command?: string;
  /** web_restore_completed 等事件的错误信息（非空表示操作失败）（可选） */
  web_error?: string;
  /** web_queue 推送 / web_restore_completed 携带的待发送队列（可选） */
  web_queue?: QueuedInputItem[];
  /** web_queue_action_result 回执的操作名（可选） */
  queue_action?: QueueAction;
  /** web_queue_action_result 回执的队列项 ID（可选） */
  queue_item_id?: string;
  // === agent 向导响应专属字段 ===
  /** 关联的请求 ID（可选，agent_generate_response 携带） */
  request_id?: string;
  /** agent_generate_response 等的错误文本（可选，非空表示请求失败）（与布尔 is_error 区分） */
  error?: string | null;
  /** agent_wizard_init_response 推送的工具列表（可选） */
  tools?: { name: string; description: string }[];
  /** agent_wizard_init_response 推送的模型列表（可选，name 为 env_N.model_M 引用或 'inherit'） */
  models?: AgentModelOption[];
  /** agent_generate_response 返回的 LLM 生成草稿（可选） */
  agent?: { identifier: string; when_to_use: string; system_prompt: string };
  /** agent_wizard_result 的成功标志（可选） */
  success?: boolean;
  /** agent_wizard_result 的写入路径（可选，成功时返回） */
  path?: string;
  /** agent_wizard_result 的字段错误映射（可选，失败时返回字段级错误） */
  errors?: Record<string, string>;
  /** ready 事件携带的首次登录标识（可选，无 env_N 且无 working_directory 时为 true） */
  first_login?: boolean;
  /** agent_wizard_submit 关联的表单字段（可选，回声） */
  fields?: Record<string, unknown>;
  /** agent_wizard_submit 关联的作用域（可选，回声） */
  scope?: string;
  /** agent_generate_request 关联的提示词（可选，回声） */
  prompt?: string;
  /** update_available 事件携带的最新版本号（可选） */
  latest_version?: string;
  // === goal_action_result 专属字段 ===
  /** goal_action_result 回执的操作名（可选） */
  goal_action?: string;
  /** goal_action_result 失败时的 {code, message}（可选） */
  goal_error?: { code: string; message: string };
  /** goal_status 携带的生命周期事件（continued/completed/paused/budget_limited） */
  goal_status?: {
    kind: string;
    iteration?: number;
    reason?: string;
    /** 后端按 ui_language 本地化好的 toast 文案（前端直接展示） */
    message?: string;
  };
  /** toast 事件携带的通知载荷（监管外提醒，可透传系统级通知） */
  toast?: ToastPayload;
}

/**
 * Goal 状态接口
 *
 * 后端 goal 域视图（goal/status_payload），随会话级状态推送。
 */
export interface GoalStatus {
  /** goal ID（goal-<uuid>） */
  id: string;
  /** 完成目标文本 */
  objective: string;
  /** 状态：active | paused | complete | budget_limited */
  status: 'active' | 'paused' | 'complete' | 'budget_limited';
  /** token 预算（null 表示不限制） */
  token_budget: number | null;
  /** 已消耗 token */
  tokens_used: number;
  /** 已消耗时间（秒） */
  time_used_seconds: number;
  /** 已发起的自动续跑次数 */
  continuations: number;
  /** 暂停原因（仅 paused/budget_limited） */
  pause_reason?: string | null;
  /** 最近一次完成验证 */
  last_verification?: {
    passed: boolean;
    reason: string;
    next_action?: string | null;
    at: number;
  } | null;
  created_at: number;
  updated_at: number;
}

/**
 * Web 会话项接口
 *
 * web_sessions 推送事件中的单个会话条目。
 */
export interface WebSessionItem {
  /** 会话唯一标识符 */
  id: string;
  /** 会话显示标签 */
  label: string;
  /** 会话所属工作区目录（可选，侧边栏按目录分组的依据） */
  cwd?: string;
  /** 创建时间戳（可选） */
  created_at?: number;
  /** 消息数量（可选） */
  message_count?: number;
  /** 轮次数量（可选） */
  turn_count?: number;
  /** 会话摘要（可选） */
  summary?: string;
  /** 自定义会话名称（可选，存在时列表显示用 title） */
  title?: string;
  /** 会话是否正在运行任务（可选） */
  busy?: boolean;
  /** 会话阶段：idle/thinking/tool_executing/awaiting_input（可选） */
  phase?: string;
  /** 是否为活跃会话（可选） */
  active?: boolean;
  /** 后端是否持有该会话的内存运行时（可选，false 时前端点击需重新恢复） */
  in_memory?: boolean;
  /** 会话实时上下文占用 tokens（可选） */
  context_tokens?: number;
  /** 自动压缩触发阈值（可选） */
  context_trigger?: number;
  /** 用量置信度（可选） */
  context_confidence?: 'measured' | 'mixed' | 'estimated';
  /** 上下文分类占用（可选） */
  context_breakdown?: {
    system?: number;
    tools?: number;
    messages?: number;
    media?: number;
  };
  /** 历史中的媒体数量（可选） */
  context_media_count?: number;
  /** 历史中的媒体字节数（可选） */
  context_media_bytes?: number;
  /** 累积输入 tokens（可选，输入框用量浮层展示） */
  input_tokens?: number;
  /** 累积输出 tokens（可选） */
  output_tokens?: number;
  /** 累积缓存读 tokens（可选） */
  cache_read_input_tokens?: number;
  /** 累积缓存创建 tokens（可选） */
  cache_creation_input_tokens?: number;
  /** 最后一次 API 调用的缓存读 tokens（可选，缓存命中率计算） */
  context_cache_read?: number;
  /** 最后一次 API 调用的缓存创建 tokens（可选） */
  context_cache_creation?: number;
  /** 最后一次 API 调用的未缓存输入 tokens（可选） */
  context_input?: number;
  /** 最后一次 API 调用的输出 tokens（可选） */
  context_output?: number;
  /** 会话 goal 视图（可选，null 表示无目标；GoalBar 数据源） */
  goal?: GoalStatus | null;
}

/**
 * Web 工作区（目录空间）项接口
 *
 * web_workspaces 推送事件中的单个工作区条目。
 */
export interface WebWorkspaceItem {
  /** 工作区规范化绝对路径 */
  path: string;
  /** 显示名（目录 basename） */
  name: string;
  /** 是否为默认工作区（settings.working_directory，不可移除） */
  is_default: boolean;
  /** 目录当前是否可用（存在且为文件夹） */
  available: boolean;
}

/**
 * agent 可选模型项接口
 *
 * agent_wizard_init_response.models 的单个条目；name 为写入 agent
 * frontmatter 的模型值（'inherit' 或 env_N.model_M 引用）。
 */
export interface AgentModelOption {
  /** 'inherit' 或 env_N.model_M 模型引用 */
  name: string;
  /** 显示名（模型名） */
  label: string;
  /** 该模型是否声明了图片（多模态）能力 */
  supports_images?: boolean;
}

/**
 * agent 条目接口（web_agents 推送的单个代理）
 */
export interface AgentEntry {
  /** 代理类型标识 */
  name: string;
  /** 使用时机描述 */
  description: string;
  /** 定义来源：builtin / user / plugin */
  source: 'builtin' | 'user' | 'plugin';
  /** 作用域：builtin（内置）/ user（全局）/ project（项目级）/ plugin */
  scope: 'builtin' | 'user' | 'project' | 'plugin';
  /** 项目级代理所属工作区路径（其余作用域为 null） */
  workspace: string | null;
  /** 显示颜色 */
  color: string | null;
  /** 是否启用（用户级禁用列表回显；缺省视为启用） */
  enabled?: boolean;
  /** 生效模型引用（env_N.model_M）；null 表示继承当前会话模型 */
  model: string | null;
  /** 生效模型名（解析后的裸名，用于展示） */
  model_resolved: string | null;
  /** 该模型是否声明了图片（多模态）能力；null 表示继承/未知 */
  supports_images: boolean | null;
  /** 定义文件所在目录（用户/项目级） */
  base_dir: string | null;
  /** 定义文件名（不含 .md） */
  filename: string | null;
  /** 启停写入的存储作用域：项目级资源/项目级插件 → project，其余 → user */
  storage_scope?: string;
  /** 工具白名单（null 表示全部工具） */
  tools: string[] | null;
  /** 思考强度 */
  effort: string | null;
  /** 权限模式 */
  permission_mode: string | null;
  /** 最大轮次 */
  max_turns: number | null;
  /** 系统提示词（markdown body） */
  system_prompt: string | null;
}

/**
 * 项目级代理分组接口（web_agents 推送的项目维度条目）
 */
export interface AgentProjectGroup {
  /** 工作区路径 */
  workspace: string;
  /** 显示名（目录 basename） */
  name: string;
  /** 是否为默认工作区 */
  is_default: boolean;
  /** 目录当前是否可用 */
  available: boolean;
  /** 该工作区下的项目级代理 */
  agents: AgentEntry[];
}

/**
 * 代理目录接口（web_agents 事件载荷）
 */
export interface AgentCatalog {
  /** 内置 + 全局（用户级）+ 插件代理 */
  global: AgentEntry[];
  /** 按工作区分组的项目级代理 */
  projects: AgentProjectGroup[];
}

/**
 * 后端状态快照接口
 *
 * 对应后端 `_state_payload` 返回的字段（src/illusion/ui/protocol.py）。
 * 所有字段可选，因为前端可能收到部分更新或字段尚未到位。
 */
export interface StatusPayload {
  /** 当前模型名 */
  model?: string;
  /** 当前工作目录 */
  cwd?: string;
  /** 认证状态 */
  auth_status?: string;
  /** API base URL */
  base_url?: string;
  /** 权限模式 */
  permission_mode?: string;
  /** UI 语言 */
  ui_language?: string;
  /** 思考强度 */
  effort?: string;
  /** 已连接 MCP 服务器数 */
  mcp_connected?: number;
  /** 失败 MCP 服务器数 */
  mcp_failed?: number;
  /** 是否显示思考过程 */
  show_thinking?: boolean;
  /** 当前阶段 */
  phase?: string;
  /** 会话 ID */
  session_id?: string;
  /** 上下文窗口大小 */
  context_window?: number;
  /** 当前上下文已用 tokens（最后一次 API 真实值 + 新增消息估算） */
  context_tokens?: number;
  /** 最后一次 API 调用的缓存命中 tokens */
  context_cache_read?: number;
  /** 最后一次 API 调用的缓存写入 tokens */
  context_cache_creation?: number;
  /** 最后一次 API 调用的非缓存输入 tokens */
  context_input?: number;
  /** 最后一次 API 调用的输出 tokens */
  context_output?: number;
  /** 自动压缩触发阈值 */
  context_trigger?: number;
  /** 用量置信度：measured（真实锚点）/ mixed（锚点 + 估算增量）/ estimated */
  context_confidence?: 'measured' | 'mixed' | 'estimated';
  /** 上下文分类占用 */
  context_breakdown?: {
    system?: number;
    tools?: number;
    messages?: number;
    media?: number;
  };
  /** 历史中的媒体数量 */
  context_media_count?: number;
  /** 历史中的媒体字节数 */
  context_media_bytes?: number;
  /** 累积 API input tokens（非缓存） */
  input_tokens?: number;
  /** 累积 API output tokens */
  output_tokens?: number;
  /** 累积缓存命中 tokens */
  cache_read_input_tokens?: number;
  /** 累积缓存写入 tokens */
  cache_creation_input_tokens?: number;
  /** 最大 tokens */
  max_tokens?: number;
  /** 活动 agent 数 */
  agent_count?: number;
  /** 会话 goal 视图（可选，null 表示无目标；GoalBar 数据源） */
  goal?: GoalStatus | null;
}
