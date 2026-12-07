# Bear-Agent 接入 OpenWiki 电脑知识库计划

状态：面试演示原型，采集、脱敏和 Bear 侧查询已实现；Windows 自动采集与 OpenWiki MCP 检索尚未接通，LLM 生成曾多次中断

## 实施状态

当前能演示的是 WSL 内的采集、脱敏、OpenWiki 调用边界和 Bear 只读查询工具。`ComputerSnapshotCollector` 在 WSL 进程中采到的是 WSL/Linux 视角。Windows 版本、Windows 服务状态和 Windows 目录树曾用 PowerShell 与 Bash 单独采集，保存成补充记录，尚未接入统一的自动采集入口。当前快照会生成 `/vfs/...` 虚拟标识，但尚未接入可逆的路径注册表；面试时应说“模型侧快照使用虚拟标识”，不要声称虚拟路径到真实路径的完整映射已接入 Wiki。

OpenWiki CLI 已安装并构建，`OpenWikiRunner` 会把 Bear `.env` 中的兼容模型配置转换为 OpenWiki 所需环境变量。此前运行发生过缺失父目录导致的 `ENOENT` 恢复错误、worker 未调用 `submit_plan` 或 `submit_page`，以及模型服务 HTTP 402。OpenWiki 留有中断检查点，曾生成的英文页面和后来补写的中文页面并不构成一次完整的 OpenWiki 生成验收。

Bear 侧目前通过本地 Markdown 关键字适配器搜索和读取页面。OpenWiki MCP 的 FTS 检索接口尚未接入 Bear。当前编译入口每次都会重新采集；启用编译时会调用 OpenWiki，快照 UUID 和时间戳每次变化，可能让 OpenWiki 重新处理页面并再次产生模型费用。因此只查 Wiki 时不要运行编译入口；后续应拆开“只采集”和“付费生成”，并按内容变化决定是否编译。

上述边界必须在演示和简历中如实描述。这个项目的面试价值不依赖于把所有功能说成已完成：它可以作为一个有明确问题定义、数据边界、失败记录和后续迭代方向的工程原型来讲。完成 Windows 自动采集、稳定的 OpenWiki 生成验收和按内容变更触发更新后，才能称为稳定闭环；MCP FTS 是可选实现，不是核心采集链路的前提。

## 面试演示口径

### OpenWiki 怎么拿到数据

OpenWiki 本身不扫描电脑，也不遍历用户磁盘。数据由 Bear-Agent 的本机采集器读取，脱敏后写入本地仓库；OpenWiki CLI 再把仓库中的快照文件作为证据交给模型，整理成 Markdown 知识页。

```mermaid
sequenceDiagram
    participant U as 用户
    participant B as Bear 本机采集器
    participant P as 脱敏与本地仓库
    participant O as OpenWiki CLI
    participant L as 模型服务
    participant Q as Bear 查询工具

    U->>B: 请求刷新，目录范围由用户显式授权
    B->>B: 读取系统、磁盘、工具状态和授权目录摘要
    B->>P: 写入结构化 JSON 快照
    P->>P: 路径虚拟化、敏感字段清理、记录来源和有效期
    P->>O: 提供脱敏仓库
    O->>L: 请求依据仓库证据整理知识页
    L-->>O: 返回 Markdown 内容
    O->>P: 写入本地 Wiki 页面和运行状态
    Q->>P: 搜索或读取已有页面
    P-->>Q: 返回相关段落和新鲜度
```

一次刷新可以分成五步：

