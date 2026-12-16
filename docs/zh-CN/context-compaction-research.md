# 上下文压缩机制调研与重构依据

本文档是一次针对上下文压缩（compaction）与上下文用量统计的跨项目对比调研，包含
illusion-agent 的实测根因分析、参考项目 ZCode / opencode 的实现拆解，以及后续重构的
目标与验收标准。它是重构前的探索产出，不是面向终端用户的功能文档。

相关用户文档：[token-metering.md](./token-metering.md)。

---

## 1. 实测证据

### 1.1 样本

会话 `illusion-agent Web 端工具调用流式展示重构`（会话目录
`~/.illusion/data/sessions/<project>/d84360332ae9`），数据来自 `context.jsonl`。

| 指标 | 数值 |
| --- | --- |
| 消息数 | 2656（1328 轮 user/assistant） |
| 工具调用 | 2388：`edit_file` 933、`read_file` 571、`bash` 502、`grep` 76、`browser_evaluate` 73、`browser_screenshot` 47、`browser_snapshot` 36、`agent` 14 等 |
| 压缩边界（`[COMPACT_BOUNDARY]`） | **55 次** |
| 历史中残留的摘要消息 | **55 条，199,718 tokens**（占 1M 窗口约 20%） |
| 当前历史本地估算 | **1,581,305 tokens**（含 `TOKEN_ESTIMATION_PADDING = 4/3`） |
| `_find_safe_split_index(messages, 6)` | **0**（按期望应为 2649） |

### 1.2 摘要内容是幻觉

55 条摘要中，34 条明确写"本会话没有实质用户任务"，28 条写"唯一的用户消息就是压缩
指令"，例如：

> The only user message in this conversation is the compaction instruction itself:
> "CRITICAL: Respond with TEXT ONLY. Do NOT call any tools..."

这说明每次全压缩时摘要请求里**只有压缩提示词、没有任何历史消息**，模型只能对着提示词
编造摘要。用户观察到的"95% 只降到 85%"由此得到解释：全压缩从未真正压缩。

### 1.3 复现方法

```python
from illusion.engine.messages import ConversationMessage
from illusion.services.compact.message_ops import _find_safe_split_index

msgs = [ConversationMessage.model_validate(json.loads(l)["message"]) for l in open("context.jsonl")]
_find_safe_split_index(msgs, 6)   # -> 0
```

修正 `tool_use` 也位于尾部窗口内的 id 后，同一会话返回 2649：

```
older = 1,577,790 tokens   # 进入摘要请求
newer =     3,514 tokens   # 原样保留
```

即：只要压缩真正执行一次，占用就应从 95% 降到个位数百分比，而实际 55 次全部失效。

---

## 2. illusion-agent 现状

### 2.1 组件

| 文件 | 职责 |
| --- | --- |
| `src/illusion/services/compact/constants.py` | 阈值、保留条数、可压缩工具白名单 |
| `src/illusion/services/compact/token_utils.py` | 触发判断、上下文估算 |
| `src/illusion/services/compact/microcompact.py` | 清除旧工具结果、剥离图片 |
| `src/illusion/services/compact/compact_core.py` | LLM 摘要压缩 |
| `src/illusion/services/compact/message_ops.py` | 安全分割、孤立清理、角色交替 |
| `src/illusion/services/compact/auto_compact.py` | 自动 / 响应式压缩 |
| `src/illusion/engine/query.py` | 每轮开始时触发（`auto_compact_if_needed`） |
| `src/illusion/engine/query_engine.py` | `current_context_tokens()` 用量口径 |
| `src/illusion/api/usage.py` | `UsageSnapshot.context_size` |

### 2.2 关键常量

```python
AUTOCOMPACT_BUFFER_TOKENS = 13_000
MAX_OUTPUT_TOKENS_FOR_SUMMARY = 20_000
DEFAULT_KEEP_RECENT = 5          # 微压缩保留的工具结果数
DEFAULT_PRESERVE_RECENT = 6      # 全压缩保留的消息条数
TOKEN_ESTIMATION_PADDING = 4 / 3
_DEFAULT_CONTEXT_WINDOW = 200_000   # 仅 settings 未设置时生效
```

`Settings.context_window` 默认 **1,000,000**（`config/settings.py:423`），且没有模型级
窗口元数据；用户的实际配置也是 `1_000_000`。

### 2.3 流程

1. 每个 agent 轮次开始时计算 `context.current_context_tokens(messages)`；
2. 若 `>= context_window - 20_000 - 13_000`，先 `microcompact_messages`（保留最近 5 个
   可压缩工具结果，其余替换为 `[Old tool result content cleared]`）；
