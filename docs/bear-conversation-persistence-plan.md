# Bear Agent 对话与撤销持久化实施计划

## 执行进度（2026-11-18）

- 已完成基础实现：SQLite schema v3 前向迁移；聊天消息、Turn 与 Operation 关联；本地消息和模型可见消息分离；持久 SQLite checkpoint 接入 CLI；聊天选择/续聊/新建和分页查看；Turn 逆序撤销预览；跨进程单聊天写锁；启动时识别中断 Turn；当前会话历史只读工具；显式模型上下文预算、Bear 摘要中间件和追加式压缩状态事件。
- 已通过定向测试：schema 迁移、消息隐私分离、同一 `conversation_id` 续聊、多轮存档、Turn 与 Operation 关联、Turn Undo 逆序预览、历史工具会话隔离、压缩事件与 checkpoint 关联、中断恢复、工具调用组边界；压缩/checkpoint 集合在 WSL 为 23 passed，在 Windows 为 8 passed。
- 已通过 Windows checkpoint 重开测试：关闭 HistoryStore 和 SQLite checkpointer 后重开，可恢复摘要工作上下文和原始聊天，压缩事件仍关联原 checkpoint，并能继续同一 thread。
- 已在 Windows + DeepSeek 真实模型运行受控长对话：8 轮中产生 2 次摘要并关联 checkpoint，原始消息保留；摘要默认提示中的本地归档路径被出口守卫拦截后，已移除不适用的框架媒体归档说明并通过复验。报告见 `evals/results/context-compaction-live/report.md`。
- Windows Python 3.11 全量 pytest：269 passed、7 skipped、0 failed；已补装 pytest、`py-openjudge==0.2.5` 和 `langgraph-checkpoint-sqlite==3.1.3`，`pip check` 无依赖冲突。WSL 全量 pytest 此前为 239 passed、19 skipped、18 failed；失败来自 WSL 缺少 OpenJudge 评分依赖及 Linux 不支持 Windows 文件句柄保护用例。
- 上下文压缩阶段已完成计划内的模型 profile、预算中间件、压缩事件持久化、checkpoint 重开、隐私出口和真实模型长对话验收。尚未覆盖真实文件工具参与的长对话、provider token 用量误差测量和接近模型最大窗口的请求；详见[上下文压缩实施计划](bear-context-compaction-plan.md)的未完成项。

## 1. 目标

让 Bear Agent 支持：

- 退出程序后仍能查看之前的聊天记录。
- 用户可选择继续已有聊天，或明确新建聊天。
- 继续聊天时恢复 LangGraph Agent 状态，而不是只把旧消息展示出来。
- 长对话可压缩模型上下文，但不删除完整本地聊天档案。
- 每轮对话产生的工具操作都能关联到聊天和具体轮次。
- 文件操作、撤销记录和 Bear Vault 在程序重启后仍可查询、预检和恢复。
- 对话持久化、模型上下文、操作账本和 Vault 各自保存不同事实，避免互相冒充。

## 2. 设计原则

1. **聊天记录与模型上下文分离。** 聊天档案用于展示、搜索和审计；LangGraph checkpoint 用于恢复图状态；当前送给模型的上下文只是完整档案的一个受 token 限制的工作集。
2. **撤销依据来自本地事实。** Undo 只读取 Operation、逐文件 Effect、Vault 和当前文件系统状态，不从模型回复或聊天摘要猜测恢复方式。
3. **稳定 ID 贯穿生命周期。** `conversation_id` 标识一次聊天；`turn_id` 标识一次用户提交及其 Agent 工作；`operation_id` 标识一次工具操作；`effect_id` 标识该操作对单个对象造成的副作用。
4. **历史只追加，恢复也写新记录。** 不删除或改写已经发生的 Operation/Effect。成功撤销时追加 Undo Operation，并将其关联到原 Effect。
5. **本地敏感数据不进入模型。** 原始真实路径、Vault 路径、文件身份、哈希和完整撤销证据只保存在本机受保护目录。模型 checkpoint 和模型可见聊天文本只使用经过隐私网关处理的虚拟路径。
6. **不把压缩当作归档。** 自动摘要可以替换模型当前上下文里的旧消息，但完整聊天记录和操作事实继续保留在本地持久化层。

## 3. 当前基线与缺口