1. **采集**：`ComputerSnapshotCollector` 使用 Bear 进程所在系统的 Python/OS 接口读取操作系统信息、CPU 数、可见文件系统容量和工具能力。目录只扫描 `BEAR_KNOWLEDGE_ROOTS` 明确配置的根目录；没有配置时目录结果为空，不会默认扫描用户主目录。
2. **限量摘要**：授权目录只统计文件数、目录数、总大小和扩展名分布，默认最多深入 3 层、检查 2000 个条目。不打开文件内容，也不输出完整文件名清单。当前目录条目是否截断有记录，但各类采集失败尚未统一映射到快照分区状态，仍需补齐。
3. **脱敏落盘**：`SnapshotRedactor` 和 `ComputerStateRepository` 将采集结果写成分区 JSON、manifest 和 `sanitized/latest-snapshot.md`。写入仓库前将根路径转换为 `/vfs/...`，清除敏感字段。默认仓库位于本机 `~/.bear/computer-state/`；Windows 原生运行时使用 `%LOCALAPPDATA%\\Bear\\computer-state`。
4. **生成页面**：只有显式执行编译流程时，`OpenWikiRunner` 才启动本机 OpenWiki CLI。OpenWiki 读取脱敏仓库并调用配置的模型服务，模型依据这些文件生成或更新 Markdown。OpenWiki 生成失败、中断或遇到余额不足，都不算完整生成成功。
5. **查询页面**：Bear 当前通过 `OpenWikiKnowledgeService` 在本地 Markdown 中做关键词搜索和读取，并检查快照新鲜度。查询不会重新扫描电脑，也不会调用模型；OpenWiki MCP 尚未接入。

WSL 中运行 Bear 时，采集到的是 WSL/Linux 视角。Windows 主机的 PowerShell 记录目前是单独的人工观测，尚未接入自动采集链路；不能把它说成 Bear 自动采到的 Windows 信息。Everything 目前只在 Windows 运行时做可用性探测，不负责目录数据采集。

最近一次自动快照记录了 Linux/WSL2、x86_64、20 个逻辑 CPU、可见文件系统空间和 Bear 工具列表。授权目录为空，所以没有用户目录摘要；Everything 在这次 WSL 快照中显示不可用。OpenWiki 仓库中有 5 个自动生成并登记完成的英文页面，但最近一次生成记录为 `interrupted`；已有中文页面是人工整理的，不是 OpenWiki 自动生成。因此当前可展示的是采集、脱敏、本地查询和一次不完整的生成尝试，不能称为完整端到端验收。

### 面试时的一分钟说明

> 我把电脑知识库拆成采集和整理两段。Bear-Agent 在本机通过受限采集器读取系统和磁盘概况；目录只扫描用户显式授权的根目录，而且只做限深度、限条数的统计，不读文件内容。隐私层将路径转换成 `/vfs/...` 并写成结构化快照。OpenWiki 不访问真实电脑，它读取这份脱敏快照，再用模型把事实整理成带来源和有效期的 Markdown 页面。Bear 查询时从本地页面按关键词取相关段落；涉及文件是否存在或执行移动、删除等操作时，仍调用实时工具确认。当前已经实现 WSL 快照、脱敏落盘和 Bear 本地 Wiki 查询；Windows 自动采集、OpenWiki MCP 和稳定完整的模型生成仍待完成。

建议演示一个自建测试目录，展示快照 JSON、脱敏 Markdown、Wiki 页面和 `search_computer_knowledge` 的结果。不要把人工 Windows 记录说成自动采集结果，也不要把中断的模型生成说成闭环验收。

## 1. 目标

为 Bear-Agent 建立一个本地、可更新、可检索的电脑概况知识库，让 Agent 在处理任务前能够查询：

- 当前电脑的基础配置和磁盘概况；
- 用户授权的目录及其用途；
- 授权目录的层级摘要、文件类型和空间分布；
- Everything、Bear-Agent 工具和其他本地工具的可用能力；
- 文件操作、权限和人工确认规则。

知识库只用于提供电脑概况。涉及实际文件操作时，仍必须由 Bear-Agent 的实时工具重新确认文件存在性、权限、路径边界和操作对象。

### 知识从哪里来

电脑 Wiki 应包含两种来源，不能混成模型“看一眼目录就知道用途”：

| 知识类型 | 例子 | 来源与处理方式 |
|---|---|---|
| 自动事实 | 操作系统、可见磁盘空间、授权目录中文件类型数量、工具是否可用 | 本机采集器生成快照，标注采集时间和有效期；变化后重新采集 |
| 用户说明 | “这个目录放论文原始数据”“项目 A 不能自动删除” | 用户明确告诉 Bear 后，未来应由知识维护工具写入单独的用户知识文件，记录作者、时间、适用范围和修改历史 |

