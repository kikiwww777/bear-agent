# Bear Agent 现有设计总览

本文整理 `backend/` 中的模块注释、docstring 和 Agent 系统提示词，描述当前代码表达的设计。具体行为以源码为准；[工具操作历史与恢复设计](bear-runtime-operation-history-design.md)是独立的后续方案，尚未接入当前运行链路。

## 1. 定位与运行链路

Bear Agent 是面向 Windows 本地文件系统的命令行助手。模型负责理解需求、判断处理优先级并调用专用工具；文件搜索、统计和变更由工具执行。会话通过 SQLite 检查点持久化，CLI 使用固定的 `cli-session` 线程标识；文件操作由 `HistoryStore` 追加记录，独立于对话检查点。

运行链路为：

```text
用户输入 → 路径虚拟化 → Agent / 模型 → 操作日志 → 工具过滤 → 可观测性 → 虚拟路径还原 → 出口检查 → 错误处理 → 工具策略 → 人工确认 → 文件工具
```

Agent 排除了框架自带的虚拟文件系统、执行和子 Agent 工具，因为它们不适用于当前 Windows 绝对路径及无沙箱的运行方式。过滤同时通过 harness profile 和 `ToolFilterMiddleware` 完成；后者在模型看到工具列表之前执行，避免模型调用不可用工具。

源码：[Agent 创建与系统提示词](../backend/agents/loop.py)、[工具过滤中间件](../backend/middleware/ToolFilterMiddleware.py)。

## 2. Agent 的文件整理流程

面对“清理目录”或“磁盘太大”等开放请求，系统提示词规定：先用目录统计了解总体分布，再查找重复文件，询问用户希望优先处理什么，随后按回答搜索或读取元数据，最后解释建议及理由。模型负责推理，工具负责提供数据；不能仅凭“清理”二字自行决定删除范围。

用户已经给出路径时，直接传入工具的路径参数。搜索得到的 `result_id` 可以继续传给复制、移动或删除工具，减少模型手工转录长路径列表的机会。永久删除前应先核对搜索结果。

源码：[Agent 系统提示词](../backend/agents/loop.py)。

## 3. 搜索与统计

搜索请求先转换为结构化的 `ParsedSearch`，再交给不同引擎处理。Everything 引擎将字段翻译为 Everything 查询语法；`WalkEngine` 直接依据字段扫描和过滤，因此降级时不需要重新解析搜索字符串。

`FallbackSearcher` 按 Everything SDK、`os.walk` 的顺序尝试搜索，并在异常或超时后重试。`file_stats` 为减少线程池开销，直接先调用 Everything，再用 `os.walk` 兜底。`os.walk` 受深度或结果数限制时，统计结果可能不完整；当前 `truncated` 仅在结果达到扫描数量上限时置为 `true`。

Everything SDK 客户端用 `ctypes` 调用 Windows DLL。由于 SDK 使用全局状态，调用由进程内锁串行化；DLL 的查找优先使用 `EVERYTHING_SDK_PATH`，再检查候选位置和常见安装目录。

源码：[搜索引擎](../backend/services/search_engines.py)、[Everything 客户端](../backend/services/everything_client.py)、[路径查找](../backend/utils/path_finder.py)、[目录统计](../backend/tools/file_stats.py)。

## 4. 结果句柄与缓存

搜索和查重采用“结果句柄 + 少量预览 + 分页”模式：完整结果保存在进程内缓存，首次工具响应只返回预览，后续通过 `result_id` 和页码读取。这主要用于控制进入模型上下文的结果量。复制、移动、删除工具也能用同一结果句柄取得文件列表。

`ResultCache` 使用锁保护访问、按最近使用顺序淘汰，默认保留 100 个条目，访问超时为 1 小时，预览大小为 20。缓存仅存在于当前进程；过期或重启后，旧句柄不可用。统一的结果提取函数会将查重组展开为文件列表，让文件操作工具同时接受搜索和查重结果。

源码：[搜索工具](../backend/tools/search_files.py)、[查重工具](../backend/tools/find_duplicates.py)、[结果缓存](../backend/utils/result_cache.py)、[结果模型](../backend/models/__init__.py)。