| 模块 | 当前实现 | 本计划补齐内容 |
| --- | --- | --- |
| Agent 状态 | `backend/agents/loop.py` 默认使用 LangGraph `MemorySaver`，仅在进程内有效 | 使用可持久化 checkpointer；按 `conversation_id` 恢复同一 thread |
| CLI 生命周期 | `chat_loop` 启动时创建一个新 conversation；会话 ID 被用于 LangGraph thread | 提供历史选择、继续、显式新建、关闭和归档流程 |
| 对话文本 | 事件可被 CLI 输出，但没有完整的本地消息档案表 | 持久化用户输入、最终回复、工具调用和工具结果；支持分页读取 |
| 操作历史 | `HistoryStore` 已保存 Conversation、Operation 和追加式事件 | 给 Operation 增加 `turn_id`；补齐状态投影、恢复关联和迁移 |
| 文件 Effect / Vault | 已有逐文件事件、恢复预检及 Vault/Windows 恢复基础 | 确认对话恢复期间操作记录不混淆；完善重启后的未完成 Effect 核验 |
| 上下文压缩 | 由 DeepAgents/LangGraph 版本和默认中间件决定，项目未显式配置和验收 | 检查实际安装版本；明确摘要阈值、保留最近消息、结果卸载和隐私策略 |
| 数据目录 | 历史与 Vault 已规划并接入 Windows Bear runtime 目录 | 统一路径解析、权限、备份和恢复策略；禁止 Bear 文件工具访问运行数据 |

当前实现位置包括：`backend/agents/loop.py`、`backend/runtime/history_store.py`、`backend/runtime/undo_service.py`、`backend/runtime/vault_service.py`。本计划不替换已经存在的撤销机制，而是补上聊天恢复并建立两者间明确的轮次关联。

## 4. 持久化架构

```mermaid
flowchart LR
    UI[本地聊天界面] -->|conversation_id / turn_id| APP[Conversation Service]
    APP --> MSG[(本地聊天档案)]
    APP --> CP[(LangGraph 持久 Checkpointer)]
    APP --> AGENT[DeepAgents / LangGraph]
    AGENT --> TOOLS[工具与中间件]
    TOOLS --> OP[(Operation / Effect 账本)]
    TOOLS --> VAULT[Bear Vault]
    OP --> PREVIEW[本地撤销预检]
    VAULT --> PREVIEW
    PREVIEW -->|用户本地确认| RESTORE[补偿执行]
    RESTORE --> OP
```

### 4.1 聊天档案

使用现有 SQLite runtime 数据库扩展本地聊天记录能力。聊天档案是可查询、可展示的历史事实，不承担 LangGraph 图状态恢复职责。

最小数据模型：

```text
conversations
  id, title, status, created_at_ns, updated_at_ns, ended_at_ns,
  last_turn_id, schema_version

turns
  id, conversation_id, sequence, status, started_at_ns, ended_at_ns,
  model_id, checkpoint_ref, compacted_through_message_id

messages
  id, conversation_id, turn_id, sequence, role, content_json,
  tool_call_id, created_at_ns, visibility, source
```

约束：

- 一个 Conversation 下有多个 Turn；一个 Turn 下有有序的用户消息、Agent 消息、工具调用和工具结果。
- `messages` 对话事实采用追加写入。显示名、状态等可变投影可以更新，但不回写消息正文。
- `content_json` 使用结构化格式，保留文本块、多模态引用、tool call 与 tool result 的关联；不要只把消息转成不可逆的纯字符串。
- `visibility` 区分 `user_visible`、`model_context`、`local_only`。本地真实路径渲染、确认提示和安全诊断不得混进模型消息。
- 消息分页读取，限制每次返回条数；历史搜索返回消息 ID 和短摘要，打开详情时再加载内容。
- 用户重试或网络中断不得重复执行已完成的工具副作用；通过 `turn_id`、tool call ID 和现有幂等键识别重复提交。

### 4.2 LangGraph checkpoint