当前已实现自动快照和读取生成页面的工具；**用户说明的新增、修改、删除工具尚未实现**。因此当前不能声称用户在聊天里补充一句用途后，Wiki 会自动持久化更新。后续接入时，OpenWiki 负责整理和索引，用户确认过的原始说明应保留为独立证据，不能被模型生成内容覆盖。

## 2. 设计原则

1. **本地优先**：电脑快照、真实路径映射和 OpenWiki 仓库只保存本机。
2. **虚拟路径隔离**：模型可见的快照和页面使用 `/vfs/...`；真实路径只在本地采集与映射过程中使用。
3. **概况与事实分离**：Wiki 保存低频变化的概况；实时文件工具提供执行前的事实。Everything 搜索尚未与电脑知识采集打通。
4. **结构化先于 LLM**：先由本地采集器生成结构化快照，再让 OpenWiki 整理 Markdown，不让 LLM 自由扫描整台电脑。
5. **证据可追踪**：每个页面记录采集时间、数据来源、快照版本和有效期；重要结论必须可以回溯到本地快照。
6. **最小暴露**：默认不采集文件内容、密钥、浏览器历史、邮件、聊天记录、产品密钥、序列号和完整个人文件名清单。
7. **可失效**：任何状态摘要都必须带时间和 freshness；过期信息不能直接作为破坏性操作的依据。
8. **失败可恢复**：采集或 OpenWiki 更新失败时保留上一个有效快照和 Wiki，不覆盖为半成品。

## 3. 总体架构

```mermaid
flowchart TD
    U[用户问题] --> A[Bear-Agent]
    A --> Q[Bear 本地知识查询工具]
    Q --> W[computer-state 本地仓库]
    W --> S[OpenWiki 生成的 Markdown 页面]

    R[本地快照采集器] --> P[脱敏与虚拟路径转换]
    P --> J[snapshot JSON/Markdown]
    J --> W

    A --> D{需要实时事实?}
    D -->|否| K[使用 Wiki 概况]
    D -->|是| T[Everything / 文件工具 / 权限检查]
    T --> C[本地确认和执行]
```

OpenWiki 代码仓库模式要求 Git 根目录，并把生成内容放在 `openwiki/`；因此电脑知识库使用专用的本地 `computer-state` 仓库，不与 Bear-Agent 源码混合。当前生成使用本地 CLI，Bear 查询使用本地 Markdown 适配器。MCP 检索尚未接入。下面的采集范围和验收表描述目标能力，不代表当前全部实现。

数据链路按职责分为四步：

1. **本机采集**：当前 Python 采集器读取 Bear 进程所在操作系统的基本信息、可见文件系统空间和授权目录摘要。Windows 自动采集与 WSL/Linux 自动采集尚未形成双端方案；Everything 当前只有 Windows 下的可用性探测。
2. **统一与脱敏**：采集器输出统一快照结构；仓库层在落盘前执行路径虚拟化和敏感字段清理，保存来源时间与有效期。
3. **证据整理**：本地仓库保存脱敏 JSON 和 Markdown 摘要。OpenWiki CLI 读取它们并生成页面，模型不直接扫描电脑。现有页面包含快照引用样例，但证据覆盖完整性仍需验收。
4. **按需查询**：Bear 当前在 Markdown 页面中做本地关键词搜索。信息过期或涉及当前文件操作时，回到本机实时采集器或文件工具；MCP 检索尚未接入。

```mermaid
flowchart LR
    C[当前进程所在系统的 Python collector] --> S[Snapshot schema]
    S --> P[Redaction and virtual path mapping]
    P --> R[Local sanitized repository]
    R --> O[OpenWiki reads evidence and writes wiki pages]
    O --> B[Bear searches and reads relevant pages]
    B --> T[Realtime tools for current file facts]
```

职责边界：当前由 Python 采集器生成快照；Windows PowerShell 只用于人工补充观察。OpenWiki CLI 整理脱敏仓库并生成页面，Bear 工具负责本地查询和实时操作。把这些职责混称为“OpenWiki 扫描电脑”会造成错误的技术描述。

## 4. 本地目录布局

建议默认目录：

