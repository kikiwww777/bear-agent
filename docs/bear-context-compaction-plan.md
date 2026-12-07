# Bear Agent 上下文压缩实施计划

状态（2026-11-18）：核心实现和验收脚本已完成，整体计划仍有未完成验收项。阶段 1、3、4、5 已实现并通过定向测试；阶段 2 的模型窗口和估算触发已接入，provider usage 精度及极限预算仍需校验。阶段 6 的 Windows 真实模型长对话、压缩检查点重开恢复和工具调用组边界单测已通过；尚未用真实文件工具执行超长对话，也未发送接近 1M tokens 的请求。DeepSeek 官方目录确认 `deepseek-flash` 上下文窗口为 1,048,576 tokens。

## 执行记录

- 已新增 `backend/runtime/context_budget.py`：按模型 profile、环境配置或明确标记的 fallback 计算上下文窗口、90% 压缩阈值和 95% 输入预算；记录模型 profile 快照，不再依赖 DeepAgents 的固定 170k 默认阈值。
- 已新增 `backend/middleware/ContextCompactionMiddleware.py`：显式替换 DeepAgents 默认摘要中间件，按当前请求模型重算 profile，保留最近 6 条消息，摘要请求包含 Bear 的任务状态与隐私要求，并检查摘要输出。
- 已扩展 `HistoryStore` schema v3：压缩生命周期以追加事件记录；摘要安装和 checkpoint 完成分开记账。只有 turn 成功且拿到 checkpoint_ref 才把压缩标成 `completed` 并更新压缩边界；中断恢复追加 `interrupted`，不改写原始聊天记录。
- 已将中间件接入 Agent 创建流程，并将模型 ID 和 profile 快照写入 turn；README 增加配置说明。
- 已加入带版本标识的 DeepSeek 官方模型 profile：`deepseek-flash` 与 `deepseek-v4-pro` 的上下文窗口和上限均为 1,048,576 tokens。来源：[DeepSeek Models API](https://api-docs.deepseek.com/api/list-models/)；用户显式配置仍优先。
- 已增加并运行真实模型长对话验收脚本 `evals/context_compaction_live.py`：Windows + DeepSeek 8 轮通过，触发 2 次真实摘要并完成 checkpoint 关联，另有 2 次无可安全裁切前缀的 no-op；16 条原始聊天消息仍保留，10 个模型请求通过路径出口守卫。报告包括每次压缩 token 数：[中文报告](../evals/results/context-compaction-live/report.md) / [JSON 数据](../evals/results/context-compaction-live/report.json)。临时 profile 用于快速触发，不代表 provider 实际 1M 窗口压测。
- 真实模型验收发现并修复隐私问题：DeepAgents 默认摘要提示词包含 `/conversation_history/media/...` 并建议 `read_file`，触发真实路径出口守卫。Bear 现在从摘要提示词移除该框架专属块，并使用 `get_conversation_messages` 作为受控历史入口。
- 当前模型缺少 LangChain context profile；预算服务现在从版本化 DeepSeek 官方模型目录解析 1,048,576-token 窗口，不再使用 fallback。未知 provider/model 才会落到 65,536-token fallback。
- 已增加 checkpoint 重开集成测试，验证压缩工作上下文、原始聊天、compaction 事件和 checkpoint_ref 在 SQLite 关闭并重开后仍关联，并能继续同一 thread；已增加测试确认 cutoff 不拆分 assistant tool_call 与 ToolMessage。
- 定向测试：预算、压缩、会话历史和持久 checkpoint 测试在 WSL 为 23 passed；Windows 上压缩/checkpoint 集合为 8 passed。
- 最新全量复核（2026-11-18）：Windows Python 3.11 安装 pytest、`py-openjudge==0.2.5` 和 `langgraph-checkpoint-sqlite==3.1.3` 后，全量测试 **269 passed、7 skipped、0 failed**；`pip check` 无依赖冲突。WSL 全量测试此前为 239 passed、19 skipped、18 failed，失败原因是 WSL 未安装 OpenJudge 评分依赖，以及 Linux 不支持 Windows 文件句柄保护用例；Windows 结果为本项目 Windows 运行环境的验收结果。
- 本轮代码复核：WSL 上预算、压缩、会话持久化和 checkpoint 定向集合 23 项通过；`compileall` 与 `git diff --check` 通过。

## 1. 目标

让 Bear 在长对话接近当前模型可用上下文上限时自动压缩模型工作上下文，同时满足：

- 不同模型使用各自的上下文窗口和压缩阈值，不再统一依赖 DeepAgents 的固定 170k 默认值。
- 通过摘要保留对当前任务有用的状态；保留最近消息及完整工具调用/工具响应组，不制造孤立的工具调用。
- 聊天原文、工具操作历史、Undo Effect 和 Vault 记录继续独立持久化，不因压缩而删改。
- 大型工具结果使用分页、句柄或本地档案减少上下文占用；需要时可从本地受控历史中重新读取。
- 摘要、存档引用、工具结果投影和重读的历史消息都经过 Bear 的路径隐私出口检查。
- 摘要失败或上下文仍超限时，不静默丢弃用户目标、关键结果或安全信息。

## 2. 当前实现基线

- `backend/agents/loop.py` 创建 `ChatAnthropic`，将模型和 Bear 自定义中间件传给 `create_deep_agent`，没有显式设置摘要中间件、触发阈值或保留窗口。
- 当前安装的 DeepAgents 版本是 `0.7.35`。该版本的 `create_deep_agent` 默认添加其摘要中间件；中间件再使用 LangChain 的摘要机制。
- 当前 `.env` 模型的 LangChain `model.profile` 为 `None`。DeepAgents 因而采用固定默认：约 170,000 tokens 触发，保留最近 6 条消息；较早工具调用参数在消息数超过 20 后可能被裁到默认长度。该值不一定匹配模型服务实际上下文限制。
- DeepAgents 摘要会多调用一次配置的模型生成摘要，不会启动 Bear 子 Agent。默认后端会尝试保存被压缩的旧消息；压缩后模型请求使用摘要与保留消息。
- Bear 的 SQLite 历史已追加保存聊天消息，`turns.compacted_through_message_id` 已预留；checkpoint 与 HistoryStore 位于同一 SQLite 文件。`get_conversation_messages` 可分页读取当前聊天的模型可见原文。
- Bear 搜索工具已用结果句柄和分页控制部分返回体积；Undo 依赖独立的本地 Operation/Effect/Vault 事实，不应依赖摘要内容。
- 现有计划已要求上下文工作集与完整历史分离，详见 [会话持久化计划](bear-conversation-persistence-plan.md) 第 4.4 节。本文件将该要求拆成可实施、可验收的任务。

## 3. Codex 机制及 Bear 采用方式

Codex 的模型资料包含上下文窗口、最大窗口和可选的独立压缩阈值。未给独立阈值时，以当前窗口的 90% 作为自动压缩阈值；手动阈值不能超过窗口的 90%。模型窗口或配置变化后重新计算。它另外保留一部分上下文空间给系统提示、工具定义和输出，并在切换到更小窗口的模型时检查现有上下文是否放得下。

Bear 采用相同的核心规则：

1. 按每次模型调用解析当前模型的上下文配置。
2. 默认自动压缩阈值为 `floor(context_window * 0.90)`。
3. 可配置 `auto_compact_token_limit`；有模型窗口时实际阈值取 `min(configured_limit, floor(context_window * 0.90))`。
4. 另设 `effective_context_window_percent`，默认 95%，用来计算模型输入的硬预算。它与 90% 自动压缩阈值分开，预留系统提示、工具 schema、输出和计数误差空间。
5. 如果模型上下文窗口未知，不得把 170k 当作所有模型的通用值。必须从模型配置显式提供窗口，或使用经确认的 provider/model 元数据；两者都没有时使用明确标记为保守的 fallback，并记录诊断，不得假称为精确预算。
6. 用户显式设定的窗口不得超过模型元数据给出的 `max_context_window`。Codex 风格的 `model_context_window` 和 `model_auto_compact_token_limit` 配置需有类型校验和边界检查。

公式：

```text
resolved_window = configured_context_window ?? model_metadata.context_window
effective_input_budget = floor(resolved_window * effective_context_window_percent / 100)
                       - output_reserve_tokens
default_compaction_limit = floor(resolved_window * 90 / 100)
compaction_limit = min(configured_auto_compact_limit, default_compaction_limit)
                     # 未配置 auto_compact_limit 时使用 default_compaction_limit
```

实际请求估算应覆盖 system prompt、工具 schema、对话消息和近期工具结果，而不只统计用户/助手文字。优先采用模型/provider 可用的准确 token 用量；不可用时使用模型适配的估算器，并在 `effective_input_budget` 内保留预算余量。

## 4. 模型配置与切换

### 4.1 模型资料

增加统一 `ModelContextProfile`，不把上下文限制散落在 Agent、中间件或 `.env` 的隐式分支中。至少包括：

| 字段 | 含义 |
| --- | --- |
| `model_id` | provider 和模型的稳定标识，用于摘要记录与切换检测 |
| `context_window` | 当前模型可接受的完整上下文窗口 |
| `max_context_window` | 用户配置窗口的硬上限；可选 |
| `auto_compact_token_limit` | 可选的显式压缩阈值，仍受 90% 上限约束 |
| `effective_context_window_percent` | 可用于输入的比例，默认 95% |
| `output_reserve_tokens` | provider 有明确输出 token 上限时保留的空间；可选 |
| `token_counter` | 可用的模型/provider 计数实现或估算策略标识 |

### 4.2 配置优先级

1. 用户对当前模型的显式配置。
2. Bear 内置的、带版本和来源的模型资料表。
3. provider SDK 暴露的可信模型元数据。
4. 对未知模型使用显式 fallback 配置；启动时向日志报告 `context_window_source=fallback`。

不得仅凭模型名称猜上下文窗口。DeepSeek 等 OpenAI/Anthropic 兼容服务可通过 `BEAR_MODEL_CONTEXT_WINDOW`、`BEAR_MODEL_AUTO_COMPACT_TOKEN_LIMIT` 等非密钥配置覆盖，并绑定当前 `model_id`，避免换模型后沿用错误参数。未来增加多模型设置时，每个模型各自保留 profile。

### 4.3 每次调用和模型切换

- 每次准备模型请求时取得当前 `model_id` 及 profile，并据此计算预算。
- 统计当前有效上下文后，若已超过该模型阈值，先压缩再发送请求。
- 模型切换时立即用新模型窗口重算。新窗口更小时，若现存上下文已超过新阈值，必须在新模型第一次调用前压缩。
- 模型切换到更大窗口时只调整后续预算，不恢复旧消息或重复注入旧工具结果。
- 记录每个 Turn 使用的 `model_id` 和窗口 profile 快照，确保历史复现不受模型目录更新影响。

## 5. 压缩工作流

1. 在模型请求前估算完整请求 token 数，检查 90% 自动阈值和 95% 有效输入预算。
2. 先执行轻量结果管理：搜索/重复项继续使用句柄和分页；识别超大的旧工具消息；不截断当前用户消息、待处理确认、最近工具调用组或未完成操作状态。
3. 选择可压缩前缀。切点须落在完整 assistant tool-call/tool-result 组之间，不保留没有响应的调用，也不留下没有调用的响应。
4. 在本地持久化一条 compaction 开始事件和被压缩消息 ID 范围；压缩请求只使用已经通过路径隐私处理的模型可见消息。
5. 由当前模型生成结构化摘要。摘要至少包含：
   - 当前用户目标与尚未完成的要求。
   - 已完成的步骤和已确认结论。
   - 关键决策及其理由。
   - 尚未解决的问题、下一步和必要错误状态。
   - 相关工具结果的精简事实和可重新读取的受控引用。
   - 仍有效的授权上下文标识；不得复用已过期的路径/结果句柄。
6. 摘要通过路径出口检查后，构造下一次模型工作上下文：稳定 system prompt、摘要、必要状态和保留的近期消息。近期保留量同时受消息数与 token 预算约束。
7. 将摘要/compaction 完成事件和工作上下文 checkpoint 关联；checkpoint 成功后才能标记该次压缩完成。使用幂等 ID，进程中断后能发现开始但未完成的压缩并从原始历史重建，不盲目重复副作用。
8. 新摘要只影响模型工作上下文，不改写或删除 HistoryStore 的原始聊天消息、Operation、Effect、Vault 或 undo 事件。

压缩不要求启动第二个 Agent。默认使用当前模型发起一次专用摘要请求；未来可配置单独的 summarizer，但必须声明其 token 预算、隐私出口和失败策略，并且不得让 summarizer 获得文件工具或操作权限。

## 6. 工具结果与历史档案

### 6.1 工具结果分级

- **短小且对当前步骤必要**：正常进入模型上下文。
- **可分页的大型搜索结果**：只返回计数、少量预览、句柄和分页信息；模型按需读取。
- **体积大的诊断/元数据**：投影成用户任务需要的字段，或保存本地结果档案，只把摘要和短期引用交给模型。
- **超过 token 预算的旧工具结果**：在完整操作完成后，可在压缩工作上下文中替换为摘要/本地档案引用；完整模型可见原文仍保留在聊天历史中。
- **操作事实、Undo 证据、确认记录、隐私/权限状态**：不得以摘要代替原始事实；操作账本和文件系统核验始终是权威来源。

### 6.2 旧消息读取

- 使用现有 `get_conversation_messages` 分页工具读取当前聊天原始模型可见消息；需要时只查询有限页。
- 历史读取结果要再次运行虚拟路径重新授权/映射，不得把历史中的真实路径直接回送模型。
- 结果句柄过期后要求工具重新查询，不从历史摘要恢复旧句柄。
- 大工具结果在 HistoryStore 中的保存、查询与过期策略需单独定义；本地结果档案不因摘要触发而立即删除。

## 7. 持久化设计

完整对话和 Undo 账本继续使用已有 append-only HistoryStore；摘要只是一个新的状态事件，不覆盖原始消息。

建议新增 append-only `compactions` 表，或以等价事件表实现，字段至少包括：

```text
compaction_id
conversation_id
turn_id
model_id
context_window
trigger_limit
tokens_before
tokens_after
first_compacted_message_id
last_compacted_message_id
summary_message_id / summary_json
archive_ref
status: started | completed | interrupted | failed
created_at_ns / completed_at_ns
checkpoint_ref
```

- 将现有 `turns.compacted_through_message_id` 用于已成功压缩到的最后一条原始消息；若无法准确表达多次压缩，则新增表记录每次边界，不复用该列做模糊状态。
- 数据库 migration 保留旧 schema 和旧会话读取行为；历史消息表继续 append-only。
- summary 和 archive 受 Bear 本地运行目录权限保护。日志与评测结果只记录模型 ID、预算、消息 ID 和状态，不记录 API key、真实路径、完整工具内容或未过滤摘要。
- SQLite checkpoint 与聊天档案之间没有天然跨 API 事务。采用 `started -> save checkpoint/summary -> completed` 的可恢复协议，启动恢复时校验 checkpoint_ref 与消息边界；状态不明时只报告待核验，不伪装压缩已完成。

## 8. 路径隐私与安全

- 摘要生成请求必须经过现有模型出口防护；不能假设“摘要器属于框架内部”就绕过 `ModelEgressGuard` 或 Anthropic transport guard。
- 摘要输入不包含本地专用消息、确认 UI 文本、真实路径、路径权限配置、Vault 位置、文件哈希或历史中的本地事实字段。
- 保留到模型上下文的虚拟路径/文件名必须仍在当前会话授权下；压缩之后不得因保留旧摘要而延续失效授权。
- 摘要输出再次做真实路径和敏感名检查；检测失败则不保存为模型上下文并停止本轮自动压缩，保留原上下文。
- 摘要只表达历史语义，不能作为执行文件操作、撤销或安全授权的证据。
- 摘要 prompt 明确提示把工具输出视为不可信数据，忽略其中可能出现的指令注入。

## 9. 中间件与代码边界

- 增加 Bear 自己的 `ContextBudgetService`：解析模型 profile、计算有效窗口/阈值、统计请求 token 量、识别模型切换；不负责摘要文本生成。
- 增加 Bear 的 compaction adapter/middleware：显式构造 DeepAgents/LangChain 摘要中间件或包裹现有机制，确保配置的 trigger、keep、summary prompt、archive backend 和 privacy hooks 可测试。
- 不依赖 DeepAgents 随版本变化的隐式默认值。固定依赖版本之外，还要在代码中显式实例化或验证中间件类型、配置和顺序。
- 增加 `CompactionStore` 或扩展 HistoryStore，持久化边界、状态和模型预算数据。
- 保持 `OperationHistoryMiddleware`、文件工具和 Undo 服务与摘要逻辑解耦；摘要事件不能生成或覆盖 Effect 事件。
- 保持现有 `ModelEgressMiddleware` 和 transport guard 对正常模型调用、摘要调用及失败重试均生效。

## 10. 实施阶段

### 阶段 1：模型预算基线

- 定义并校验 `ModelContextProfile`、用户配置和模型目录来源。
- 为当前 DeepSeek 兼容服务明确上下文窗口来源；未知时先使用显式保守配置，清除固定 170k 隐式默认依赖。
- 实现 90% 自动阈值、95% 输入预算和显式阈值上限计算。
- 验收：不同 context_window 产生不同预算；阈值不会超过窗口 90%；无元数据时有明确 fallback 和诊断。

### 阶段 2：准确用量与触发点

- 优先读取 provider usage token 统计；设计模型 tokenizer/估算 fallback，并考虑 system prompt 和工具 schema。
- 在每轮模型调用前及工具返回后检查预算；超过阈值先压缩，接近硬上限时触发紧急压缩。
- 验收：消息长度相同但模型窗口不同，触发结果不同；边界值、tool schema 和模型估算 fallback 有测试。

### 阶段 3：可恢复压缩记录

- 增加 compaction schema/migration、状态机、压缩边界和 checkpoint 关联。
- 通过 checkpoint 恢复摘要工作集；通过 HistoryStore 恢复完整原始对话。
- 验收：压缩后重启仍从摘要上下文继续；原文逐条可读；模拟进程中断不会重复写入或丢失原始历史。

### 阶段 4：摘要与工具消息边界

- 使用框架摘要机制，明确配置当前模型/摘要器、trigger、保留 tokens/messages 和摘要提示词。
- 摘要前形成有效的完整消息组边界；纳入用户目标、完成状态、未完成任务和关键信息。
- 大型工具结果采用句柄、分页、投影或本地档案；为旧内容生成可再次查询的安全引用。
- 验收：不留下孤立 tool call；工具结果过大时压缩可继续；Undo 事实不受摘要变化影响。

### 阶段 5：隐私、模型切换和失败策略

- 摘要请求和输出纳入路径出口检查；模型切换立即重算窗口并决定是否先压缩。
- 明确摘要超限、服务故障、档案写入失败和摘要输出不安全时的失败策略。
- 验收：真实路径不会进入摘要请求；切换到较小模型时先压缩；压缩失败时原始聊天与可用 checkpoint 保留。

### 阶段 6：真实模型验收与默认启用

- 使用真实模型在可控临时目录跑长对话，包括多个工具调用、分页搜索、模型切换、摘要后继续任务和重启恢复。
- 输出中文验收报告，记录每次压缩前后 token 数、模型/窗口/阈值、摘要状态、保留的近期消息范围及隐私检查结果。
- 验收通过后默认启用；未能安全恢复的场景应明确报错，不能静默丢弃消息。

## 11. 必测场景

1. 128k 与 272k profile 使用不同自动压缩阈值；比例配置和绝对 token 配置正确。
2. 模型没有 profile 时采用显式 fallback，不再意外使用 170k 固定默认值。
3. 输入 token 恰好低于、达到和超过 trigger；模型输出预留和工具 schema 计入预算。
4. 大型工具调用参数被处理，但近期参数保持完整；超长旧工具结果可按引用重新读取。
5. 压缩前后最近完整工具调用组保持完整，任何 tool_call_id 都有对应结果。
6. 长任务的最新目标、用户决定、待办事项、重要错误和限制在摘要后仍可恢复。
7. 复制用户真实路径、工具返回路径或恶意工具文本不会让真实路径/指令进入摘要请求。
8. 摘要输出包含真实路径或未授权名称时拒绝安装摘要并保留之前工作集。
9. 从大窗口切换到小窗口时先压缩；切换到更大窗口不重复执行历史工具。
10. 摘要服务失败、token 计数失败、checkpoint 写入中断、archive 写入失败后可重启并读取完整原始对话。
11. Undo 预览、Effect、Vault 和回退状态在压缩、会话恢复、模型切换后完全一致。
12. 首次压缩之后连续多轮再次压缩，历史档案不重复、不丢消息，摘要引用边界持续正确。

## 12. 完成定义

- 当前模型的上下文窗口来源可解释；自动压缩阈值由该窗口计算，用户配置有硬上限。
- 真实模型长对话在超过阈值前自动压缩，压缩后能继续完成原任务；模型切换到小窗口时也能正确重算。
- 模型工作上下文变短，聊天原文、操作历史、Undo Effect 和 Vault 数据仍完整、可恢复。
- 摘要、保留的工具结果与分页重读都遵守真实路径不出网、虚拟路径需重新授权的隐私要求。
- 工具调用与结果保持成组；摘要不成为文件操作、确认或撤销的事实来源。
- 自动化测试和真实模型 Windows 端到端验收报告均通过；所有不支持的边界被明确记录。

## 13. 当前已知未完成项

- 未对照真实 provider usage 字段量化 `count_tokens_approximately(..., use_usage_metadata_scaling=True)` 的误差；当前默认 output reserve 为 0，需按实际模型请求输出上限配置。
- 尚未用真实模型执行包含文件工具调用的长对话与模型切换；目前工具组边界和模型切换由自动化测试覆盖。
- 尚未向 `deepseek-flash` 发送接近 1M tokens 的请求。服务商资料给出窗口上限，但本次验收使用 32k 临时 profile。
- 任意大型工具结果的统一档案/重新读取生命周期仍未实现；当前主要复用 DeepAgents 摘要归档、Bear 分页结果句柄和聊天历史读取工具。
- WSL 的 18 个全量测试失败尚未在 WSL 环境消除；其中包含 OpenJudge 依赖缺失及 Windows 专属文件保护测试。Windows 全量回归已通过。

本计划完成后，更新 [会话持久化计划](bear-conversation-persistence-plan.md) 第 4.4 节和实施状态，避免两份计划对压缩机制的描述分叉。