- 将默认 `MemorySaver` 替换为适合本地桌面应用的持久 checkpointer，优先评估 SQLite 实现；确认当前 LangGraph 版本、依赖包、异步/同步接口和并发限制后再落地。
- 主 Agent 每个 Conversation 使用稳定的 `thread_id = conversation_id`。不要每轮创建新 thread，也不要把固定字符串 `cli-session` 用作所有用户的 thread。
- 评测任务继续使用独立、临时且可清理的 thread ID，不进入用户的聊天档案和 Undo 历史。
- Checkpoint 保存 Agent 恢复所需的图状态；聊天档案仍保存用户可查询的完整交互。两种存储可以共用 SQLite 文件，但须使用独立表、清晰的迁移责任和备份策略。
- 恢复前验证 checkpoint 所属 Conversation、模型/provider 兼容性、schema 版本和权限上下文。不可用的 checkpoint 应报告状态并允许只读查看档案；不得默默以空状态覆盖旧状态。
- 生成真实路径的映射表、模型密钥、确认回调对象、临时文件句柄等进程内对象不能直接序列化进 checkpoint。恢复时重新创建隐私网关、当前会话授权和运行时依赖。

### 4.3 操作账本与 Undo

沿用现有 `conversations`、`operations`、`events`、Effect 证据和 Vault。新增 `turn_id` 关联，不把 Effect 记录复制到聊天消息中。

推荐关系：

```text
Conversation 1 --- N Turn
Turn 1 --- N Message
Turn 1 --- N Operation
Operation 1 --- N Effect
Undo Operation --- N 原 Operation / Effect
Effect --- 0..1 Vault Entry
```

- `operations` 增加 `turn_id`；迁移旧数据时允许为空，并保留原始 `conversation_id`。
- 预先写入 Operation/Effect 意图，再执行文件副作用；副作用完成后追加成功或失败证据。
- 程序崩溃后，只有开始事件而无终态的 Effect 保持“状态待核验”；重启时检查文件系统和 Vault，不自动重放工具。
- 单项 Undo 仍按 Effect 身份、内容、位置和 Vault 完整性进行预检；检查冲突后不覆盖人类/外部程序的修改。
- Turn Undo 作为可选操作，按该 Turn 的 Operation 完成顺序倒序规划；如有冲突，先整体报告，不执行任何项。
- Conversation Restore 继续按 Conversation 中的 Operation 倒序恢复。执行过程不是跨文件事务；每个成功补偿单独记账，失败后可重新预检剩余项。
- 对话删除、归档或上下文压缩都不自动删除 Operation、Vault 或恢复凭证。Vault 清理必须走独立的本地确认流程。

### 4.4 上下文压缩和大工具结果卸载

- Bear 通过 `ContextCompactionMiddleware` 显式替换 DeepAgents 默认 `SummarizationMiddleware`，由 `ContextBudgetService` 按模型解析窗口，默认 90% 触发、95% 作为输入预算，并保留最近 6 条消息。模型无可信 profile 时使用可配置且明确标记的 fallback。
- 使用框架摘要器和 approximate token counter；目前估算覆盖 system message、tools schema 和对话消息，并可使用 usage metadata scaling。provider usage 精度及 output reserve 仍需实机验证和配置。
- 压缩事件以 schema v3 append-only 形式记录。摘要装入工作上下文只记 `summary_installed`；完成 LangGraph turn checkpoint 后才记 `completed`。没有 checkpoint 的失败/中断会记为 `interrupted`，原始消息保持不变。
- 摘要请求应用 Bear 安全提示，摘要输出通过路径隐私 guard；模型切换时按预算字段重新解析 profile。受控真实模型长对话、checkpoint 重开和工具调用组边界测试均已通过；真实工具长任务与 provider usage 精度仍未覆盖，见 [上下文压缩实施计划](bear-context-compaction-plan.md)。
- 压缩前确保最新用户目标、尚未完成计划、关键决定、最近工具结果、虚拟路径授权状态和待处理错误能在后续上下文中恢复。
- 完整聊天档案和操作账本不压缩、不删除。仅模型工作上下文被摘要；模型若需要旧消息，应通过受控的本地历史查询工具按需读取，并重新做路径授权。
- 大型搜索结果、文件列表和诊断输出采用结果句柄或本地受控存储，模型上下文只保留摘要和分页入口。句柄属于会话运行数据，过期后须重新查询，不作为 Undo 证据。
- 摘要内容也视为模型输入：执行路径出口检查、虚拟路径映射和敏感信息过滤；摘要不得把原始真实路径带回 prompt。

## 5. 会话生命周期

### 5.1 新建聊天