```text
%LOCALAPPDATA%\\Bear\\computer-state\\
├── snapshot\\
│   ├── machine.json
│   ├── storage.json
│   ├── folders.json
│   ├── software.json
│   ├── security.json
│   └── manifest.json
├── sanitized\\
│   └── latest-snapshot.md
├── openwiki\\
│   ├── index.md
│   ├── machine\\
│   ├── storage\\
│   ├── folders\\
│   ├── software\\
│   └── security\\
├── .claims\\
└── .git\\
```

WSL 开发环境可以使用对应的 Linux 路径，但 Windows 真实运行时必须把仓库放在 Windows 用户数据目录中，并让 OpenWiki 访问同一个 Windows 文件系统。

## 5. 采集信息范围

本节是目标采集范围，不等于当前 collector 已全部支持。当前实现读取 OS 名称、版本、架构、逻辑 CPU 数、Python 版本及时区；尚未采集 RAM、Windows build、Bear 版本或 Everything 版本。

### 5.1 机器概况

采集：

- Windows 版本和构建号；
- CPU 核心数和架构；
- 内存总量；
- 时区；
- Bear-Agent 版本；
- Everything 是否安装、版本、SDK DLL 是否可加载、是否能响应查询。

禁止默认采集：

- Windows 产品密钥；
- 主板、磁盘和网卡序列号；
- MAC 地址；
- 登录凭据；
- 访问令牌和环境变量值；
- 完整计算机名和用户账户名。

### 5.2 磁盘概况

目标是在 Windows 下按每个卷记录；当前实现只枚举 Bear 进程所在系统能看到的文件系统根，并使用 `/vfs/...` 别名：

- 虚拟盘符，例如 `/vfs/drive-c`；
- 文件系统；
- 总容量、已用容量、剩余容量；
- 是否系统盘；
- 是否可写；
- Bear-Agent 当前权限；
- 采集时间和有效期。

不记录磁盘序列号和底层设备标识。

### 5.3 授权目录和目录树摘要

每个授权根记录：

- 虚拟路径；
- 本地用途标签，例如 documents、downloads、projects；
- 深度 1-3 的目录摘要；
- 文件总数和子目录数；
- 总大小；
- 扩展名分布；
- 最大文件统计；
- 最早和最近修改时间；
- 是否允许读、写、移动、删除；
- 上次扫描时间和扫描是否完整。

默认不写入完整文件清单和文件内容。用户明确授权后，才能建立限定目录、限定深度、限定字段的文件索引。

### 5.4 软件和工具能力

记录：

- Everything 和 SDK 的能力；
- Bear-Agent 搜索、统计、查重、复制、移动、重命名、删除和权限工具；
- 各工具的输入形式；
- 是否支持结果句柄；
- 结果句柄有效期；
- 是否需要人工确认；
- 是否支持 Undo；
- 当前工具版本和健康状态。

### 5.5 安全规则

记录：

- 授权根；
- 只读根；
- 禁止访问根；
- 删除、移动、重命名和权限变更的确认规则；
- 评测沙箱边界；
- 虚拟路径类型和映射策略。

安全规则页面只描述规则和虚拟路径，不暴露真实路径。

## 6. 数据模型

### 6.1 快照清单

`snapshot/manifest.json` 至少包含：

```json
{
  "schema_version": 1,
  "snapshot_id": "uuid",
  "created_at": "2026-01-01T00:00:00Z",
  "collector_version": "bear-agent-x.y.z",
  "scope": ["machine", "storage", "folders", "software", "security"],
  "authorized_roots": ["/vfs/user/downloads"],
  "files": {
    "machine.json": "sha256:...",
    "storage.json": "sha256:...",
    "folders.json": "sha256:...",
    "software.json": "sha256:...",
    "security.json": "sha256:..."
  },
  "completeness": "complete"
}
```

### 6.2 单条事实的元数据

每个快照文件或 Markdown 页面都要能关联：

- `source`: `local_snapshot`、`everything`、`filesystem` 或 `policy`；
- `source_file`: 快照文件名，而不是真实路径；
- `snapshot_id`；
- `updated_at`；
- `fresh_until`；
- `scope`；
- `completeness`；
- `redaction_profile`。