## 5. 查重与文件分析

查重分两轮：先按文件大小归组，再对候选文件分块计算 MD5；结果按可释放空间排序。为了让结果更适合人工清理，工具会跳过常见的系统、浏览器数据、开发环境和缓存路径或文件。这些过滤规则属于查重工具的产品选择，不是全局文件访问权限。

目录统计按类别、扩展名、一级子目录和大文件汇总。文件类别先按路径判断（例如系统目录、应用安装目录），无法判断时再用扩展名兜底。

元数据工具提供单文件完整读取和批量字段筛选两种模式。基础信息与按类型解析的扩展信息分层；扩展解析失败时返回空值，相关解析依赖按需导入。批量字段过滤使用 Pydantic 的结构化导出。

源码：[查重工具](../backend/tools/find_duplicates.py)、[文件类别](../backend/utils/file_categories.py)、[元数据工具](../backend/tools/file_metadata.py)、[目录统计](../backend/tools/file_stats.py)。

## 6. 文件变更工具

复制、移动、删除都支持两种输入：搜索/查重产生的 `result_id`，或者直接给出的 `sources` 路径列表。复制和移动遇到同名目标时支持 `skip`、`overwrite`、`error`，默认跳过；工具返回成功、失败等统计及失败文件明细。

删除默认调用系统回收站；显式设置 `to_recycle_bin=False` 才永久删除。重命名只接收新文件名，不接受包含路径分隔符的新路径，以免把重命名变成跨目录移动。

源码：[复制](../backend/tools/copy_files.py)、[移动](../backend/tools/move_files.py)、[删除](../backend/tools/delete_files.py)、[重命名](../backend/tools/rename_file.py)。

## 7. 权限、风险与人工确认

`ToolPolicyMiddleware` 集中执行工具参数修复、路径归一化、查询净化和路径权限检查。它用工具名到参数名的映射扩展新工具；`BLOCKED` 路径禁止访问，`READ_ONLY` 路径只允许只读工具。路径权限分为 `READ_ONLY`、`BLOCKED`、`ALLOW`，默认系统目录只读；用户配置保存在 `path_permissions.json`，查询时以最长路径前缀匹配，使子目录设置可以覆盖父目录。

`HumanConfirmMiddleware` 在工具基础风险上叠加文件数量、总大小、永久删除、目标已存在和系统目录等因素；单个小文件操作可降低一级风险。最终风险达到 `MEDIUM` 时，CLI 展示操作摘要并等待确认。摘要使用自然语言、文件样本、来源及目标路径，避免只向用户展示内部工具名。

源码：[工具策略](../backend/middleware/ToolPolicyMiddleware.py)、[路径权限](../backend/utils/path_permissions.py)、[权限设置工具](../backend/tools/set_path_permission.py)、[人工确认](../backend/middleware/HumanConfirmMiddleware.py)。

## 8. 错误与可观测性

`ToolErrorMiddleware` 将常见异常转换为包含错误码、是否可重试及建议的结构化错误，供 Agent 决定下一步。它不在中间件层重复做复杂重试；搜索重试交由搜索器负责。

`ObservabilityMiddleware` 记录 Agent、模型和工具调用的关键事件及耗时，用于调试、性能分析和运行日志。这里的日志不等于持久化、可撤销的操作历史。

源码：[错误处理中间件](../backend/middleware/ToolErrorMiddleware.py)、[可观测性中间件](../backend/middleware/ObservabilityMiddleware.py)。

## 9. 与后续设计的边界

删除默认进入同卷 Vault，撤销与冲突预检由 `backend/runtime/` 实现：`HistoryStore` 追加记录、`UndoService` 依据日志计算补偿计划、`VaultService` 负责不覆盖归档。设计背景见[工具操作历史与恢复设计](bear-runtime-operation-history-design.md)。

本文件仅整理代码中已有的设计说明，不代表所有注释都已经过实际运行验证。若注释与实现发生偏差，应先核对源码和测试，再更新本文。