3. 若释放后仍高于阈值，调用 `compact_conversation`：微压缩 + 剥离图片 → 安全分割 →
   LLM 摘要 older → `[摘要] + [boundary] + newer`；
4. 成功后清空 `last_api_usage`，占用回退到纯本地估算。

---

## 3. 根因清单

### R1 安全分割返回 0，导致空摘要 + 历史不减反增（致命）

`message_ops.py:41` `_find_safe_split_index`：

```python
split = n - preserve_recent                 # 2650
newer_tool_result_ids = { 尾部窗口内的 tool_result id }
for i in range(split - 1, -1, -1):          # 只向前找 tool_use
    ...
return 0                                    # 未全部匹配则 0
```

当尾部窗口内同时含有 `tool_use` 与它对应的 `tool_result`（同一轮工具调用）时，该
`tool_use` 就在 `messages[split:]` 内部，从 `split-1` 向前永远找不到，函数返回 0。
后果：

- `older = []`、`newer = 全部历史`；
- 摘要请求只含压缩指令，产生幻觉摘要；
- 结果 `[幻觉摘要, boundary, *全部历史]`，上下文**增加** 2 条消息；
- 判定为"压缩成功"，`consecutive_failures` 清零，熔断器永不触发。

实测 55 次压缩累积了 20 万 token 的幻觉摘要，本身成为窗口占用的主要来源之一。

### R2 保留策略按条数而非 token 预算

- 微压缩保留最近 5 个工具结果：一次 `read_file` 大文件或 `bash` 输出可能就是 20–50k；
- 全压缩保留最近 6 条消息：agent 工作流下几乎总是 3 个工具结果对，同样是最大的内容；
- 两套保留策略保护的是同一批"最新大对象"，压缩后仍可能接近阈值。

对比 opencode 的 `keep = 15_000` tokens 与 ZCode 的"保留 1 组"。

### R3 无防抖与快速回填熔断

- 压缩一旦产出非空摘要即视为成功，不校验 token 是否下降；
- 没有"刚压缩过不立即再压缩"的判定；
- 没有 ZCode 的 rapid-refill 熔断（3 个工具轮内连续 3 次压缩即报错阻断）。

### R4 计量口径三处不一致

1. **压缩前后口径跳变**：压缩后 `last_api_usage` 被清空，圆环改用本地估算，而估算乘
   了 `4/3`；压缩前显示真实 usage。同一圆环在两种口径间跳变。
2. **估算不含 system prompt 与 tools schema**：`estimate_message_tokens` 只遍历
   `messages`，真实 `context_size` 含系统提示与工具定义，压缩后圆环系统性偏低。
3. **窗口来源单一**：`context_window` 是全局设置，不随模型变化；阈值是
   `window - 33_000`，前端百分比是 `used / window`，两者天然相差约 3.3 个百分点，
   且 UI 不显示压缩触发线。

4/3 padding 的实测影响：当前会话本地估算 1,581,305 tokens，而用户观察到的圆环约 95%
（真实 usage 锚点）。压缩后回退到估算会把显示值瞬间抬高，再在下一轮 API 调用后回落。

### R5 媒体（尤其浏览器截图）计量失真

- `browser_tools.py:92` 将截图打包为 `MediaBlock`；`token_utils.py` 对每张图片固定计
  **2,000 tokens**，不区分分辨率 / 是否全页。真实图片 token 随尺寸变化，全页截图可能
  是估算的 2–4 倍。
- 图片 base64 的**字节数完全不参与计量**。47 张截图可让请求体达到 10–20MB，网关返回
  413 时 token 占用可能只有 20%，用户看到"百分比很低却溢出"。
- `COMPACTABLE_TOOLS` 只有 8 个工具，`browser_snapshot`（36 次共约 104k 字符）、
  `browser_evaluate`、`agent`、`skill` 的结果**永远不会被微压缩清除**。
- `strip_images_from_messages` 生成的占位符为 `[image: , image/jpeg]`：截图
  `media_path` 为空，压缩后无法重读恢复；`read_file` 的图片有路径可恢复。
- 缺少媒体数量 / 字节预算与会话级降级，只有 reactive compact 的 `strip_media` 兜底。

---

## 4. 参考实现

### 4.1 ZCode（Claude Code 系）

核心路径：`apps/zcode-cli/packages/core/src/compact/*`、
`runtime/methods/{compact,compact-active,microcompact,context-usage,turn-loop}.ts`、
`runtime/helpers/{compact-selection,compact-preservation}.ts`。