1. 用户选择“新建聊天”，本地生成 `conversation_id`。
2. 以同一个 ID 创建 Conversation 记录、LangGraph thread/checkpointer namespace 和隐私会话上下文。
3. 为每一次用户提交创建递增序号的 `turn_id`。
4. 原始用户输入先经过本地路径识别、确认和虚拟化；模型可见内容才写入 model-context 消息及 checkpoint。
5. 以 `conversation_id`、`turn_id` 进入 Agent 调用；Operation History Middleware 将工具副作用关联到对应 Turn。
6. 完成、拒绝、取消、异常等结果都落档；Conversation 继续处于活动状态，直到用户结束或切换。

### 5.2 继续已有聊天

1. 展示本地 Conversation 列表：标题、最近时间、最后一条用户可见消息、状态和未解决操作数。
2. 用户选择继续后，读取 Conversation 元数据及其持久 checkpoint，不创建新 `conversation_id`。
3. 重建本地隐私服务、确认回调、当前权限上下文和必要的授权；旧虚拟路径句柄不能自动续用。
4. 核验未完成的 Operation/Effect；把未知文件系统状态列为待核验，不放进 Agent 的自动执行队列。
5. 追加新的 `turn_id` 并从原 thread 继续。若 checkpoint 缺失，提供“只读历史”或“从摘要新开分支”的明确选项，不伪装成完整续聊。

### 5.3 结束、切换和恢复

- `quit` 将当前 Conversation 标记为 ended，并 flush checkpoint 与待写消息；关闭应用窗口也执行同样的优雅关闭流程。
- 用户切换到另一聊天时结束当前 turn，但 Conversation 可以保持可恢复状态；切换不是新建，也不触发文件 Undo。
- “新建聊天”只生成新 Conversation，不清除历史、不清除 Vault，也不自动撤销之前的文件操作。
- 对已结束聊天继续时可以重新激活同一 Conversation，或从其历史 fork 新 Conversation；产品界面应区分这两种行为。
- 恢复某次聊天前的文件状态是独立的本地 Undo 流程，不应通过删除聊天消息或回滚 checkpoint 实现。

## 6. 数据一致性、崩溃恢复与并发

- SQLite 开启外键、WAL 和适当的同步级别；迁移使用 schema version，迁移前创建受保护备份，失败时保留原库。
- 消息、操作账本和 checkpointer 若分库，不能假设存在跨库事务。以 Operation/Effect 日志作为文件副作用事实来源；检查点写入失败不得导致工具副作用被重放。
- 对每次 Turn 记录状态：`created`、`running`、`completed`、`interrupted`、`failed`、`cancelled`。启动时把崩溃遗留的 `running` 标为需恢复检查，而非成功或失败。
- 落盘顺序建议：创建 Turn -> 追加模型可见用户消息 -> 创建 Operation/Effect 意图 -> 执行工具 -> 追加 Effect 结果 -> 保存工具/Agent 消息 -> 保存 checkpoint -> 完成 Turn。
- 每个 tool call 使用稳定幂等标识。重试遇到已完成 call 时返回已记录结果或要求核验，禁止再次移动、删除或覆盖文件。
- 同一 Conversation 同时只允许一个写入执行器。启动第二个写入器时使用 SQLite 锁/租约并给出“会话已在运行”提示；历史只读浏览可并发。
- UI 使用 checkpoint 最新版本号或 revision 检测过时页面；保存、恢复和摘要写入不得覆盖更新的 thread state。

## 7. 隐私、安全与数据保留

- 数据默认存于 Windows `%LOCALAPPDATA%\\Bear\\runtime` 下的受保护目录；WSL/Linux 开发环境采用用户私有目录。具体根目录由统一 runtime path resolver 提供。
- SQLite、checkpoint、聊天内容、原始路径映射、Vault、备份目录对 Bear 文件搜索/复制/删除/移动工具设为 BLOCKED，并从授权根中排除。
- 原始用户输入只可在本机隐私入口短暂处理；真实路径仅在确有本地历史展示需要时保存到 `local_only` 字段。默认持久化给模型看的虚拟化版本，避免真实路径进入模型 checkpoint。
- 对所有模型请求、模型可见工具输出、摘要输入和错误消息做真实路径出口扫描；用户界面本地显示路径由本地 renderer 还原。
- API key、模型供应商凭据、授权确认状态、进程内对象和未脱敏网络日志不得保存在消息或 checkpoint 中。
- 明确保留策略：聊天档案和操作历史是否无限期保留、Vault 保留期限/空间上限、备份数量和永久删除行为由用户设置；在用户确认前不自动清理仍可 Undo 的 Vault 条目。
- 删除聊天只删除/隐藏对话展示数据还是连同操作历史、checkpoint 和 Vault 一起清理，必须由清晰的分级 UI 决定；默认“归档聊天”不销毁可恢复数据。