### 6.3 不可信和不完整状态

采集失败、权限不足、Everything 未响应或扫描达到上限时，必须记录：

```json
{
  "status": "partial",
  "reason": "everything_timeout",
  "truncated": true,
  "collected_at": "..."
}
```

不能把部分扫描结果写成完整事实。

## 7. 虚拟路径与隐私边界

采集流程必须按以下顺序执行：

```text
真实路径
  → 本地规范化和授权检查
  → VirtualPathRegistry 分配稳定代号
  → 生成 /vfs/... 路径
  → 写入脱敏快照
  → OpenWiki 读取脱敏快照
```

要求：

- OpenWiki 仓库不得出现 `C:\\Users\\...`、UNC 路径或 WSL 真实挂载路径；
- OpenWiki MCP 返回值必须经过 `ModelEgressGuard`；
- 真实路径只留在 Bear-Agent 本地映射和本地界面；
- 页面中的文件名默认做分类化处理，除非用户授权保留；
- Wiki、OpenWiki 日志、模型请求和评测报告都禁止写入真实路径；
- 删除或重建 Wiki 时不能删除路径映射和操作历史数据库。

## 8. OpenWiki 接入方式

本节为后续实施计划；其中标为新增的 Windows 采集、MCP、差异更新均非当前已完成能力。

### 阶段 A：完善本地状态仓库（基础实现已存在）

1. 验证现有 `ComputerStateRepository` 创建并维护 `computer-state` Git 根目录的行为。
2. 写入 `.gitignore`，排除临时文件、原始未脱敏数据和本地密钥。
3. 写入最小 `INSTRUCTIONS.md`，说明页面结构、虚拟路径规则、有效期和禁止内容。
4. 使用 OpenWiki CLI 初始化代码模式 Wiki。
5. 不使用 OpenWiki 的个人脑模式保存电脑状态，避免与用户长期记忆混合。

完成标准：仓库可独立初始化，目录不存在或损坏时能安全重建，不影响 Bear-Agent 主项目和运行数据库。

### 阶段 B：扩展快照采集器（部分实现）

现有模块：

```text
backend/services/computer_snapshot.py
backend/models/computer_snapshot.py
backend/privacy/snapshot_redaction.py
```

已实现 `backend/services/computer_snapshot.py` 的基础 Python 采集器。仍需补齐的目标：

- 只读取已授权根和允许的系统信息；
- 增加 Windows 原生自动采集并与 WSL/Linux 形成明确、可验证的双端行为；
- 将 Everything 能力探测与实时文件搜索区分，按需要接入 Everything 搜索；
- 对每个范围设置超时和最大扫描量；
- 输出结构化 JSON；
- 输出完整性和错误原因；
- 不把原始路径直接交给 LLM。

完成标准：在测试目录、无 Everything、Everything 超时和权限不足场景下均能生成合法快照。

### 阶段 C：完善脱敏输入（基础实现已存在）

当前 `SnapshotRedactor` 已提供基础脱敏和 Markdown 渲染。后续应完善以下验收：

- 将真实根映射为虚拟根；
- 移除密钥、令牌、序列号和账户标识；
- 限制文件名、路径深度、结果数量和文本长度；
- 规范化时间、容量和状态值；
- 为每个输入生成 hash；
- 写入 `sanitized/latest-snapshot.md` 和快照 JSON。

完成标准：扫描输出通过模型外发检查，不包含真实路径、密钥、令牌和未授权文件名。

### 阶段 D：调用 OpenWiki 更新（CLI 已接通，生成验收未完成）

当前已有 OpenWiki 本地 CLI 调用封装。完整、稳定的模型生成和增量更新尚未验收：

```text
采集快照
  → 写入 computer-state/snapshot
  → 生成脱敏输入
  → openwiki --init 或 --update
  → 生成/更新 computer-state/openwiki
```

后续再接 OpenWiki MCP：

- `openwiki_search`：按问题检索电脑概况章节；
- `openwiki_read`：读取选中的完整章节；
- 不向 Bear-Agent 暴露 OpenWiki 的写入和生成生命周期工具；
- Wiki 更新由本地受控服务执行，而不是由模型临时发起。