**阈值**（`compact/policy.ts`）：

```ts
effectiveContextWindow = contextWindow - min(maxOutput, max(21_000, window * 0.08))
threshold = effectiveContextWindow - 13_000
```

输出预留随窗口比例放大（1M 窗口预留 8%），避免大窗口下摘要被 length 截断。

**微压缩**（`compact/microcompact.ts`、`runtime/methods/microcompact.ts`）：

- **每个模型步**都运行，而非仅在压缩触发时；
- 阈值 `max(0, min(threshold * 0.9, threshold - 2_000))`；
- 保留最近 5 个可压缩工具结果，最小收益 256 tokens，低于收益不落盘；
- 支持 60 分钟 idle 的时间触发；
- 有媒体、有错误的结果默认跳过。

**全压缩**（`compact-active.ts` + `compact-selection.ts`）：

- auto / reactive 保留**最近 1 个 assistant 起始轮**，manual 保留 0 轮；
- 以"轮"为分组单位，尾部不会切断工具调用对；
- 摘要请求只发送 `prefix + 待摘要轮组`；
- prompt-too-long 时按 token gap **重新选择保留轮组**或截断最旧轮（最多 3 次），
  而不是简单砍头；
- `willRetriggerNextTurn` 记录压缩后是否会立即再次触发（可观测）。

**防抖 / 熔断**：

- `MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES = 3`；
- **rapid-refill 熔断**：压缩后 3 个工具轮内再次压缩记为一次 rapid refill，连续 3 次
  直接抛错阻断（`turn-loop-state.ts`）；
- 压缩后重读文件、重放 plan / instruction / context 公告，保证恢复语义。

**计量**（`context-usage.ts`）：

- `provider usage`（`contextUsageTokens`）为锚点 + 本地增量估算；
- 构建 7 类上下文分解（system prompt / tools / mcp / skills / messages 等）与置信度；
- 明确标注 `tokenMethod: "estimated"` 与告警文案。

### 4.2 opencode

核心路径：`packages/core/src/session/{compaction,context-usage,media-limit}.ts`、
`runner/llm.ts`。

**阈值**（`compaction.ts:calculateCeiling`）：

```ts
ceiling = window - max(floor(window * 0.15), window >= 32_000 ? 16_000 : 0)
// buffer 可配置为 "20%" 或固定 token
```

**保留策略**：

- `keep = 15_000`（token 预算）：从最新消息向前累加，直到达到预算；
- 尾部以**纯文本**形式与摘要并列发送，减少结构开销；
- 若整段对话都在预算内，只保留最后一次问答，避免摘要与全文重复。

**摘要请求裁剪**：

- `SHRINK_STEPS = [0.85, 0.7, 0.5, 0.35]`：被判定过长后逐级按比例收缩目标；
- 历史分级文本化：`OUTPUTS_CLIPPED`（clip 2,000 字符）→ `OUTPUTS_REMOVED` →
  `USER_ONLY` → `OMITTED`；
- 媒体单独估算：`IMAGE_TOKEN_ESTIMATE = 1_500`、`PDF_TOKEN_ESTIMATE = 2_000`，并记录
  `media.count / bytes / dims`；
- 溢出压缩首次 `budget = estimate * 0.85`，因为"估算已证明偏低"。

**防抖 / 预计算**：

- `due()` 若最后一条消息是刚完成的 compaction，本轮不再触发；
- 距阈值 `PRECOMPUTE_LEAD = 60_000` 时后台摘要，真正触发时直接换入；
- 预计算摘要保留的尾部上限为 `PRECOMPUTED_TAIL_SHARE = 0.4 * cap`；
- 支持 provider 原生压缩（native window），否则使用文本 checkpoint。

**计量**（`context-usage.ts`）：

- `window = { measured, limit, compactionTrigger, reserve }`，UI 同时拿到实测值、
  窗口上限与触发线；
- 每个 item 的 token 用 provider `prompt delta / estimated delta` 自动校准
  （ratio 0.3–3.0 视为可信），解决不同 tokenizer 与媒体的估算偏差；
- 按 bucket 分解 system / tools / messages / media / cache，并标记 cache miss 次数；
- media 单独记录 count、bytes、尺寸。

**媒体预算**（`media-limit.ts`）：按 image / pdf / video / audio 分类计数，记录会话级
数量与字节失败，用于 overflow 恢复。

---

## 5. 对比总表

