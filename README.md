# Bear Agent

> 面向 Windows 的本地文件管理 Agent：让模型在**看得见结果、管得住风险、退得回去**的前提下，替你整理电脑。

<p>
<img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white">
<img alt="LangChain" src="https://img.shields.io/badge/LangChain-0.3+-1C3C3C">
<img alt="LangGraph" src="https://img.shields.io/badge/LangGraph-0.3+-FF6B35">
<img alt="DeepAgents" src="https://img.shields.io/badge/DeepAgents-0.7+-4B8BBE">
<img alt="Platform" src="https://img.shields.io/badge/Platform-Windows-0078D4?logo=windows&logoColor=white">
<img alt="License" src="https://img.shields.io/badge/License-MIT-green">
</p>

用户先让 Agent 找出一批 PDF，再用后续对话指定筛选、重命名和归档规则；Agent 调用本机工具执行，高风险动作逐次确认，每一轮文件变更都可以按轮次撤销。

**English**: Bear Agent is a Windows file-management agent built on DeepAgents / LangGraph. It combines Everything-indexed search, handle-based batch operations, a virtual-path privacy boundary, a policy + human-confirmation pipeline, and a durable SQLite operation journal that supports per-turn undo with conflict detection. See [English Abstract](#english-abstract).

---

## 一、解决什么问题

通用 Agent 直接操作本地文件有三个绕不过去的问题，Bear Agent 的架构基本是围绕它们展开的：

| 问题 | 现象 | 本项目的做法 |
| --- | --- | --- |
| **上下文被路径淹没** | 一次搜索返回上千个文件，全部塞进上下文，模型很快超预算并开始"忘记"原始需求 | 结果句柄 + 预览分页：只把 20 条预览交给模型，完整列表留在本地缓存，后续工具凭 `result_id` 读取 |
| **真路径泄漏给模型** | 文件路径里往往带用户名、客户名、项目代号，一旦进入模型请求就出去了 | 虚拟路径映射：模型只见 `/vfs/f/<32位hex>`，本地还原后执行，请求发出前还有一道出口检查 |
| **批量操作不可回退** | 移动 / 删除 / 覆盖一旦执行，模型无法保证能复原，用户只能信任它 | 追加式操作日志 + 确定性补偿计划 + 同卷 Vault，撤销前逐文件校验 inode，冲突则拒绝执行 |

## 二、核心能力

- **检索与统计**：按关键词、通配符、扩展名、大小、时间、目录搜索；Everything SDK 优先，`os.walk` 兜底；统计目录容量、类型/扩展名分布与大文件。
- **查重**：先按大小归组，再分块 MD5 确认；结果按可释放空间排序，并自动跳过系统目录、浏览器数据和缓存路径。
- **元数据**：读取图片 EXIF、PDF / Office 属性、音视频信息，支持单文件全量与批量字段筛选两种模式。
- **批量文件操作**：复制、移动、删除、重命名，支持 `result_id` 或显式路径列表两种输入。
- **电脑知识库**：把磁盘、目录结构和软件概况整理成本地可检索 Wiki，新会话可直接查阅电脑概况。
- **Bash 后备**：专用工具覆盖不到的任务转交 Bash，经用户本地确认后执行。
- **可撤销**：按交互轮次生成撤销计划，冲突预检通过才执行。

## 三、架构

```mermaid
flowchart TB
    subgraph Local["本机（模型不可见）"]
        U[用户输入] --> GW[InputPrivacyGateway]
        GW -->|"/vfs/f/…"| M
        RENDER[LocalDisplayRenderer] --> OUT[终端输出真实路径]
        T[文件工具 / 知识库工具 / Bash]
        T --> CACHE[(ResultCache<br/>完整结果列表)]
        T --> HIST[(HistoryStore<br/>SQLite WAL)]
        T --> VAULT[(Vault<br/>同卷归档)]
    end

    subgraph Agent["Agent（模型可见）"]
        M[DeepAgents Agent] --> MW[中间件管线]
        MW --> M
    end

    MW --> T
    T -->|"预览 + result_id"| MW
    HIST --> UNDO[UndoService]
    VAULT --> UNDO
    UNDO --> OUT
```

**中间件管线**（`backend/agents/loop.py`，按模型请求与工具调用的实际顺序）：

| 顺序 | 中间件 | 职责 |
| --- | --- | --- |
| 1 | `OperationHistoryMiddleware` | 把工具结果写入本地操作日志，不把日志内容放进模型消息 |
| 2 | `ToolFilterMiddleware` | 在模型看到工具列表之前裁剪不可用工具 |
| 3 | `ObservabilityMiddleware` | 记录 Agent / 模型 / 工具调用事件与耗时 |
| 4 | `VirtualPathMiddleware` | 本地还原虚拟路径，原始失败信息不进入模型状态 |
| 5 | `ModelEgressMiddleware` | 模型调用前检查上下文中是否残留真实路径，命中即失败关闭 |
| 6 | `ToolErrorMiddleware` | 把异常转成带错误码与可重试标记的结构化错误 |
| 7 | `EvaluationSandboxMiddleware` | 评测模式下拒绝解析到用例根目录之外的路径 |
| 8 | `ToolPolicyMiddleware` | 参数修复、路径归一化、查询净化、路径权限检查 |
| 9 | `HumanConfirmMiddleware` | 叠加文件数量、总大小、永久删除等因素计算风险并请求确认 |
| 10 | `EvaluationSandboxMiddleware` | 工具执行后再次校验落点 |
| 11 | `ContextCompactionMiddleware` | 按模型上下文预算触发摘要压缩，并保存本地审计记录 |

### 请求链路

```text
用户输入 → 路径虚拟化 → Agent/模型 → 工具过滤 → 可观测性 → 虚拟路径还原
        → 出口检查 → 错误结构化 → 权限策略 → 人工确认 → 工具执行
        → 结果投影（预览 + 句柄）→ 终端还原真实路径
```

## 四、关键设计

### 1. 虚拟路径隐私边界

用户粘贴的绝对路径在**进入 Agent 状态之前**就被 `InputPrivacyGateway` 替换为 `/vfs/f/<32位hex>`（文件）或 `/vfs/d/<32位hex>`（目录）。模型在整个会话里只操作这些不透明地址；工具执行时由 `VirtualPathRegistry` 在本地还原。

- 映射只存在于进程内，不落盘，闲置 1 小时后失效。
- 搜索、查重、统计结果进入模型历史前按字段白名单转换；重命名目标会转成 `name_<hex>` 引用。
- 模型请求发出前，`ModelEgressGuard` 对最终序列化的请求体再做一次真实路径扫描，**失败关闭**而不是告警继续。
- 终端展示走 `LocalDisplayRenderer`：用户在本地看到真实路径，但这些展示不写回模型历史。

### 2. 工具安全与应用层沙盒

- **路径权限**：`READ_ONLY` / `BLOCKED` / `ALLOW` 三档，按最长路径前缀匹配，子目录设置可覆盖父目录；`C:\Windows`、`Program Files`、回收站默认只读。
- **风险分级**：在工具基础风险上叠加文件数量、总大小、永久删除、目标已存在、是否系统目录；单个小文件操作可降一级。
- **确认即审计**：同一轮的工具调用、确认决定与执行结果共享 `tool_call_id`，既能定位是哪一步出错，也能按轮次生成撤销计划。
- **评测沙盒**：评测模式启用后，任何解析到用例根目录之外的路径都会被拒绝，防止 Agent 在评测中"越界"拿分。

### 3. 可撤销操作与 Vault

撤销不是"再执行一次反向操作"，而是基于本地日志计算**确定性补偿计划**：

- `HistoryStore` 是追加式 SQLite 日志（WAL + `synchronous=FULL`），记录每次文件变更的前后状态。
- `UndoService` 只依据日志重建计划，不使用模型生成的文本作为证据。
- 执行前逐文件核对 `(device, inode, birth_ns)`：文件被换过、被改过或目标已存在，都会拒绝该次撤销而不是覆盖。
- 删除默认进入同卷 Vault（`renameat2(RENAME_NOREPLACE)` 语义的原子重命名），保证不覆盖既有文件。

### 4. 持久化会话与上下文预算

- LangGraph `SqliteSaver` 检查点落盘，进程退出后会话可恢复。
- 上下文窗口按模型 profile 解析：内置 DeepSeek 官方模型目录（`deepseek-flash` 1,048,576 token），未知模型回退 65,536；可用 `BEAR_MODEL_CONTEXT_PROFILES` 覆盖。
- 默认在窗口 90% 触发摘要压缩，95% 作为可用输入预算，并预留输出 token。
- 压缩过程保留本地审计记录，不把摘要决策"黑箱化"。

### 5. 电脑知识库（OpenWiki）

`ComputerSnapshotCollector` 只采集**结构与软件概况**，不读取文件内容；目录根必须显式授权，空根列表意味着不扫描任何目录。

采集结果写入本地 `computer-state` 仓库，由 OpenWiki 编译成 Markdown Wiki。Agent 通过 `search_computer_knowledge` / `read_computer_knowledge` 两个**只读**工具查询，涉及具体文件时再调用实时工具核实。

### 6. 结果句柄与缓存

`ResultCache` 以锁保护、按最近使用淘汰，默认保留 100 条、访问超时 1 小时、预览 20 条。复制 / 移动 / 删除工具可以直接接收 `result_id`，避免模型手工转录长路径列表——这既是上下文优化，也是**正确性**优化。

## 五、评测

评测分三层，`evals/` 下同时提供执行器、评分器与报告生成：

| 层 | 规模 | 说明 |
| --- | --- | --- |
| 单元与集成测试 | **34 个文件 / 284 个测试函数** | 工具、中间件、隐私边界、撤销、上下文预算、持久化 |
| 核心场景用例 | **12 个**（`evals/cases/`，S01–S12） | 搜索、复制、移动、重命名、冲突跳过、查重、只读、确认拒绝 |
| 外部基准用例 | **67 个**（`evals/external_cases/`） | 由外部测试集转换而来，覆盖多工具组合 |
| 多轮多工具场景 | **24 个**（A–F 六组） | 记忆、跨轮引用、中途重启、撤销冲突、Bash 越权等 |

多轮场景在**真实 Windows 文件系统**上执行，每个阶段独立进程启动，逐用例隔离沙箱。评分通过 OpenJudge（`py-openjudge`）把授权事件、工具轨迹与最终文件状态和预期逐项比对，并区分"Agent 执行失败"与"评测记录缺失"两种情况。

```powershell
# Windows 侧执行
python -m evals.run_bear --suite core --output evals\results\run-001
# 评分侧生成报告
python -m evals.evaluate --input evals/results/run-001 --report evals/results/run-001/report.md
```

评测产物写入 Git 忽略的 `evals/results/`。

## 六、快速开始

### 环境要求

- Windows 10/11
- Python 3.11+
- [Everything](https://www.voidtools.com/downloads/) 与 [Everything SDK](https://www.voidtools.com/support/everything/sdk/)（缺少 SDK 时自动降级为 `os.walk`，速度与完整性都会下降）
- 可用的 Anthropic 兼容模型服务

### 安装

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

若 PowerShell 阻止激活脚本，先执行 `Set-ExecutionPolicy -Scope Process Bypass`。

### 配置

```powershell
Copy-Item .env.example .env
```

填写 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_MODEL`。其余变量见 [.env.example](.env.example) 与 [上下文压缩计划](docs/bear-context-compaction-plan.md)。`.env` 已被 Git 忽略。

### 启动

```powershell
python main.py
```

```text
查找 D:\Downloads 中大于 500MB 的视频文件
统计 C:\Users\me\Documents 的空间占用
找出 E:\Archive 中重复的 PDF 文件
```

输入 `quit` 退出。路径建议加引号：`"C:\Users\Me\My Documents\report.pdf"`。

### 维护命令

```powershell
python main.py --refresh-computer-knowledge --knowledge-root D:\Documents
python main.py --compile-computer-wiki --knowledge-root D:\Documents
python -m evals.cleanup --max-age-days 30
```

## 七、项目结构

```text
.
├── main.py                      # CLI 入口与知识库维护命令
├── backend/
│   ├── agents/                  # Agent 组装、系统提示词、交互循环
│   ├── middleware/              # 11 个中间件（见上表）
│   ├── privacy/                 # 虚拟路径、输入网关、出口检查、路径投影
│   ├── runtime/                 # 操作日志、撤销、Vault、检查点、上下文预算
│   ├── services/                # Everything 适配、电脑快照、OpenWiki 集成
│   ├── tools/                   # 10 个文件工具 + 知识库工具 + Bash 后备
│   ├── models/                  # 结果/快照数据模型
│   └── utils/                   # 路径权限、结果缓存、格式化、安全
├── evals/                       # 执行器、评分器、用例、报告
├── tests/                       # 34 个测试文件
└── docs/                        # 设计文档
```

## 八、安全边界与已知限制

- 路径隐私模式**不是操作系统沙箱**：文件操作仍按本机账户权限与人工确认规则执行。
- 模型仍能看到用户发送的自然语言与搜索词，不要在对话里直接写入需要保密的客户名。
- 结果句柄与虚拟路径映射都只存在于进程内，重启后旧句柄失效。
- `run_bash` 不受 Bear 自动撤销保护，执行前请核对命令与工作目录。
- 目录扫描存在深度与数量上限，统计结果可能被截断（`truncated` 标记）。
- Everything SDK 使用全局状态，调用由进程内锁串行化，高并发搜索会排队。

## 九、技术栈

LangChain · LangGraph · DeepAgents · Python 3.11 · SQLite(WAL) · Everything SDK(ctypes) · OpenWiki · OpenJudge · Rich

## English Abstract

Bear Agent is a Windows file-management agent built on DeepAgents and LangGraph. It is designed around three failure modes of naive file agents: context flooding from raw paths, leakage of real filesystem paths into model requests, and irreversible batch operations.

The design has four parts. **Handle-based results** keep only a 20-item preview in the model context while the full result set stays in a local cache addressed by `result_id`. **A virtual-path boundary** rewrites every pasted absolute path into `/vfs/f/<hex>` before it enters agent state, restores it only inside the local tools, and re-scans the fully serialized model request before egress, failing closed. **A policy and confirmation pipeline** of eleven middleware layers normalizes paths, enforces `READ_ONLY`/`BLOCKED`/`ALLOW` permissions, and escalates risk by file count, size, permanence and target existence. **A durable operation journal** in SQLite (WAL, `synchronous=FULL`) records before/after state so per-turn undo is computed deterministically from the log, verified against `(device, inode, birth_ns)` before any file is touched, and staged through a same-volume vault using atomic no-replace renames.

Evaluation runs on real Windows filesystems: 284 unit and integration tests, 12 core scenarios, 67 external benchmark cases, and 24 multi-turn multi-tool scenarios executed in isolated per-case sandboxes, graded by OpenJudge against authorization events, tool traces and final file state.

## License

MIT