## 8. CLI 与用户交互

首期 CLI 命令建议：

| 命令 | 行为 |
| --- | --- |
| `:chats` | 分页列出本地聊天和最近活动 |
| `:new` | 显式新建聊天 |
| `:resume <conversation_id>` | 恢复现有聊天 checkpoint 并继续 |
| `:show <conversation_id>` | 只读查看历史，不载入模型执行 |
| `:turns <conversation_id>` | 列出每轮用户请求、状态和相关操作 |
| `:undo <operation_id>` | 预检并本地确认后撤销单项工具操作 |
| `:undo-turn <turn_id>` | 预检并按逆序恢复某一轮操作 |
| `:restore <conversation_id>` | 预检并按逆序恢复该聊天的 Bear 文件操作 |

`:undo-turn` 仅在确认 Operation 全部具备可恢复证据后开放；未完成或冲突时展示真实路径和原因，但模型工具不得执行本地确认或绕过预检。

## 9. 分阶段实施

### 阶段 0：实现基线与依赖核验

- 记录当前 LangGraph、DeepAgents 版本及 checkpoint 包的真实版本和 API。
- 确认当前摘要中间件是否启用、触发规则、消息保留策略和工具结果卸载方式。
- 明确 SQLite 文件路径、Vault 路径、评测隔离路径和迁移版本；确认这些目录已被 Bear 文件工具屏蔽。
- 整理当前 Conversation/Operation/Effect schema，提出兼容迁移脚本和回滚方案。

**验收：** 有现状清单、schema 草案、兼容性记录；不改变用户数据、不迁移旧数据。

### 阶段 1：持久化 Agent checkpoint

- 增加并配置本地持久 checkpointer，替换 `MemorySaver` 默认值。
- 使用 `conversation_id` 作为稳定 `thread_id`；`run_task` 评测仍使用独立临时 ID。
- 创建/关闭/恢复 Conversation 的服务 API；异常退出后 checkpoint 可重新加载。
- 初始化时恢复必要的 runtime 服务，不序列化密钥、真实路径授权表或进程对象。

**验收：** 同一 ID 在进程重启后恢复 Agent 对话状态；新建聊天不串入旧 thread；数据库损坏时只报错，不静默覆盖。

### 阶段 2：聊天档案与历史选择

- 为 `turns`、`messages` 增加 schema migration 和 append-only API。
- 在输入、工具调用/结果、最终回复、取消和错误路径写入结构化消息。
- 实现 `:chats`、`:new`、`:resume`、`:show` 和分页列表。
- 保存隐私处理后的模型消息；如需本地展示原始路径，单独限制为本机字段并通过 renderer 展示。

**验收：** 重启后能查看完整消息顺序；续聊与只读浏览可区分；消息工具调用 ID 一一配对；模型请求无真实路径。

### 阶段 3：Turn 与操作历史关联

- 每轮创建稳定 `turn_id`，将其注入运行时上下文和 Operation History Middleware。
- 迁移 `operations.turn_id`，增加查询索引；旧 Operation 可为空并仍能按 Conversation 恢复。
- 将确认、策略拒绝、工具失败、部分成功与中断状态归入 Turn 事件；不修改已有 Effect 事实。
- 为 checkpoint 与消息记录保留可追踪 revision/last message ID。

**验收：** 能从某条用户请求定位该轮所有 Operation、Effect 和 Undo；也能从 Operation 回到具体聊天轮次。

### 阶段 4：恢复核验与 Undo 入口

- 启动扫描未结束 Turn、未终结 Operation 和未知 Effect；生成只读待核验列表。
- 增加按 Turn 逆序撤销预览；重用现有单项 Undo 的身份检查、冲突保护、本地确认及 Windows 句柄原语。
- 会话恢复先做完整预检；任一冲突则停止，不进行部分静默恢复。
- 完整记录 Undo Operation 和 `undo_of` 关系；执行部分失败后保留已完成事实，支持重新预检未完成项。

**验收：** 重启后用户可核查中断工具是否生效；已执行 Effect 不会因恢复 checkpoint 重放；Undo 不覆盖或删除外部变更。