| 维度 | illusion-agent | ZCode | opencode |
| --- | --- | --- | --- |
| 窗口来源 | 全局 `settings.context_window`（1M） | 模型级 `properties.contextWindow` | 模型级 `limit.input/context` |
| 触发阈值 | `window - 20k - 13k` | `effective - 13k`，输出预留 21k~8% | `window - max(15%, 16k)` |
| 用量口径 | 最后一次真实 usage + 增量估算（×4/3） | provider usage + 增量估算 | measured anchor + estimated 增量，逐项校准 |
| 压缩后口径 | 清空 usage，回退纯估算 | 保留 baseline，增量估算 | 保留 measured，增量估算 |
| 微压缩时机 | 仅在压缩触发时 | 每模型步 + idle | 无独立微压缩 |
| 微压缩范围 | 8 个工具白名单，保留 5 个结果 | 9 个工具，保留 5 个结果组，最小收益 256 | 压缩时全历史分级裁剪 |
| 全压缩保留 | 最近 6 条消息 | 最近 1 轮（manual 0 轮） | 最近 15k tokens |
| 摘要输入 | 全量 older；PTL 砍头 3 次 | 按轮组选择；PTL 按 token gap 重选 | 按预算裁剪；4 级收缩 |
| 防抖 | 无 | rapid-refill 熔断 | 刚完成不触发 + 后台预计算 |
| 熔断 | 失败 3 次 | 失败 3 次 + rapid refill 3 次 | 失败即返回，预计算失败 2 次 |
| 计量分解 | 无 | 7 类 categories + 置信度 | bucket + media + 触发线 |
| 媒体预算 | 无（固定 2000/张） | capability + budget projection | count / bytes / dims |
| 压缩后恢复 | 仅清 read 缓存 | 重读文件 + 重放公告 | checkpoint + 最近用户消息 |
| 原生压缩 | 无 | 无 | 支持 |

---

## 6. 重构目标（分阶段）

### 阶段一：正确性止血

1. 修复 `_find_safe_split_index`：先把"`tool_use` 也位于尾部窗口内"的 id 从待匹配集合
   剔除，再向前回退；`split == 0` 时禁止调用 LLM。
2. 摘要护栏：
   - `older` 为空或摘要未覆盖任何历史消息 → 放弃压缩并返回原消息；
   - 压缩前后 token 未下降（阈值可设 5%）→ 回滚并计入失败；
   - 失败计入 `consecutive_failures`，连续 3 次熔断。
3. 清理历史中的累积摘要：压缩时对旧摘要做合并（摘要接力），不再逐条保留。

### 阶段二：保留与触发策略

1. 全压缩保留改为 token 预算（建议 15k），按消息倒序累加，不切断工具对；
2. 摘要输入按预算选择（优先最近历史 + 旧摘要），配合分级文本化与比例收缩；
3. 微压缩前移到每个模型步或每轮请求前，阈值设在自动压缩阈值的 90%；
4. 增加防抖：
   - 刚压缩完成后的第一轮不再次触发；
   - rapid-refill 熔断（N 个工具轮内连续压缩 N 次即阻断并提示）。
5. 可扩展工具白名单：`browser_snapshot`、`browser_evaluate`、`agent`、`skill` 的
   结果应可被微压缩清除（保留最近若干条）。

### 阶段三：计量与 UI

1. 单一用量快照：`measured`（最近真实 usage）+ `estimated`（增量，按 provider delta
   校准比例），不再使用固定 4/3；
2. 估算基线包含 system prompt、tools schema、媒体；
3. 上下文分解：system / tools / messages / media / cache 分类，供 UI 展示大头；
4. 圆环展示 `used / window` 的同时标注压缩触发线与置信度（真实 / 估算）；
5. 压缩后不清空锚点，或显式标记"估算中"，避免百分比伪跳变。

### 阶段四：媒体

1. 图片按尺寸/字节估算（记录 dims），提供 `image_token_estimate` 配置；
2. 媒体数量与字节预算，超限时优先剥离最旧媒体并在 UI 标出；
3. 截图落盘（`media_path` 非空），压缩后可恢复；
4. 413（payload too large）与 token 溢出区分处理路径与提示文案。

### 验收标准

- 用本调研的会话样本回放：一次自动压缩后占用下降 ≥ 80%，不再出现连续 2 次以上压缩；
- 压缩后历史中不出现"未覆盖历史"的摘要；
- 压缩前后圆环百分比变化与真实 usage 变化一致（误差 ≤ 5%）；
- 浏览器会话（连续截图 + snapshot）中，UI 百分比与 provider 实测偏差 ≤ 10%；
- 新增单测覆盖：尾部窗口内工具对、空 older、摘要未下降、rapid refill、媒体预算。
