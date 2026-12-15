# Goal 功能

Goal 子系统为当前会话提供一个**持久化完成目标**：用户通过 `/goal` 设定目标后，运行时在会话空闲边界自动发起续跑回合，并用独立完成验证器判断目标是否达成，直到完成、暂停或预算耗尽。

## 核心设计

- **单会话单目标**：一个会话最多存在一个目标记录（`GoalRecord`）。
- **用户控制**：创建、编辑、暂停、恢复、清除只由用户命令（`/goal`）或 UI 操作（GoalBar / Ctrl+G）触发；模型只有一个只读工具 `get_goal`。
- **运行时续跑**：会话空闲时由 SessionDriver 检查目标状态，先验证再续跑；后台任务运行期间推迟续跑。
- **完成验证**：每个续跑回合前，运行时向当前模型发起一次无工具的完成验证请求，返回 `{passed, reason, nextAction}`。验证通过则由运行时将目标置为 `complete`；模型不能自行宣布完成。

## 目标状态

```text
active → complete          验证通过
active → paused            用户暂停 / 用户 Stop / 验证失败且无 nextAction / 续跑到上限
active → budget_limited    tokens_used 达到 token_budget
paused → active            /goal resume 或 UI resume（continuations 归零）
任意 → 无目标              /goal clear
```

| 状态 | 含义 |
| --- | --- |
| `active` | 会话空闲时会自动续跑 |
| `paused` | 停止自动续跑，等待用户 `/goal resume` |
| `complete` | 完成验证通过 |
| `budget_limited` | 超出 token 预算，停止续跑 |

## 使用方式

### 用户命令

```text
/goal [<objective>|replace <objective>|edit <objective>|pause|resume|clear]
```

- `/goal 修复登录闪退`：创建目标，空闲时自动验证并续跑
- `/goal`：查看当前目标状态
- `/goal replace <objective>`：替换为目标（新 id）
- `/goal edit <objective>`：修改目标文本
- `/goal pause` / `/goal resume` / `/goal clear`
- Plan 模式下所有目标变更命令被拒绝

### 模型工具

| 工具 | 用途 |
| --- | --- |
| `get_goal` | 只读当前目标 JSON（状态、续跑次数、token 用量、最近验证结果） |

## 续跑与验证流程

1. 会话空闲，SessionDriver 发现 active 目标。
2. 若计划模式、后台任务运行中（pending/completions）则跳过/推迟；若 `continuations` 达到 `max_continuations` 则暂停（`round_limit`）。
3. 新建或恢复后尚未产生任何目标工作时，先直接执行第一轮工作；该轮结束后再进入验证。之后的每轮续跑前调用完成验证器（无工具、单次模型请求）：
   - 通过：目标置 `complete`，结束。
   - 失败且给出 `nextAction`：发起下一轮续跑，续跑消息携带验证 `reason/nextAction`。
   - 失败且无 `nextAction`：目标暂停（`verification_failed`）。
4. 续跑回合使用 `<goal_continuation>` 注入用户消息（model-only，UI 不展示为真实用户输入），提示包含目标、预算、上一轮验证反馈与简短的完成检查要求，并明确要求不要自行标记完成。
5. 每轮对话用量（tokens/耗时）累计到目标；耗时按墙钟计（含等待后台任务），完成验证请求的用量计入会话成本但不计入目标 token 预算。超过 `token_budget` 标记 `budget_limited`。
6. 用户 Stop 正在运行的续跑回合时，目标置 `paused(reason=stopped)`。

## 前端

- **Web**：输入框上方 GoalBar 显示状态标签、目标文本、续跑次数与操作按钮（暂停/恢复/编辑/清除）。
- **Terminal**：`Ctrl+G` 两段式操作模式（`Ctrl+P` 暂停、`Ctrl+R` 恢复、`Ctrl+E` 编辑、`Ctrl+D` 清除、`Esc` 退出）；goal 活跃时状态行显示目标。
- 状态事件 `goal_status` 携带 `kind`（`continued|completed|paused|budget_limited`）、`iteration`、`reason`、`message`。

## 配置（`settings.json`）

```json
{
  "goal": {
    "enabled": true,
    "max_continuations": 256,
    "default_token_budget": null
  }
}
```

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否启用 goal 子系统 |
| `max_continuations` | `256` | 单次目标允许的自动续跑上限，达到后暂停（`round_limit`） |
| `default_token_budget` | `null` | 新建目标的默认 token 预算（`null` 表示不限制） |

## 持久化

目标以 `_goal` 行（last-wins 快照）写入会话 `context.jsonl`；rewind 保持行截断语义（回退到目标写入之前则视为无目标）。`/new` 与 full reset 清空目标。

目标结构只按当前格式解析；不兼容的历史 `_goal` 载荷按无目标处理。

## 文件结构

| 文件 | 职责 |
| --- | --- |
| `goal/model.py` | `GoalRecord` / `GoalStatus` / `GoalVerification` / `GoalSettings` |
| `goal/service.py` | 状态转换、用量记账、持久化载荷 |
| `goal/verifier.py` | 完成验证请求与 JSON 解析（fail-open） |
| `goal/prompts.py` | 续跑/验证提示词与伪消息识别 |
| `commands/goal.py` | `/goal` 命令 |
| `tools/goal_tools.py` | 只读 `get_goal` 工具 |
| `runtime/session_driver.py` | 空闲调度：后台完成通知优先，其次 goal 续跑 |