### 阶段 5：上下文压缩与长对话

- 对实际版本配置/验证 DeepAgents summarization middleware；需要时为大工具结果增加受控 offload backend。
- 用上下文 token 预算触发摘要，保留最近对话和必要状态；将摘要 revision 与 Turn/checkpoint 关联。
- 为旧消息提供只读、分页、重新授权的回查能力；压缩不删除档案。
- 覆盖摘要提示注入、真实路径泄露、重要决定丢失和重复摘要等场景。

**验收：** 长对话超过配置阈值仍可继续；完整档案可读；摘要和后续模型请求无真实路径；摘要缺失时可从历史重新构建上下文或安全降级。

### 阶段 6：Windows 实机与升级验收

- 对现存用户数据库做备份迁移、重启恢复和损坏恢复演练。
- 验证进程强退、系统关机、并发启动、长对话压缩、评测隔离和 Vault 清理。
- 用真实模型执行“聊天恢复 -> 查询旧操作 -> 预检 -> 本地确认 -> Undo -> 核验”的端到端流程。
- 生成中文版报告：线程恢复率、消息完整性、Effect 核验结果、撤销结果、路径泄露扫描和所有跳过项。

**验收：** 所有必须场景在 Windows 临时目录通过；任何不可恢复操作明确标记；已有数据迁移成功且旧版本可回滚。

## 10. 必测场景

| 场景 | 预期结果 |
| --- | --- |
| 创建聊天、发多轮消息、正常退出后恢复 | 原 thread 和消息顺序恢复，追加新 Turn |
| 新建聊天后操作旧聊天 | 两个 Conversation 的消息、checkpoint、Operation 不串线 |
| 进程在工具副作用前退出 | 未执行项可识别，不自动重放危险工具 |
| 进程在副作用后、Effect 成功事件前退出 | 标记未知，启动核验文件与 Vault，再决定恢复可行性 |
| 文件已改变但 checkpoint 尚未保存 | 不因恢复 checkpoint 重做工具副作用；以 Effect 账本为准 |
| 模型响应已保存但 checkpoint 过期 | 提示档案与 Agent 状态不一致，执行受控恢复/只读模式，不静默覆盖 |
| 连续长聊触发自动摘要 | 摘要保留当前目标和必要状态；完整原始聊天仍可查看 |
| 摘要中包含真实路径或错误消息含路径 | 出口守卫阻止进入模型上下文并记录本地诊断 |
| 文件操作后人工编辑、替换、移走或占用原位置 | Undo 预检保留外部文件，冲突时停止 |
| 先移动后改名，然后恢复整个 Turn/Conversation | 按逆序撤销后续改名和先前移动；冲突时整体预检失败 |
| 删除、归档聊天或清理 checkpoint | 按 UI 明确选择执行；不隐式删除 Undo 证据/Vault |
| OpenJudge 运行多个用例 | 每例使用隔离 thread、临时历史库与 Vault；结束后按策略清理 |

## 11. 完成定义

本计划完成必须同时满足：

- 用户可查看、新建、结束和跨重启继续本地聊天。
- 恢复使用稳定 `conversation_id` 和持久 checkpoint；`turn_id`、消息、Operation 与 Effect 关系可查询。
- 完整聊天记录、模型工作上下文、文件操作账本和 Vault 职责分离。
- 对话压缩不删除聊天档案或 Undo 事实；长上下文继续运行并通过路径隐私验收。
- 未完成的工具副作用重启后需要核验，不自动重放。
- 单项 Undo、Turn Undo 和 Conversation Restore 均基于现有安全预检、权限边界、本地确认和追加事件。
- SQLite 迁移、备份、损坏处理、并发限制和数据保留策略有文档与验收记录。
- Windows 端自动化测试与真实模型端到端演示通过；报告列出失败、跳过、不可恢复和限制。

## 12. 不在本计划范围内

- 多设备聊天同步或云端聊天存储。
- 跨设备文件 Undo、完整文件版本控制或全盘快照。
- 自动合并模型修改与用户并发修改。
- 把长期用户偏好记忆并入 Undo 账本。
- 对永久删除提供虚假可撤销承诺。

## 13. 相关文档

- [文件操作回退实施计划](bear-undo-implementation-plan.md)
- [工具操作历史与恢复设计](bear-runtime-operation-history-design.md)
- [代码设计总览](code-design-overview.md)