完成标准：Bear-Agent 可以只读查询 Wiki，且查询过程不启动电脑扫描、不触发文件变更、不需要将整套 Wiki 放入上下文。

### 阶段 E：完善 Bear-Agent 查询和知识维护

当前已有 `search_computer_knowledge` 和 `read_computer_knowledge` 两个只读工具，本地 Markdown 适配器提供关键词查找。将来若 MCP 确有收益，再实现 MCP 客户端和传输层；目前先补齐用户说明的持久化维护工具和稳定检索，不把未实现的类名当成现有模块：

```text
backend/services/openwiki_client.py
backend/tools/search_computer_knowledge.py
backend/tools/read_computer_knowledge.py
backend/middleware/ComputerKnowledgeMiddleware.py
```

推荐首版只向模型暴露两个工具：

```text
search_computer_knowledge(query, section_hint?, freshness_required?)
read_computer_knowledge(page, sections, include_provenance?)
```

工具返回：

- 虚拟页面路径；
- 紧凑摘要；
- 更新时间和有效期；
- 完整性状态；
- 是否必须实时确认；
- OpenWiki 页面和章节引用。

中间件只做路由和 freshness 判断，不把整个 Wiki 自动注入每一轮上下文。

完成标准：普通背景问题优先使用 Wiki；涉及真实文件操作的问题自动要求实时工具确认。

## 9. Freshness 和刷新策略

### 启动时

轻量检查：

- 机器版本；
- 磁盘容量；
- Everything 健康状态；
- 授权根和安全规则。

### 定时刷新

默认建议：

- 机器配置：24 小时；
- 磁盘容量：1 小时；
- 目录摘要：1 小时；
- 软件能力：24 小时；
- 安全规则：只在规则变化或用户显式刷新时更新。

### 操作后刷新

Bear-Agent 成功执行移动、复制、删除或重命名后：

- 只标记受影响目录为 stale；
- 不必立即扫描整台电脑；
- 下次查询该目录时优先局部刷新；
- Undo 或人工操作无法确认时，将摘要标为 `unknown` 或 `stale`。

### 用户显式刷新

增加本地命令：

```text
:computer refresh
:computer refresh /vfs/user/downloads
:computer wiki status
```

## 10. 查询和实时工具路由

### 适合直接查询 Wiki

```text
我的电脑有几个磁盘？
Everything 是否安装？
下载目录通常在哪里？
哪些目录是只读的？
Bear-Agent 的移动工具是否支持 Undo？
```

### 必须实时调用工具

```text
现在有哪些 PDF？
这个文件是否存在？
把这些文件移动到归档目录。
当前目标目录是否可写？
这个文件是否刚刚被人修改？
```

### 混合问题

```text
先查询 Wiki 了解目录用途和限制
再调用实时工具确认当前文件和权限
最后执行本地确认和操作
```

## 11. 上下文和返回大小限制

OpenWiki 查询必须遵循渐进式披露：

1. 先搜索章节摘要；
2. 只读取命中的章节；
3. 默认最多返回 5 个搜索结果；
4. 单个摘要和完整章节都设置字符/token 上限；
5. 超限时返回句柄或明确的截断状态；
6. 不把所有目录树、所有 Wiki 页面或完整快照放入模型上下文。

快照 JSON 可以很大，但它不应直接进入模型上下文；它只作为 OpenWiki 编译和证据追踪的本地输入。

## 12. 安全边界

- OpenWiki 进程使用独立工作目录和最低文件权限；
- OpenWiki 只读取 `computer-state` 脱敏仓库；
- OpenWiki 不能调用 Bear 的移动、复制、删除和权限工具；
- MCP 接口首版只注册 `openwiki_search` 和 `openwiki_read`；
- OpenWiki 输出经过路径和秘密扫描；
- 任何页面写入先写临时文件，再原子替换；
- 更新失败保留旧 Wiki 和旧 manifest；
- Wiki 仓库不得上传到远程仓库；
- 日志只记录虚拟路径、页面名和统计，不记录真实路径。

## 13. 测试计划

### 单元测试

- 虚拟路径转换和真实路径禁止外泄；
- 快照 schema 验证；
- 采集超时和部分结果标记；
- Everything 成功和 `os.walk` 兜底；
- freshness 计算；
- 脱敏规则；
- OpenWiki MCP 请求 schema 和返回上限；
- 搜索结果不包含真实路径。

### 集成测试

- 生成临时 Windows 状态目录；
- 生成快照并初始化 OpenWiki；
- OpenWiki 更新后能搜索机器、磁盘、目录和工具页面；
- 修改一个快照文件后，只更新相关页面；
- OpenWiki 进程中断后能保留旧页面并恢复；
- MCP 查询不会调用文件操作工具；
- Bear-Agent 查询 Wiki 后仍能调用实时工具。

### 隐私验收

对生成的以下内容执行递归扫描：

```text
snapshot/ 脱敏文件
sanitized/ 文件
openwiki/ 页面
.claims/ 文件
OpenWiki MCP 返回值
Bear-Agent 模型请求日志
评测报告
```

必须确认不存在：

- Windows 真实绝对路径；
- UNC 路径；
- WSL 挂载路径；
- 用户名和计算机名；
- API key、token、密码；
- 未授权目录和文件名。

## 14. 目标验收标准（尚未全部达成）

把原型称为完整接入前，必须满足：

1. 首次扫描后能生成五类电脑知识页面。
2. Agent 能通过搜索工具找到相关 Wiki 章节。
3. 搜索和阅读不会将完整 Wiki 放入上下文。
4. Wiki 页面只包含虚拟路径和允许公开的摘要。
5. 真实文件操作前仍会调用实时工具。
6. 文件操作不会由 OpenWiki 进程执行。
7. 快照过期时 Agent 能识别并主动刷新或实时确认。
8. 修改单个目录后不会重写无关页面。
9. OpenWiki 更新失败不会删除上一次有效知识库。
10. 旧 Wiki、Claims 和快照可以本地恢复。
11. OpenWiki MCP 进程异常不会阻塞 Bear-Agent 文件工具。
12. 隐私验收用例全部通过。

## 15. 实施顺序

按当前代码状态重新排序：先稳定采集快照和分区状态；再把只采集与付费编译拆成独立命令并按内容变化决定是否生成；随后让一次模型运行完整产出中文页面，并增加用户说明的新增、修改、删除与来源记录；再实现 Windows 原生采集和真实 Windows 验收；最后根据关键词检索失败案例决定是否接 OpenWiki MCP 或其他检索方式。MCP 不是把采集链路做通的前提，当前本地 Markdown 查询足以支持原型演示。

1. **稳固快照**：明确各分区的成功、失败和截断状态，补齐隐私验收，确保旧的有效快照不会被失败结果覆盖。
2. **控制模型费用**：将只采集与调用 OpenWiki 分成独立入口；用稳定内容指纹判断是否值得重新生成，避免仅因时间戳变化而重复付费。
3. **跑通生成**：基于当前脱敏快照完成一次中文生成验收，核实页面事实、证据引用、生成状态和失败恢复。
4. **维护用户知识**：增加用户说明的新增、修改和删除能力，保留原始说明、作者、时间和变更记录；生成页不得覆盖用户确认的内容。
5. **接入 Windows**：在 Windows 原生进程中采集主机信息和用户授权目录，再验证与 WSL/Linux 共用快照格式及路径隐私边界。
6. **评估检索**：先用真实问题评估当前关键词搜索；只有出现稳定的召回问题，才接 OpenWiki MCP、全文索引或语义检索。

## 16. 明确不做的事情

首版不做：

- 用 Wiki 替代 Everything 实时搜索；
- 用 Wiki 直接决定删除、移动或覆盖；
- 让 OpenWiki 读取整台电脑的文件内容；
- 把文件操作历史写入电脑概况 Wiki；
- 把用户长期偏好和电脑状态混在同一套页面；
- 向模型暴露真实路径；
- 立即引入 GraphRAG 或向量数据库。

首版先验证“本地结构化快照 + OpenWiki Markdown 知识页 + Bear 本地按需查询”是否能减少重复的背景查询，再根据实际召回失败案例决定是否增加 MCP 或语义检索。

