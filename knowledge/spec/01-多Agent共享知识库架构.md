---
domain: [kb-gateway, multi-agent]
systems: [kb-gateway]
doc_type: rfc
status: frozen
owner: david
version: 1.6
related: [spec/02-Branch与Worktree与内嵌知识库.md, decisions/adr-003-向量模型与向量数据库选型.md, guides/t3code-使用指南.md]
---
# 多 Agent 并发开发 · 共享知识库架构设计

> 版本：v1.6（明确知识共享优先；并行开发降级为实验性目标设计）
> 适用场景：个人 / 小团队，维护多个独立项目（如 ERP 中台 + OMS + RPS + PDM），让不同编码 Agent 共享同一套跨项目、可溯源的知识库。
> 配套文档：《Branch + Worktree 与内嵌知识库搭配使用指南》
>
> 实施状态（2026-12-11）：**当前项目重点是知识库共享，不是多 Agent 共同修改同一项目。** P0–P3 与单主 ref 检索是当前稳定范围；P4 的 worktree、黑板和产物合并代码仅作实验性保留，并行开发暂缓演进、未经完整测试，不作为生产承诺。`kb_search` / `kb_read` / `kb_reindex` 只服务各库配置的 `index_ref`，其他 ref 会明确拒绝；`serve_refs`、`allow_working_ref` 以及本文的调度/多分支授权内容是预留或目标设计，尚未启用。正文中的工程结构与阶段描述保留为设计演进记录，交付状态以本节和 README 为准。

---

## 1. 设计目标与约束

### 1.1 必须满足的能力

| 编号 | 能力 | 验收标准 |
|---|---|---|
| G1 | 知识库共享 | 任意数量的 Agent（含并行运行的）可同时读到同一份知识，检索结果一致、权限一致 |
| G2 | 知识库物理位置灵活 | 既能是独立的专门知识库目录（标准性资产），也能是某个项目仓库内部的 `knowledge/` 目录，对 Agent 完全透明 |
| G3 | 库内隔离 | 一个仓库 = 一个 `kb_id`，库内用目录前缀分区，检索可精确限定到某个/某几个分区，默认不串区 |
| G4 | 两种开发模式 | 模式一：单 Agent 直连知识库+仓库自行开发；模式二：用现成 Agent（OpenCode / Claude Code 等）作调度器拆任务并派发子代理，项目只提供 worktree、黑板与合并薄层；**可选**用 T3 Code 作为控制面包裹这些调度 Agent，提供多端访问、会话持久化与远程控制 |
| G5 | 并发安全 | 多个 Agent 并行改代码不互相覆盖；并行写知识库不产生脏数据 |
| G6 | 产出回流 | Agent 开发产出（方案、SQL、脚本、决策记录）可沉淀回知识库，且不污染已冻结的契约 |
| G7 | 增量更新 | 知识库文档新增/修改后，无需人工全量重建即可被检索到 |
| G8 | 可溯源 | 任何一条检索结果能回答：来自哪个库、哪个文件、哪个版本、哪个分支 |
| G9 | 初始化指导 | 任意项目可通过 MCP 获取知识库目录、front matter、注册与首次索引的完整初始化清单 |
| G10 | 队列化索引 | 向量任务持久化、幂等、可重试，服务重启不丢任务，失败原因和索引进度可查询 |
| G11 | Web 管理 | 可管理知识库、每库向量开关、索引任务、提案审查和线上/本地向量模型 |
| G12 | 按需模型运行时 | 纯线上模式不安装机器学习依赖；仅首次运行本地模型时通过 uv 安装可选运行时 |

### 1.2 明确不做的事（边界）

- 不做知识库的富文本编辑器（写文档交给你熟悉的编辑器 / IDE / Obsidian）
- 不做 Agent 内部推理的编排框架（不自研 LLM 编排引擎，Worker 用现成 CLI Agent）
- 不做多租户 SaaS、成员管理、计费（个人/小团队不需要）
- 不做跨机分布式向量集群（单机 + 可选的远程只读副本即可）

### 1.3 关键权衡决策

| 决策点 | 选择 | 理由 | 放弃的方案及原因 |
|---|---|---|---|
| 知识库服务形态 | **单实例服务（MCP + Web，stdio 可选）** | 一套 MCP 对接所有 Worker；HTTP 实例同时挂载管理 API/UI，统一管理 watcher、队列与索引写入 | 独立 Web 索引进程：会产生多写者竞争；自研 Agent REST SDK：无法复用 MCP 工具调用循环 |
| 索引任务 | **SQLite 持久化队列** | 与元数据共用事务和备份，支持重启恢复、幂等、重试，个人场景无需额外 MQ | 内存队列：重启丢任务；独立 MQ：增加部署与运维成本 |
| 模型运行时 | **线上 / 本地双通道，本地依赖按需安装** | 线上配置即连即用；本地模型满足离线需求，基础安装保持轻量 | 基础依赖预装 torch 等库：即使用户只用线上模型也承担大量下载 |
| 向量存储 | **LanceDB（嵌入式，单目录）** | 零服务、单文件夹可备份、支持多表（每 kb 一张文本表 + 一张图片表，维度解耦）、支持标量过滤；同一文件格式天然能存图像向量 | Milvus/Qdrant 服务端：个人场景运维成本不值；Chroma：并发写弱于 LanceDB |
| 元数据存储 | **SQLite（WAL 模式）** | 单文件、事务可靠、支持并发读+串行写，天然适合个人场景 | PostgreSQL：为个人知识库引入 PG 只增加了部署负担 |
| 分块与解析 | 自建 Parser（Markdown 优先） | 必须自己控制表格、图片、代码块的处理方式，通用加载器会丢结构 | 通用文档加载库：表格被拍平、代码块被误切 |
| 共享语义 | **共享读 + 受控写（提案制）** | 多 Agent 并发直接改契约库必然产生脏数据；契约变更必须人工确认 | 全开放读写：并行 Agent 会互相覆盖，且契约漂移无法审计 |
| 并发隔离 | **每 Worker 一个 git worktree** | 文件系统级隔离，最彻底，零额外锁逻辑 | 同一工作区加文件锁：Agent 的 CLI 工具链假设独占工作区，加锁会破坏其行为 |
| Agent 间通信 | **共享黑板（Blackboard）** | 可控、可审计、无死锁，异构 Agent 之间唯一可行的通用通信方式 | 点对点直连：异构 CLI 之间无法建立会话，且易循环等待 |
| 调度控制面（可选） | **T3 Code（开源，包裹现有 Agent CLI）** | 不实现 agent、不换模型；在本机跑 server 接管已登录的 Codex / Claude Code / OpenCode 等，多端（桌面/网页/手机）统一管理线程、审批、checkpoint 与回滚；本项目的 MCP 知识库照常挂载到各 provider，二者正交 | 自研编排 GUI：重复造轮子且无多端/远程能力；强绑定某一 Agent 产品：失去异构混编灵活性 |

---

## 2. 总体架构

```
┌──────────────────────────────────────────────────────────────────────────┐
│                          使用者（你 / IDE / CLI）                          │
└───────────────┬──────────────────────────────────────┬───────────────────┘
                │ 模式一：单 Agent 直连                 │ 模式二：现成 Agent 调度
                ▼                                      ▼
┌──────────────────────────────┐        ┌──────────────────────────────────┐
│  Worker Agent（单一开发者）   │        │  调度 Agent（现成，非自研）        │
│  Codex / OpenCode / Gemini    │        │  OpenCode / Claude Code 等        │
│  或 IDE 内 Agent              │        │  · 需求→任务拆解（Agent 原生）     │
│                               │        │  · subagent 并发派发（Agent 原生） │
│                               │        │  · 薄层：worktree/黑板/合并        │
└──────┬───────────────────────┘        └───────┬──────────────────────────┘
       │                                        │ subagent（各自绑定 worktree）
       │                          ┌─────────────┼─────────────┬────────────┐
       │                          ▼             ▼             ▼            ▼
       │                    ┌─────────┐   ┌─────────┐   ┌─────────┐  ┌─────────┐
       │                    │Worker A │   │Worker B │   │Worker C │  │Worker N │
       │                    │ worktree│   │ worktree│   │ worktree│  │ worktree│
       │                    └────┬────┘   └────┬────┘   └────┬────┘  └────┬────┘
       │                         │            │            │            │
       └──────────────┬──────────┴────────────┴────────────┴────────────┘
                      │  MCP (JSON-RPC)  ——  所有 Agent 走同一条协议
                      ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                     KB Gateway（MCP + Web，单实例）                        │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ Tool 面：kb_init_guide / kb_list / kb_search / kb_read             │  │
│  │          kb_write_candidate / kb_stat / kb_reindex                 │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │ 管理面：Web UI + /api（知识库 / 索引任务 / 提案 / 模型）            │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │ 检索面：Query Router → 向量召回（可关闭）→ BM25 → RRF → 重排        │  │
│  │          （按 kb 授权列表 + 标签过滤器做前置裁剪）                  │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │ 索引面：Watcher / Git Hook / Ref 对账 → SQLite 持久化任务队列      │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │ 模型面：线上配置 / 本地下载与运行 / uv 可选依赖                     │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │ 共享面：读写配额、提案队列、版本快照、并发写仲裁                    │  │
│  └────────────────────────────────────────────────────────────────────┘  │
└──────────────┬───────────────────────────────────┬───────────────────────┘
               │                                   │
               ▼                                   ▼
┌──────────────────────────────┐   ┌───────────────────────────────────────┐
│  KB Registry（注册表）        │   │  存储层                                │
│  kb_registry.yaml             │   │  ├─ LanceDB：文本表 + 图片表（分维度） │
│  · kb_id / source_type        │   │  ├─ SQLite：元数据/版本/提案/索引任务  │
│  · repo / knowledge_root      │   │  ├─ Blackboard：SQLite 表（多 Agent 共享│
│  · prefix_rules（目录分区）   │   │  └─ 原始文件：KB 目录本身（不复制）    │
│  · read_grants（Agent 白名单）│   └───────────────────────────────────────┘
└──────────────┬───────────────┘
               │ 解析出物理路径
               ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                   知识库物理层（两类资产，共 N 个仓库）                     │
│                                                                          │
│  ① 标准性资产仓库（独立 git 仓库，跨项目共享，通常只有一个）               │
│    D:/code/kb-standards/        → kb_id: standards                       │
│      ├── standards/               分区：编码规范、通用模板               │
│      └── cross-system/            分区：跨系统契约、字段映射             │
│                                                                          │
│  ② 项目仓库内嵌知识库（每个项目一个 kb_id，随项目 git 走）                 │
│    D:/code/erp-core/            → kb_id: erp-core                        │
│      ├── knowledge/                                                      │
│      │   ├── spec/          分区：本项目已冻结设计（contract 级）         │
│      │   ├── decisions/     分区：ADR、决策记录                          │
│      │   └── _draft/        分区：草稿，允许直写                          │
│      └── src/                                                            │
└──────────────────────────────────────────────────────────────────────────┘
```

**架构的核心关系只有三条：**

1. **Agent 不认识目录，只认识 `kb_id`（= 仓库）。** 物理位置是 KB Registry 的实现细节：文档在独立仓库还是在项目仓库的 `knowledge/` 里，对 Agent 完全透明，换项目、换形态都不用改提示词。库内分类靠 `prefixes`，不用新增 kb_id。
2. **一切共享走 MCP，不走文件系统直读。** 这样才能在网关层做授权裁剪、并发控制、结果溯源。Agent 允许直读源文件（`kb_read` 返回路径），但检索必须经网关。
3. **知识库只读，产出走提案。** Worker 不能直接写知识库正文，只能写黑板和提案队列，人工/调度 Agent 审核后归档。这是多 Agent 并发下不污染契约的唯一可靠办法。
4. **调度控制面可选叠加。** T3 Code 可作为外层控制面包裹模式二的调度 Agent，提供多端访问、会话持久化与远程审批；它不替代任务拆解与派发，也不改变本项目的 MCP 接入方式（详见 5.5）。

---

## 3. 知识库层设计

### 3.1 知识库边界：仓库 = 知识库，目录 = 分区

**核心原则一句话：`kb_id` 绑定 git 仓库边界，不绑定内容主题。**

早期方案曾按主题拆成 4 个库（领域模型、跨系统契约、工程规范、项目文档）。实践下来这是过度设计：**同一份 Git 对象库被拆成多个 kb_id，只会付出 N 倍索引代价，换不到任何一项能力增强。** 正确的关系是四层 1:N 映射：

| 层级 | 对应物 | 基数 | 作用 |
|---|---|---|---|
| **git 仓库** | `kb_id` | 1 : 1 | 唯一需要注册、需要授权、需要钩子的单位 |
| **仓库内目录** | 分区（prefix） | 1 : N | 表达分类、权威级、写入策略 |
| **文件** | 文档 | 1 : N | 检索返回与溯源的最小单位 |
| **文档切片** | chunk | 1 : N | 向量与 BM25 的实际索引单位 |

按这个模型，整台知识库只需要两类、少数几个 kb：

| 仓库 | kb_id | 放什么 | 判据 |
|---|---|---|---|
| `kb-standards`（独立仓库） | `standards` | 编码规范、**跨系统契约与字段映射**、通用模板 | 被多个系统消费、生命周期独立于任何一个系统、变更需评审 |
| 每个项目仓库（自带 `knowledge/`） | `<项目名>` | 本项目的 `spec/`、`decisions/`、模块设计 | 只被本项目的 Agent 消费，随代码一起演进 |

> **跨系统契约（OMS↔ERP↔PDM 映射）应归 `standards`，不归任何单个项目仓库。**
> 判据不是"它重不重要"，而是**它被几个系统消费、变更由谁评审**。被多方消费、又独立于任一系统生命周期的，就是标准性资产。

**判定要不要独立 `kb_id`：三个问题，全部命中才拆**

1. 它在**不同的 git 仓库**里吗？
2. 它有**独立的权限所有者**吗？（个人场景基本恒为否）
3. 它需要**独立的索引触发时机**吗？（不同 hook、不同 ref 策略）

三条全否 → 同一个 `kb_id`。按个人/小团队场景，通常只有第 1 条会命中，而它命中的原因本来就是"仓库不同"。

**为什么同一仓库内拆多个 kb_id 是纯负收益：**

| 代价 | 说明 |
|---|---|
| 索引遍历 ×N | 同一份对象库被 `ls-tree` 扫 N 遍，未改动内容也重复处理 |
| ref 追踪点 ×N | 每个库各记一个 `last-indexed-rev`，一次提交跨分区就触发 N 次钩子 |
| 跨分区检索失效 | "OMS 改字段对 ERP 有何影响"本可一个 query 融合排序，拆开后只能分别查再手工合并 |
| 注册表膨胀 | 加一个模块就要改注册表 + 加授权 + 配钩子 |
| 收益 | **零** —— 目录前缀 + front matter 过滤已经能干完所有隔离 |

### 3.2 KB Registry：最小化配置

注册表只登记"仓库级"信息，分类交给目录规则，新增目录不需要改配置。

```yaml
# ~/.kb-gateway/kb_registry.yaml
version: 1

embedding:
  active_profile: openai-default       # 文本向量：全局唯一活动配置，切换后按代次重建
  vision_profile: clip-zh              # 图片向量配置；置空则图片只保留 caption 文本向量
  image:
    enabled: true                      # 关闭后不解析图片，图片只作为普通文件忽略
    max_size_mb: 10                    # 超过则跳过并记录，避免拖垮索引队列
    max_edge: 2048                     # 入库前等比缩放，长边不超过该值
    min_edge: 224                      # 小于该值的图标/装饰图不入库
    formats: [png, jpg, jpeg, webp]    # SVG 需先栅格化，不默认支持
  profiles:
    - profile_id: openai-default
      type: online                     # 不安装任何本地机器学习依赖
      provider: openai                 # openai | gemini | 兼容 OpenAI 的服务
      endpoint: https://api.openai.com/v1
      model: text-embedding-3-small
      secret_ref: env:OPENAI_API_KEY   # API 响应永不回显密钥
      dim: 1536
      batch_size: 16
    - profile_id: local-bge-m3
      type: local                      # 首次启动时才安装 local-models extra
      modality: text
      model: BAAI/bge-m3
      revision: main                   # 实际使用应固定为 commit SHA
      dim: 1024
      batch_size: 16
    - profile_id: clip-zh              # 图片向量专用，与文本 profile 相互独立
      type: local
      modality: vision
      model: OFA-Sys/chinese-clip-vit-base-patch16
      revision: main
      dim: 512                         # 落在独立的图片表，不与文本维度混用
      batch_size: 8

storage:
  lancedb_path: ~/.kb-gateway/data/lance
  sqlite_path: ~/.kb-gateway/data/meta.db
  blackboard_path: ~/.kb-gateway/data/blackboard.db
  model_cache_path: ~/.kb-gateway/models  # 本地下载只能落在该目录内

knowledge_bases:
  # ---------- 唯一一个"标准性资产"仓库 ----------
  - kb_id: standards
    display_name: 通用规范与跨系统契约
    source_type: external              # 独立仓库，不属于任何业务工程
    repo: D:/code/kb-standards
    include: ["**/*.md", "**/*.yaml", "**/*.sql", "**/*.png", "**/*.jpg", "**/*.jpeg", "**/*.webp"]
    exclude: ["**/.git/**", "**/.obsidian/**", "**/_archive/**"]
    default_authority: contract        # 契约：检索结果带 authoritative 标记
    default_write: read_only           # 只读，Agent 只能提案
    vector_enabled: true               # false 时只维护 BM25，不生成向量任务

  # ---------- 项目仓库（每个项目一条，kb_id 固定写死） ----------
  - kb_id: erp-core
    display_name: ERP 主工程知识库
    source_type: embedded              # 知识库目录在项目仓库内
    repo: D:/code/erp-core
    knowledge_root: knowledge          # 相对仓库根，随 git 版本走
    include: ["**/*.md", "**/*.png", "**/*.jpg", "**/*.jpeg", "**/*.webp"]
    index_mode: git-object             # 走对象库，不扫磁盘（详见配套文档《Branch + Worktree 与内嵌知识库》）
    index_ref: main                    # 默认索引并服务 main
    serve_refs: [main]                 # 对外可检索的 ref 白名单
    allow_working_ref: true            # 允许 working:<task> 草稿索引
    default_authority: note
    default_write: proposal_only
    vector_enabled: true
    prefix_rules:                      # 目录驱动的分区策略，glob 匹配
      - glob: "knowledge/spec/**"
        authority: contract            # 本项目内已冻结的设计视为契约
      - glob: "knowledge/_draft/**"
        write: true                    # 草稿区允许直接写
      - glob: "knowledge/_archive/**"
        excluded: true                 # 归档区不进索引

  - kb_id: oms-service                 # 同一套规则复用到其他项目
    display_name: OMS 服务知识库
    source_type: embedded
    repo: D:/code/oms-service
    knowledge_root: knowledge
    index_mode: git-object
    index_ref: main
    default_authority: note
    default_write: proposal_only
    vector_enabled: false              # 示例：仅全文检索
```

**字段语义说明：**

| 字段 | 取值 | 作用 |
|---|---|---|
| `source_type` | `external` / `embedded` | `external` 用 `repo` 绝对路径；`embedded` 用 `repo + knowledge_root` 组合 |
| `default_authority` | `contract` / `note` | 默认语义等级；`contract` 的检索结果带 `authoritative: true`，提示词中优先级最高 |
| `default_write` | `read_only` / `proposal_only` / `true` | 默认写入通道；`read_only` 连提案都不收 |
| `prefix_rules` | glob 列表 | 按目录覆盖 `authority` / `write` / `excluded`，比逐个声明分区更省配置 |
| `index_mode` | `git-object` / `filesystem` | `git-object` 从对象库读（版本确定、按 blob 去重）；`filesystem` 直扫目录 |
| `index_ref` | `main` / 其他分支 | 默认索引的基准分支 |
| `serve_refs` | 分支白名单 | 对外可检索的 ref；新增分支必须显式登记 |
| `allow_working_ref` | 布尔 | 是否允许 `ref=working:<task>` 索引未提交草稿 |
| `vector_enabled` | 布尔 | 每库向量开关；关闭后仍维护 BM25，不产生 embedding 任务，检索明确降级 |
| `embedding.active_profile` | profile ID | 全局活动文本向量模型；切换模型或维度会创建新索引代次，完成后原子切换 |
| `embedding.vision_profile` | profile ID / 空 | 图片向量模型；为空时图片只走 caption 文本向量，检索结果带 `vision_disabled` 降级原因 |
| `embedding.image` | 对象 | 图片入库策略：开关、体积/边长上限、最低边长、允许格式；越界图片跳过并计数，不阻塞队列 |

**检索侧对应的参数变化：**

```python
# 旧（4 库方案）：一次要列一堆 kb_id
kb_search(kb_ids=["oms-service", "cross-system", "engineering-std"], query=...)

# 新（仓库 + 分区）：
kb_search(kb_id="oms-service", prefixes=["spec/", "decisions/"], query=...)
kb_search(kb_id="standards",  prefixes=["cross-system/"],        query=...)
```

一个 `kb_id` + 若干前缀，语义更清楚，也不会出现"某个 kb 里混着两类文档"的模糊地带。

### 3.3 项目内嵌知识库（形态 B）的三个必须处理的坑

项目内嵌知识库看起来简单，但和 worktree 并发方案叠加后有三个硬问题，必须提前设计：

**坑 1：worktree 复制导致索引重复。**
`git worktree add` 会把 `knowledge/` 一起复制过去。若 Worker A、B、C 各有 worktree，网关会看到 4 份 `knowledge/`（主工作区 + 3 个 worktree）。

处理：注册表 `index_ref: main`，网关启动时用
```bash
git -C <project_root> worktree list --porcelain | head -1   # 取主工作区路径
```
只索引主工作区。worktree 内的 `knowledge/` 变更在 Worker 分支合并回主干后，由 `post-merge` hook 触发增量重索引。

**坑 2：项目仓库克隆/移动后 kb_id 漂移。**
使用派生规则：`kb_id = <project_basename> + "-" + <knowledge_dir_basename>`（`~/work/erp-core/knowledge` → `erp-core`）。注册表里显式写死 kb_id，不用运行时推导，避免 Agent 提示词里写死的 kb_id 失效。

**坑 3：项目内文档与代码的边界模糊。**
`knowledge/` 里既可能放 PRD，也可能放生成物。用 `exclude` 明确排除 `**/.kb-cache/**`、`**/dist/**`、`**/*.tmp`，并且要求 `knowledge/` 下按 `spec/ decisions/ _draft/` 固定分层（见 3.4）。

### 3.4 目录内容规范（两类仓库共用）

```
① 标准性资产仓库  kb_id = standards
D:/code/kb-standards/
├── index.md                     # 库入口：用途、维护约定（检索必读）
├── standards/                   # 分区：通用规范
│   ├── code-style.md
│   ├── api-convention.md
│   └── db-naming.md
├── cross-system/                # 分区：跨系统契约（被多方消费）
│   ├── mapping-oms-erp.md       # 字段映射表（Markdown 表格）
│   ├── event-order-lifecycle.md # 跨系统事件契约
│   └── openapi/
│       └── oms-to-erp-order.yaml
└── _archive/                    # 已废弃但需留档（不进索引）

② 项目仓库  kb_id = erp-core
D:/code/erp-core/
knowledge/
├── index.md                     # 本项目知识库入口
├── spec/                        # 分区：本项目已冻结设计（contract 级）
│   ├── schema-erp-核心表.md
│   └── rfc-2026-11-库存冻结策略.md
├── decisions/                   # 分区：ADR、决策记录（proposal_only）
│   ├── adr-001-为什么用最终一致性.md
│   └── adr-002-库存快照的取舍.md
├── _draft/                      # 分区：草稿区（可直接写，默认降权）
│   └── wip-订单拆分方案.md
└── attachments/                 # 图片、图表
    └── erp-state-machine.png
```

**两个仓库的分工是一条硬边界：**

| 内容 | 放哪 | 原因 |
|---|---|---|
| 跨系统契约、字段映射、事件定义 | `standards/cross-system/` | 被 OMS/ERP/PDM 多方消费，生命周期独立于任何单个系统 |
| 通用规范、命名约定、模板 | `standards/standards/` | 所有项目共用，变更需全量生效 |
| 本项目内部已冻结的设计 | `erp-core/knowledge/spec/` | 只被本项目消费，随代码版本演进 |
| 本次任务的决策与取舍 | `erp-core/knowledge/decisions/` | 过程性资产，需要提案写入 |
| 未定稿方案 | `erp-core/knowledge/_draft/` | 允许直写，检索默认降权或排除 |

**约定：**

- 文件名用 `类型-主题.md` 前缀，便于 BM25 命中（`rfc-`、`adr-`、`api-`、`flow-`）
- 每个文件头部必须有 YAML front matter，是过滤器的数据源：

```markdown
---
domain: [oms, erp]
systems: [oms, erp]
doc_type: mapping            # mapping | api | schema | rfc | adr | flow | guide
status: frozen               # draft | review | frozen | deprecated
owner: david
version: 1.3
effective_from: 2026-11-10
related: [cross-system/mapping-oms-erp.md]
---
```

注意：原来还有一个 `kb_scope` 字段，用于声明"这是跨库文档"。**在仓库=kb 的模型下这个字段已经多余**——文档属于哪个 kb 由它在哪个仓库里决定，不需要在文档里再声明一次。这也是单库收敛带来的一个直接简化：**元数据少一个维度，少一类不一致。**

`status: frozen` 是契约语义的落地，`deprecated` 会被检索默认排除。这套 front matter 让"跨系统协同"场景中的检索能做到 `domain=oms AND doc_type=api` 这类精确定位，而不是语义模糊地捞一堆。

### 3.5 解析与分块策略

普通文档加载器在知识库里会丢两类信息：**表格结构**和**代码块边界**。而 ERP 多系统协同恰恰最依赖字段映射表。

| 内容类型 | 处理方式 | 分块粒度 |
|---|---|---|
| 正文段落 | 按标题层级 + 语义段落切分 | 512 token，重叠 64 |
| **Markdown 表格** | 整表不切分；行数 > 20 时按 10 行一组切分并**重复表头** | 每块携带表头 + 前两行上下文 |
| **代码块** | 整块保留，不参与语义切分；`sql` 块额外抽取表名/字段名进 BM25 | 单块，超过 800 token 按 `;` 分割 |
| **接口 YAML（OpenAPI）** | 按 `paths` 下每个 endpoint 一块，块内拼入 `parameters + requestBody + responses` | 每 endpoint 一块 |
| **图片（架构图 / ER 图 / 流程图）** | 抽取 alt 文本 + 文件名 + 所在段落作为 caption 做文本向量；同时用 `vision_profile` 生成图像向量，两路都可检索 | 每图一块：caption 块 + 图像向量行 |
| 图片（未配置视觉模型） | 只保留 caption 文本向量，检索结果带 `degraded_reason=vision_disabled` | 每图一块 |

**表格为什么必须单独处理：** 如果按行拍平，"OMS 订单号 → ERP so_id"这条映射会散落在两个相邻块里，检索命中率骤降。保留表头 + 重复表头是唯一能让单行映射独立可检索的办法。

#### 3.5.1 图片与图表向量支持（架构图 / ER 图）

架构图、ER 图、状态机图承载的是"关系"而不是"文字"，alt 文本通常只写了 `架构图`，靠 caption 检索必然落空。因此图片必须有自己的向量空间，而不是被降级成一段描述文字。

**入库链路：**

```
Markdown ![](...) / <img> 引用
  │
  ├─ 1. 定位：解析相对路径（含 attachments/），校验落在 knowledge_root 内且未被 exclude
  ├─ 2. 规范化：格式与体积校验 → 等比缩放（长边 ≤ max_edge）→ 计算 image_hash
  ├─ 3. 去重：同 hash 图片只编码一次，多个文档引用共享同一向量行
  ├─ 4. caption：alt 文本 + 文件名 + 所在段落首句 + 最近标题路径（heading_path）
  ├─ 5. 双写：
  │      · 文本表 kb_<kb_id>：caption 作为普通块，走 active_profile（文本模型）
  │      · 图片表 kb_<kb_id>__img：图像向量，走 vision_profile（多模态模型）
  └─ 6. 元数据：宽高、mime、原路径、所属 doc_id、git_ref 同时写入两张表
```

**为什么分成两张表：** 文本模型（如 bge-m3，1024 维）与视觉模型（如 Chinese-CLIP，512 维）维度不同，而 LanceDB 的向量列在建表时就固定了维度（见 [store.py](../../kb_gateway/store.py) 的 `_schema`）。每 kb 一张文本表加一张图片表，既保留各自的维度，又能独立重建——换视觉模型不必重算文本向量，反之亦然。检索时两张表各召回一批，再进 RRF 融合。

**图片表字段（在文本表字段基础上替换/新增）：**

| 字段 | 说明 |
|---|---|
| `image_hash` | 图片二进制哈希，用于去重与增量判断 |
| `rel_path` / `abs_path` | 图片自身路径；文本表的 `path` 仍指向引用它的 Markdown |
| `mime` / `width` / `height` | 渲染与过滤用；`svg` 未栅格化时不入库 |
| `caption` | 检索命中后直接展示给 Agent 的说明文本 |
| `vector` | `vision_profile` 输出的图像向量，归一化后存 `float32` |

**检索语义：**

| 查询形态 | 编码方式 | 结果 |
|---|---|---|
| 文本 query（"订单状态机怎么流转"） | `vision_profile` 的**文本塔**编码，在同一共享空间检索 | 返回图片块，`kind=image` |
| 图片 query（Agent 传图 / 用户贴图） | 图像塔编码 | 返回视觉相似图片及其引用文档 |
| 纯文本检索 | 只查文本表 | 与图片结果合并后按 RRF 排序 |

**边界与降级：**

- `embedding.image.enabled=false` 或 `vision_profile` 为空 → 图片仅保留 caption 文本块，`kb_search` 返回 `degraded_reason=vision_disabled`，不报错。
- 视觉模型未下载 / 运行时不可用 → 该批图片任务标记失败可重试，文本检索不受影响。
- 图片删除或引用被移除 → 按 `doc_id` + `image_hash` 级联删除图片行；仍有其他文档引用同一 hash 时保留。
- CLIP 类模型**不擅长图内小字与字段名**：ER 图里的列名仍需 caption 兜底，因此规范要求 ER 图的 alt 文本必须写出核心实体与关系，而不是留空。
- 检索只返回路径与元数据，不返回二进制；Agent 需要"看图"时由 `kb_read` 按 `max_size_mb` 内联返回 base64，超出则只给路径。
- 图片向量只用于召回，最终是否可读取决于调用方 Agent 是否具备视觉能力；不具备时按 caption 使用。

选型依据（为什么用 CLIP 类双塔而不是 VLM 生成描述）详见 [decisions/adr-003-向量模型与向量数据库选型.md](../decisions/adr-003-向量模型与向量数据库选型.md)。

### 3.6 检索流程（混合召回 + RRF）

单一向量检索在技术文档上表现不稳定（字段名、接口名这类精确 token 容易被语义漂移掉），因此必须做混合：

```
query
  │
  ├─ 0. 授权裁剪：调用方传入的 (kb_id, prefixes) ∩ Agent grants → 有效范围
  │    （不在授权内的库或目录直接不参与召回，不存在"召回后再过滤"）
  │
  ├─ 1. 过滤器前置：从 front matter 解析出的标量字段
  │    doc_type / status / domain / systems / effective_from
  │    → LanceDB where 条件，先裁剪候选池
  │
  ├─ 2. 向量召回：top_k * 3（仅 vector_enabled=true 且向量代次 ready）
  │    若向量关闭、未就绪或模型不可用则跳过，并记录 degraded_reason
  │
  ├─ 2b. 图片召回：query 用 vision_profile 文本塔编码，在 kb_<id>__img 表检索
  │     仅 modalities 含 image 且图片表 ready 时执行；图片结果同样受前缀与授权裁剪
  │
  ├─ 3. BM25 召回：对 enriched_text（正文 + 表头 + 代码符号名）做全文检索，top_k * 3
  │
  ├─ 4. RRF 融合：score = Σ 1/(60 + rank_i)
  │    仅 BM25 可用时直接按全文排序，不伪造向量分数
  │
  ├─ 5. 权威加权：authoritative=true（来自 contract 库）的块 × 1.15
  │    status=frozen × 1.1；status=deprecated 直接剔除
  │
  └─ 6. 去重 + 截断 top_k，返回带溯源字段的结果
```

**返回结构（每个命中项）：**

```json
{
  "kb_id": "standards",
  "partition": "cross-system",
  "doc_id": "sha1:9f2c...",
  "path": "cross-system/mapping-oms-erp.md",
  "abs_path": "D:/code/kb-standards/cross-system/mapping-oms-erp.md",
  "chunk_index": 3,
  "doc_type": "mapping",
  "status": "frozen",
  "authoritative": true,
  "version": "1.3",
  "git_ref": "main@a1b2c3d",
  "score": 0.87,
  "matched_by": ["vector", "bm25"],
  "content": "| OMS 字段 | ERP 字段 | 转换规则 |\n|---|---|---|\n| order_no | so_id | 原值 |",
  "table_header": ["OMS 字段", "ERP 字段", "转换规则"]
}
```

`partition` 是从 `path` 前缀解析出来的分区名，用于让 Agent 知道"这条结果属于哪一类"，而不必再判断 kb_id。

图片命中项的 `kind` 为 `image`，`content` 放 caption，另带 `image` 对象（`rel_path` / `mime` / `width` / `height` / `caption`），`path` 指向引用它的 Markdown。`matched_by` 会标明命中来自 `vector_image` 还是 `bm25`，便于调参时区分是"看懂图了"还是"只匹配了标题"。

`abs_path` 与 `git_ref` 是溯源能力的核心：Agent 拿到结果后可以直接 `kb_read(abs_path)` 读全文，也可以在你人工核对时一眼定位到"哪条分支的哪个提交"。

`kb_search` 的响应头另含 `effective_mode`（`hybrid` / `bm25` / `vector`）与 `degraded_reason`。`vector_enabled=false` 时，默认 `hybrid` 自动降级为 BM25；调用方显式请求 `mode=vector` 则返回 `vector_disabled`，提示在 Web 或注册表中开启。重新开启后，服务按内容哈希与模型代次补建缺失向量，ready 前仍明确降级检索。

### 3.7 共享语义：为什么必须是"共享读 + 提案写"

多 Agent 并发开发时，知识库的共享不是一个"能不能读"的问题，而是一个"谁能改"的问题。

| 模式 | 并发表现 | 契约完整性 | 结论 |
|---|---|---|---|
| 全开放读写 | 两个 Worker 同时改同一份映射表 → 后写覆盖先写，无冲突提示 | 破坏，无法审计 | ❌ 禁止 |
| 只读（Agent 完全不写） | 稳定 | 完整 | ⚠️ 可行但知识无法沉淀，产出散落在各 worktree |
| **共享读 + 提案写** | 稳定 | 完整，变更全程留痕 | ✅ 采用 |

**提案机制（三段式）：**

```
Worker 产出                提案队列                    归档
    │                         │                          │
    ├─ kb_write_candidate ───▶│ proposal 表（状态 pending）│
    │  (kb_id, target_path,   │  带 diff / 原文 / 摘要     │
    │   content, reason,      │  带 agent_id / task_id     │
    │   task_id)              │  带 base_version（防覆盖）  │
    │                         │                          │
    │                    ┌────┴────┐                     │
    │                    ▼         ▼                     │
    │              Web/人工/调度审核  自动拒绝              │
    │                    │                                 │
    │                    ▼                                 │
    │              kb_commit_proposal ────────────────────▶ 写入 KB 目录
    │              （校验 base_version 未变）                + 触发增量索引
    │                                                     + 记入 audit 表
```

关键点：
- `base_version` 校验：提案基于的文档版本若已被别人改过，提案自动标 `stale`，需重新生成。这解决了并发写冲突。
- `target_path` 必须在 `proposal_allow` 白名单内（如 `decisions/`、`rfc/`、`artifacts/`），**不允许直接提案改 `api/`、`db/mapping-*`**——契约类文件的变更必须走人。
- 提案内容存 SQLite，Agent 不需要有 KB 目录写权限（注册表只给网关进程写权限，Worker 进程无）。
- Web 审查页必须展示 diff、提交者、理由、`base_version` 与审计记录；批准前再次校验版本，`stale` 提案禁止批准，只能拒绝或要求重新生成。批准后的文档变更统一进入持久化索引队列。

---

## 4. MCP 接口设计

网关对外暴露 7 个工具，收敛得越少越好，Agent 提示词才好写。

| 工具 | 入参 | 返回 | 用途 |
|---|---|---|---|
| `kb_init_guide` | `source_type`, `repo?`, `kb_id?`, `knowledge_root=knowledge`, `check=false` | 初始化步骤、目录/front matter/registry 模板、接入命令；`check=true` 时附校验结果 | 指导其他项目创建并接入知识库 |
| `kb_list` | `include_prefixes?` | kb 清单 + 每个库的 `doc_count / last_indexed / vector_enabled / default_authority / default_write` | Agent 启动时自检可用知识域 |
| `kb_search` | `query`, `kb_id`, `prefixes[]`, `refs?`, `filters?`, `modalities=[text,image]`, `top_k=5`, `mode=hybrid` | 命中块数组（见 3.6 结构）+ `effective_mode / degraded_reason` | 主力检索入口；`modalities` 显式声明是否要图片结果 |
| `kb_read` | `path` 或 `doc_id`, `with_frontmatter=true`, `inline_image=false` | 原文全文 + front matter + git_ref；图片路径返回元数据，`inline_image=true` 且未超限时附 base64 | 精读单篇或查看架构图 / ER 图 |
| `kb_write_candidate` | `kb_id`, `target_path`, `content`, `reason`, `task_id` | `proposal_id` + 状态 | 产出沉淀 |
| `kb_stat` | `kb_id`, `prefixes?` | 文档/分块/向量块统计、向量维度、`observed_rev/indexed_rev`、dirty 状态、队列数量、索引延迟、模型代次与最后错误 | 排查"文档明明有却搜不到" |
| `kb_reindex` | `kb_id`, `ref=main`, `full=false` | `job_id` + `queued` 状态 | 异步手动修复索引 |
| `kb_register` | `kb_id`, `repo?`, `knowledge_root?`, `source_type?`, `index_mode?`, `vector_enabled?`, `install_hooks?` 等 | `action` + 归一化配置 + `checks` + `hooks` | Agent 新增或调整知识库；写 registry，新增时默认同机装 hook |

**`kb_init_guide` 的安全边界：** 它只返回指导和可选校验结果，不创建目录、不写 registry、不安装 hook、不下载模型。返回内容按 `source_type` 区分独立库与项目内嵌库，包含 `knowledge/index.md`、front matter、registry 片段、CLI/Web 创建方式、首次索引和 MCP 接入步骤；`check=true` 时只读校验提供的 `repo`。实际变更由 CLI、Web 或显式的 `kb_register` 执行；`kb_register` 写入前做单库与整体校验，不创建目录；新增知识库时默认写入本机 `.git/hooks` 的 `post-commit` / `post-merge`（纯文件解析，不需要 git 命令），`install_hooks=false` 可跳过，更新已有知识库不重复安装。

**`kb_search` 为什么要强制传 `kb_id` + `prefixes`（不给默认全局搜索）：**

多项目场景下，"默认搜全部库"是事故来源——OMS 的 Worker 捞到 PDM 的旧契约，照着写代码，联调必炸。强制显式传库和前缀，等于强制每次检索都做一次授权确认。调度 Agent 在派发任务时就把 `kb_id + prefixes` 写进 Worker 的任务描述，Worker 无法自我扩权。

> 注意：这里从"多个 kb_id"收敛成了"一个 kb_id + 若干目录前缀"，但**授权强度没有降低**。前缀白名单同样在网关侧硬校验，越权直接报错而不是返回空结果。

**MCP 接入配置（三种典型客户端）：**

```json
// Cursor: ~/.cursor/mcp.json
{
  "mcpServers": {
    "kb-gateway": {
      "command": "uv",
      "args": ["run", "--project", "D:/code/knowledge-base-mcp", "kb-gateway", "serve", "--transport", "stdio"],
      "env": {
        "KB_CONFIG": "/home/david/.kb-gateway/kb_registry.yaml",
        "KB_AGENT_ID": "cursor-main"
      }
    }
  }
}
```

```toml
# Codex CLI: ~/.codex/config.toml
[mcp_servers.kb-gateway]
command = "uv"
args = ["run", "--project", "D:/code/knowledge-base-mcp", "kb-gateway", "serve", "--transport", "stdio"]
env = { KB_CONFIG = "/home/david/.kb-gateway/kb_registry.yaml", KB_AGENT_ID = "codex-worker-1" }
```

```json
// OpenCode / Gemini CLI: 项目级 mcp.json
{
  "mcpServers": {
    "kb-gateway": {
      "url": "http://127.0.0.1:8765/mcp",     // HTTP 模式，多 Worker 共享一个网关进程
      "headers": { "X-Agent-Id": "opencode-worker-2" }
    }
  }
}
```

> **stdio vs HTTP 的选择**：单 Agent 用 stdio（进程内、零网络、最快启动）；**多 Worker 并发必须用 HTTP 单实例**。stdio 模式下每个 Worker 各起一个网关进程，会各自维护一份索引写入器和 watcher，导致同一文件被多进程重复索引、写入竞争。HTTP 单实例 + `X-Agent-Id` 头是所有 Agent 共享同一份索引的前提。

---

## 5. Agent 执行层设计

### 5.1 统一 Worker Adapter

各 CLI Agent 的调用方式差异很大（参数、会话保持、输出格式），用一个薄适配层吸收。**子代理能力由 Agent 原生提供，适配层只负责非交互调用与产物回收**：OpenCode 用 `mode: subagent` 定义子代理并由主代理经 `subagent` 工具派发；Claude Code 用 `.claude/agents/*.md` 定义并经 Task 工具派发。本项目不实现任务拆解器和派发器。

```python
# workers/base.py —— 伪代码，示意接口契约
class WorkerAdapter(Protocol):
    agent_id: str
    backend: Literal["codex", "opencode", "gemini", "claude"]

    def prepare(self, task: Task, worktree: Path) -> None:
        """注入任务规则文件（AGENTS.md / CLAUDE.md 等），声明本任务的 (kb_id, prefixes) 授权"""

    def run(self, task: Task, worktree: Path, timeout: int) -> WorkerResult:
        """以子进程方式执行，捕获 stdout/stderr，解析结构化结果"""

    def collect_artifacts(self, worktree: Path) -> list[Artifact]:
        """收集本 Worker 产出的 diff、新增文件、SQL 脚本"""
```

| Adapter | 调用方式 | 关键注意 |
|---|---|---|
| `CodexAdapter` | `codex exec --cwd <worktree> "<prompt>"` 或 exec 模式读 stdin | 需 `--full-auto` 或按需审批；超时必须 `SIGTERM` 后回收子进程组 |
| `OpenCodeAdapter` | `opencode run --dir <worktree>` | BYOK，模型走代理时注意 `baseURL` 指向 |
| `GeminiAdapter` | `gemini -p "<prompt>" --cwd` | 上下文窗口大，适合前端/长文档任务 |
| `ClaudeCodeAdapter` | `claude -p "<prompt>" --output-format stream-json` | 原生 subagent（`.claude/agents/*.md` + Task 工具），适合直接充当调度器 |

四个 Adapter 共享同一套 `Task` 结构，**Worker 的差别只体现在后端能力和成本，不影响调度逻辑**。这也是异构并行能成立的原因。

### 5.2 模式一：单 Agent 直连

```
你 ──▶ Worker Agent ──MCP──▶ KB Gateway ──▶ 知识库
              │
              └──▶ 项目仓库（普通工作区，非 worktree）
```

流程：
1. Worker 启动，读项目根目录的 Agent 规则文件（内含本项目的 `kb_id` 与前缀授权清单）
2. 需要查资料 → `kb_search(kb_id="erp-core", prefixes=["spec/", "decisions/"], query=...)`
3. 需要精读 → `kb_read(path)`
4. 开发完 → 产出写回走 `kb_write_candidate`
5. 契约类变更由你人工改，Agent 只在提案里给出建议

**这种方式下 KB Gateway 就是"外挂长期记忆"**，Agent 的上下文窗口多大都不重要，因为它可以在任何一轮重新检索。

### 5.3 模式二：现成 Agent 调度 + 薄层编排

```
你 ──需求──▶ 调度 Agent（OpenCode / Claude Code 等现成 Agent）
                 │
                 ├─ 1. 需求解析 → 任务清单（Agent 原生能力，不强制严格 DAG）
                 ├─ 2. 为每个任务准备 worktree，并注入 (kb_id, prefixes) 授权
                 ├─ 3. 通过 subagent 并发派发子代理（并发数由 Agent 与人数配置控制）
                 ├─ 4. 子代理写黑板契约，或在各自 worktree 直接产出
                 ├─ 5. 调度 Agent 汇总 diff → 冲突检测 → 产出提案
                 └─ 6. 你审查提案；合并后由索引队列回流知识库
```

**不需要为"拆任务 + 派发"新增本项目功能。** OpenCode 原生支持 `mode: subagent` 子代理，主代理可经 `subagent` 工具在前台/后台子会话中派发；Claude Code 原生支持 `.claude/agents/*.md` 子代理，经 Task 工具派发并拥有独立上下文窗口。本项目只提供 MCP 知识库工具，以及下面三件薄层能力：

- **worktree 生命周期**：子代理默认共享会话的工作目录，不能假设它自带隔离，必须由薄层先建好 worktree 再告知子代理路径。
- **黑板**：跨子代理传递数据契约，不依赖会话上下文，也不会因上下文裁剪丢失。
- **产物收集与合并**：按 worktree 分支取 diff，冲突回退给对应子代理重做。

| 后端 | 原生调度能力 | 薄层需要补充 |
|---|---|---|
| OpenCode | `agents.<name>.mode: subagent`，主代理经 `subagent` 工具派发，支持前台/后台子会话与子代理权限 | worktree 隔离、黑板、产物收集；子代理共享 cwd |
| Claude Code | `.claude/agents/*.md` + Task 工具，子代理独立上下文与工具集 | 同上 |
| Codex / Gemini CLI | 无原生子代理派发 | 需要外层脚本并发起多个进程；单任务场景无需薄层 |

**"换模型"不等于"换 Agent 产品"。** OpenCode 子代理的 `model` 采用 `provider/model` 形式，可混用 Anthropic、OpenAI、Gemini 或本地 OpenAI 兼容模型，但仍在 OpenCode 运行时内执行；Claude Code 子代理的 `model` 只接受 `sonnet` / `opus` / `haiku` / `inherit`，即只能选 Claude 系列。两者都**不能**把 Codex CLI、Gemini CLI 当作原生子代理——只能通过 Shell 调用对方 CLI（`codex exec` / `gemini -p`），属于嵌套子进程而非原生 subagent。需要跨产品混编时，仍由薄层统一派发各 CLI 进程 + worktree。

另外，Claude Code 子代理不能再派生子代理，OpenCode 的 `general` 子代理同样不能再派，防止无限嵌套；超过一层的并行编排必须由薄层分层派发。

**非确定性提醒：** 子代理派发由模型决定，顺序与并发数不保证可复现。需要固定 DAG 的批量流水线（如夜间全量生成）仍建议用薄层顺序执行或外部脚本，而不是依赖 Agent 自主规划。

**任务清单示例（作为调度提示词或 `AGENTS.md` 的输入，不是自研引擎的内部结构）：**

```yaml
- id: T1
  name: OMS 订单表结构与索引设计
  backend: codex
  kb: { id: oms-service, prefixes: ["spec/", "decisions/"] }   # 本项目库，只看自己分区
  depends_on: []
  output_contract: "sql_ddl + index_rationale"
  blackboard_write: ["schema.oms_order"]

- id: T2
  name: OMS→ERP 字段映射校验
  backend: gemini
  kb:
    - { id: standards,   prefixes: ["cross-system/"] }          # 跨系统契约的唯一来源
    - { id: oms-service, prefixes: ["spec/"] }
    - { id: erp-core,    prefixes: ["spec/"] }
  depends_on: []
  output_contract: "mapping_diff_report"
  blackboard_write: ["contract.mapping_check"]

- id: T3
  name: 订单同步服务实现
  backend: opencode
  kb:
    - { id: standards,   prefixes: ["cross-system/"] }
    - { id: oms-service, prefixes: ["spec/", "decisions/"] }
  depends_on: [T1, T2]                 # 需要表结构 + 映射确认
  blackboard_read: ["schema.oms_order", "contract.mapping_check"]
```

这里体现了一个关键设计：**Worker 之间不直接通信，但通过黑板共享数据契约。** T3 不需要"和 T1 对话"，它只需要读 T1 写在黑板的 `schema.oms_order`。这比让两个异构 CLI Agent 互相发消息可靠得多。

### 5.4 并发隔离：worktree 生命周期

```
派发前：  kb-gateway worktree add --task <task_id>
          （内部执行 git worktree add .worktrees/w-<task_id> -b agent/<task_id>，再把路径告知子代理）
执行中：  Worker 独占该目录，读写自由，不碰主工作区
回收后：  产物 diff 存 artifact 表 → worktree 保留（供人工审查）或按策略清理
合并时：  调度 Agent 按依赖顺序做三方合并；冲突则回退给对应子代理重做
```

**为什么必须是 worktree 而不是同目录 + 锁：**
Codex/OpenCode/Gemini 这些 CLI Agent 工具链假设自己独占工作目录（会执行 `git status`、`git diff`、写入临时文件、跑 build）。加文件锁无法阻止它们读别人半成品状态，也无法阻止 build 产物互相污染。worktree 是文件系统级硬隔离，是唯一零调试成本的做法。

**worktree 的额外收益**：每个 Worker 的改动天然在独立分支，审查时 `git diff agent/T1..main` 就是它的完整产出，不需要从日志里猜它改了什么。

### 5.5 调度控制面：T3 Code（可选外层）

T3 Code 是开源的 **Agent 控制面**（`pingdotgg/t3code`），定位在调度 Agent **之上**，不实现 agent、不换模型：它在本机跑一个 server，接管已经登录好的 Codex / Claude Code / OpenCode / Cursor / Grok 等 CLI，再用桌面 / 网页 / iOS / Android 客户端去管理它们。本项目把它列为**可选的外层控制面**，默认不依赖；启用它不改变 5.1~5.4 的任何结论。

**它解决什么：**

- **多端与会话持久化**：线程、审批、checkpoint、回滚在 T3 的 SQLite + 事件日志里持久化，服务端崩溃可恢复；checkpoint 用隐藏 Git ref 保存，不污染你的分支。
- **远程控制**：手机/网页能审批权限、掐掉卡住的一轮、看进度；执行始终留在拥有工作区的那台机器，客户端不能用自己的文件系统或凭据替代。
- **不替换调度逻辑**：任务拆解和 subagent 派发仍由 OpenCode / Claude Code 等原生完成，T3 只是把它们的 CLI 管起来。

**记忆归属要分清（两层，别混淆）：**

| 记忆类型 | 归属 | 内容 |
|---|---|---|
| 会话级记忆 | **T3 Code** | 线程历史、checkpoint、diff、恢复状态 |
| 模型级上下文与长期记忆 | **各 Provider** | 对话上下文、`.claude`、各自 memory 功能 |

T3 记录"线程跑到哪、能不能回滚"，但不替 provider 维护模型语义记忆；换 provider 模型上下文就换一套，T3 那层会话记录仍可跨 provider 存在。

**与本项目的关系（正交）：** 本项目的 `kb-gateway` MCP server 照常挂到各个 provider 的 MCP 配置里（见 [guides/agent-mcp-配置.md](../guides/agent-mcp-配置.md)），provider 自己连 MCP、调 `kb_search`；T3 不插手 MCP 链路。T3 管"谁来干活、在哪干活、多端可见"，本项目管"干活的人能查到什么知识"。进阶场景可用 T3 的 peer link 把知识库 MCP 跨环境暴露给别的机器上的 agent，但非必须。

**边界提醒：** T3 不是沙箱（agent 仍以你的用户身份运行，能读密钥、动仓库）；必须自备已登录的 provider，否则没有 agent 可用；新线程默认 Full access，自托管时建议先在设置里收紧。安装、配置、典型工作流与排错见 [guides/t3code-使用指南.md](../guides/t3code-使用指南.md)。

---

## 6. 黑板（Blackboard）：异构 Agent 的共享状态

### 6.1 数据模型（SQLite，WAL 模式）

```sql
-- 黑板条目：所有跨 Worker 的共享事实都在这里
CREATE TABLE blackboard_entry (
    entry_id       TEXT PRIMARY KEY,              -- ULID，按时间可排序
    run_id         TEXT NOT NULL,                 -- 一次调度会话 ID
    key            TEXT NOT NULL,                 -- 逻辑键，如 schema.oms_order
    writer_agent   TEXT NOT NULL,                 -- 写入者 agent_id
    writer_task    TEXT NOT NULL,                 -- 来源任务 ID
    content        TEXT NOT NULL,                 -- 正文（Markdown / JSON / SQL）
    content_type   TEXT NOT NULL DEFAULT 'markdown'
                   CHECK (content_type IN ('markdown','json','sql','diff','text')),
    version        INTEGER NOT NULL DEFAULT 1,    -- 同 key 的版本号，递增
    status         TEXT NOT NULL DEFAULT 'ready'
                   CHECK (status IN ('draft','ready','superseded','conflict')),
    read_scope     TEXT NOT NULL DEFAULT 'run',   -- run=本调度内可见 | global=跨调度持久
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (run_id, key, version)                 -- 同 key 允许并存多版本，供仲裁
);

-- 谁读了什么：用于依赖判定、影响面分析，也是审计基础
CREATE TABLE blackboard_access (
    access_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id     TEXT NOT NULL REFERENCES blackboard_entry(entry_id) ON DELETE CASCADE,
    agent_id     TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    access_type  TEXT NOT NULL CHECK (access_type IN ('read','write')),
    read_version INTEGER,                         -- 读到的是第几版，用于检测"读了旧版"
    accessed_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 写入租约：防止同一 key 被两个 Worker 同时写
CREATE TABLE blackboard_lease (
    key          TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    holder_agent TEXT NOT NULL,
    acquired_at  TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at   TEXT NOT NULL,                   -- 超时自动释放，防死锁
    PRIMARY KEY (run_id, key)
);

-- 冲突记录：同 key 多版本且内容不一致时由调度 Agent（或薄层）登记
CREATE TABLE blackboard_conflict (
    conflict_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    key          TEXT NOT NULL,
    versions     TEXT NOT NULL,                   -- JSON: [1,2]
    diff_summary TEXT,
    resolution   TEXT DEFAULT 'pending'
                 CHECK (resolution IN ('pending','auto_merged','human_decided','rolled_back')),
    decided_by   TEXT,
    decided_at   TEXT
);

CREATE INDEX idx_bb_run_key    ON blackboard_entry(run_id, key, version DESC);
CREATE INDEX idx_bb_writer     ON blackboard_entry(writer_agent, created_at DESC);
CREATE INDEX idx_bb_status     ON blackboard_entry(run_id, status) WHERE status IN ('draft','conflict');
CREATE INDEX idx_acc_entry     ON blackboard_access(entry_id, access_type);
CREATE UNIQUE INDEX idx_lease_holder ON blackboard_lease(run_id, holder_agent);
```

**三个设计要点：**

1. `UNIQUE (run_id, key, version)` 而不是 `UNIQUE (run_id, key)` —— 允许同 key 并存多版本，冲突不是靠"锁死"而是靠"并存 + 事后仲裁"，这在异构 Agent 并行时更实际（你无法预先知道会不会撞）。
2. `blackboard_lease` 带 `expires_at` —— Worker 崩溃/超时后租约自动失效，避免整个调度被一个挂掉的 Agent 卡死。这是黑板模式最容易踩的坑。
3. `blackboard_access` 记录 `read_version` —— 若一个 Worker 读了 v1，而 v2 已出现，调度 Agent / 薄层能识别出"它基于过期信息开发"，主动要求重跑。

### 6.2 通信模型对比

| 模型 | 异构 CLI Agent 可行性 | 死锁风险 | 上下文污染 | 审计 | 结论 |
|---|---|---|---|---|---|
| 点对点直连（Agent 互调） | ❌ 三种 CLI 无法互相建立会话 | 高（A 等 B，B 等 A） | 高 | 难 | 不可行 |
| 消息队列（每个 Agent 一个 inbox） | 中（需为每种 CLI 包装轮询机制） | 中 | 中 | 中 | 包装成本高 |
| **共享黑板（读写代 key）** | ✅ 只需 MCP 4 个工具 | 低（租约超时兜底） | 低（按 key 隔离） | 高（全量表记录） | **采用** |
| LangGraph State（框架内共享） | ✅ 但绑定框架 | 低 | 低 | 中 | 作为薄层内部实现，不对外 |

**注意**：黑板是 **调度方（现成 Agent + 薄层）提供给 Worker 的共享存储**，不是 Worker 之间的实时对话通道。Worker 只在"开始前读入"和"完成后写出"两个时点接触黑板。这个约束看起来降低了通信能力，实际上正是它让异构 Agent 并行可用的原因——异构建模无法支持实时对话。

---

## 7. 编排层：现成 Agent vs 自建

| 维度 | 现成 Agent 原生调度（默认） | 纯自建（Python asyncio） | LangGraph |
|---|---|---|---|
| 任务拆解与派发 | Agent 原生 subagent，零代码 | 需自写 planner + scheduler | 需自写节点 |
| 异构后端切换 | 换 Agent 或换子代理配置 | 完全自主 | 通过自定义节点 |
| 顺序 × 并发确定性 | 弱，由模型决定 | 强 | 强 |
| 并发上限 / 超时 | 由 Agent 配置与权限控制，粒度较粗 | 精确控制 | 中等 |
| 黑板共享 | 复用第 6 章 SQLite | 同 | 需与 State 分离 |
| worktree 隔离 | 需薄层先建目录再告知子代理 | 自主 | 自主 |
| 学习 / 维护成本 | 低 | 中（约 300~500 行） | 中 |
| 适配结论 | ✅ 默认采用 | 仅固定流水线时 | 可选 |

**建议**：默认由现成 Agent 担任调度器（优选 OpenCode，Claude Code 亦可），本项目不写 planner/scheduler，只保留薄层。原来自建方案要解决的四个边界问题，现在归属如下：

1. 子进程超时与进程组回收 —— 由 Agent 自身管理；薄层只负责自己 spawn 的进程
2. 黑板与提案队列打通（产出 → 黑板 → 提案 → KB 归档）—— 仍是薄层职责
3. 每个任务绑定不同的 `(kb_id, 前缀)` 授权 —— 由薄层注入规则文件
4. worktree 生命周期（保留供审查 vs 清理）—— 由薄层 `kb-gateway worktree` 管理

只有需要**固定、可复现的 DAG**（如夜间批量生成）才退回薄层顺序执行或外部脚本；这类场景不需要重写通用 planner。

> T3 Code 不在上表的对比维度里：它不是调度器，而是包裹上表"现成 Agent 原生调度"的**外层控制面**（多端、持久化、远程），启用与否不改变上表结论。详见 5.5。

---

## 8. 知识流转闭环

这是整个方案最有价值的部分：让每个 Worker 的开发产出自动变成组织记忆。

```
          ┌─────────────────────────────────────────────┐
          │                                             │
          ▼                                             │
   ┌─────────────┐   检索    ┌──────────┐               │
   │  KB 知识库  │◀─────────▶│  Worker  │               │
   │ (只读契约)  │           │ 开发中    │               │
   └──────┬──────┘           └────┬─────┘               │
          │                       │ 产出                  │
          │                       ▼                       │
          │               ┌──────────────┐                │
          │               │  artifact 表 │  (diff/SQL/    │
          │               │              │   报告/脚本)    │
          │               └──────┬───────┘                │
          │                      │                        │
          │              ┌───────▼────────┐               │
          │              │  黑板 blackboard│  跨 Worker 共享 │
          │              └───────┬────────┘               │
          │                      │                        │
          │              ┌───────▼────────────┐           │
          │              │ proposal 提案队列   │           │
          │              └───────┬────────────┘           │
          │                      │ 人工/调度审核           │
          └──────────────────────┘ 归档 + 索引              │
                     (回到知识库，形成下一个任务的上下文)  ─┘
```

**分层归档规则（防止知识库变成垃圾场）：**

| 产出类型 | 归档位置 | 触发方式 | 是否需要人工 |
|---|---|---|---|
| 代码本身 | 不回 KB，留在 git | 分支合并 | 不需要 |
| 本次任务的决策/踩坑 | `decisions/adr-*.md` | 提案，每个任务最多 1 条 | 抽查 |
| 稳定的映射表、契约补充 | `db/`、`api/`（contract 库） | 提案但**必须人工合并** | 必须 |
| 可复用脚本/SQL | `artifacts/scripts/` | 自动归档（`write_policy` 允许） | 抽查 |
| 大段调试日志 | 不归档，只存 artifact 表 7 天后清理 | 自动 | 不需要 |

**这条闭环的价值**：第二次做同类任务时，`kb_search` 会先命中上次的 ADR 和踩坑记录，Worker 不需要从零推导。多项目协同场景下尤其明显——OMS 改字段，下次 ERP 的 Worker 一搜就能看到"上次这个字段转换踩了什么坑"。

---

## 9. 存储与性能

### 9.1 规模假设与选型验证

| 项目 | 假设值 | 选型是否能撑住 |
|---|---|---|
| 知识库文档数 | 3~5 个库，每库 500~3000 篇 | LanceDB 单表 10 万级向量无压力 |
| 分块总数 | 约 3~10 万块 | 单机内存索引约 200~400MB |
| 图片总数 | 每库 100~1000 张架构图 / ER 图，512 维 `float32` | 约 2KB/条，1 万张仅 20MB，可忽略 |
| 并发 Worker 数 | 3~6 | SQLite WAL 支持多读 + 单写串行，够用 |
| 检索 QPS | 峰值 20~30（6 Worker × 每任务 5 次检索） | LanceDB 单机 50~100 QPS 可满足 |
| 索引增量延迟 | 目标 < 30s | watcher debounce 5s + 增量 upsert 可达成 |

**性能瓶颈预判**：真正的瓶颈不是检索，而是 **embedding 计算**。本地 `bge-m3` 在 CPU 上约 20~40 块/秒，全量重建 1 万块需要 4~8 分钟。因此：

- 增量索引用 debounce 合并（同一文件 5 秒内多次修改只算一次）
- 全量重建放在后台线程 + 进度上报，不阻塞检索（检索读旧索引，重建完成后原子切换）
- embedding 批量 `batch_size` 默认 16，可调至 32（内存换速度）；文本与视觉 profile 都按该值分批编码，OCR 逐图识别不使用该参数

### 9.2 索引一致性策略

```
写入路径：变更事件 → debounce / 内容哈希 → SQLite 持久化入队 → 解析分块
         → BM25 / metadata 更新 → 文本 embedding + 图片编码（仅 vector_enabled=true）
         → LanceDB 文本表 / 图片表按代次 upsert → 标记任务完成 → 推进索引版本

一致性保证：
  · 每次 upsert 以 doc_id + model_generation 为粒度替换旧块，避免残留
  · 文本表与图片表各自记录代次，换视觉模型只重建图片表
  · 图片以 image_hash 去重，多文档引用共享同一向量行，引用计数归零才删除
  · 同一 doc 的并发修改由单一 indexer 写者串行发布，embedding 可有界并行
  · 索引状态表记录每个 doc 的 content_hash，hash 未变则跳过（幂等）
  · 任一文档任务失败则不推进对应 ref 的 indexed_rev，旧索引继续服务
```

### 9.3 持久化索引队列与状态

索引任务与文档元数据共用 SQLite（WAL），不引入独立 MQ。任务类型至少包括 `index_document`、`delete_document`、`rebuild_kb`、`runtime_install` 和 `model_download`，统一在 Web 展示；文档任务字段如下：

| 字段组 | 内容 |
|---|---|
| 定位 | `job_id`、`kb_id`、`ref`、`path`、`operation` |
| 幂等 | `content_hash + model_generation`，与定位字段组成去重键 |
| 调度 | `status`、`priority`、`attempt`、`next_retry_at`、`lease_owner/lease_expires_at` |
| 结果 | `total_chunks / embedded_chunks`、`error`、`created_at / started_at / finished_at` |

任务按其作用域分两类：`knowledge`（索引与重建，`kb_id` 有效）和 `model`（`runtime_install` / `model_download`，`kb_id` 为空、`ref` 存 `profile_id`）。作用域由 `job_type` 派生，不单独建表；任务列表、`GET /api/jobs?scope=` 与 `jobs list --scope` 均可按作用域过滤，Web 任务表额外展示类型标签并把模型任务的 `KB / ref` 渲染为「模型 · profile_id」，避免模型下载看起来像知识库任务。

状态机为 `queued → running → succeeded`；可恢复错误进入 `retry_wait` 后指数退避，超过上限进入 `failed`，也可手动取消为 `cancelled`。服务重启时将过期租约的 `running` 任务回收为 `queued`，chunk ID 由 `(kb_id, ref, path, content_hash, chunk_index, model_generation)` 确定化，保证重放不会制造重复块。

- **去重与合并**：watcher、hook、轮询和手动重建可以重复通知；相同去重键的未完成任务只保留一个。同一文件在去抖窗口内连续变化，只保留最新内容哈希，旧任务若已开始则其结果不得覆盖新代次。
- **进度与版本**：每库每 ref 记录 `observed_rev`、`indexed_rev`、dirty/待提交状态、各状态任务数、当前模型代次和最后错误。只有该 rev 的全部变更任务成功后才推进 `indexed_rev`；hook 不得提前写“已索引”。
- **向量开关**：`vector_enabled=false` 时只执行解析、元数据和 BM25 更新，不创建 embedding 子任务，并取消该库尚未开始的向量任务；旧向量不参与检索。重新开启后按内容哈希与模型代次补建，未 ready 前继续使用 BM25。
- **模型切换**：模型或维度变化生成新的 `model_generation`，为所有 `vector_enabled=true` 的库创建全量任务。旧代次继续检索，新代次按库完整构建后原子切换，失败不影响旧代。
- **背压**：embedding 采用有界并发和固定批大小，队列长度、重试和死信均可见；不得因本地模型推理阻塞 MCP/Web 请求。

---

## 10. 工程结构

```
kb-dev-system/
├── pyproject.toml                  # uv 项目、基础依赖与 local-models optional extra
├── uv.lock                         # 锁定依赖；基础同步不包含机器学习运行时
├── kb_gateway/                     # MCP + Web 单实例知识库网关
│   ├── server.py                   # MCP / 管理 API / Web UI 入口
│   ├── tools.py                    # 7 个 MCP 工具实现（含 kb_init_guide）
│   ├── web/                        # 知识库、索引任务、提案和模型管理页面/API
│   ├── models/                     # 线上客户端、本地下载/运行、密钥与状态管理
│   ├── registry.py                 # kb_registry.yaml 解析、两种 source_type 统一
│   ├── parser/
│   │   ├── markdown.py             # 表格/代码块/front matter 结构化解析
│   │   ├── openapi.py              # OpenAPI 按 endpoint 切分
│   │   └── image.py                # caption 抽取 / 可选多模态描述
│   ├── chunker.py                  # 分块策略（表格保留表头）
│   ├── embedder.py                 # 活动模型路由；本地运行时延迟导入
│   ├── indexer/
│   │   ├── watcher.py              # watchdog 去抖 + Git ref / 文件指纹定时对账
│   │   ├── queue.py                # SQLite 持久化任务、租约、重试与幂等
│   │   ├── full_rebuild.py         # 后台全量重建 + 模型代次原子切换
│   │   └── state.py                # content_hash、observed_rev、indexed_rev 状态
│   ├── search/
│   │   ├── vector.py               # LanceDB 检索
│   │   ├── bm25.py                 # 全文检索（含代码符号名）
│   │   └── fusion.py               # RRF + 权威加权
│   ├── proposal.py                 # 提案队列、base_version 校验、归档
│   └── audit.py                    # 审计日志
│
├── orchestrator/                   # 薄层编排（不自研 planner / DAG 引擎）
│   ├── worktree.py                 # worktree 分配与回收，供调度 Agent 调用
│   ├── blackboard.py               # 第 6 章 SQLite 实现
│   ├── artifacts.py                # 按 worktree 分支收集子代理产物
│   └── merger.py                   # 产物合并、冲突检测
│
├── workers/
│   ├── base.py                     # WorkerAdapter 协议
│   ├── codex.py / opencode.py / gemini.py / claude.py
│   └── rules/                      # 各后端注入的规则模板（含 kb + prefixes 声明）
│
├── config/
│   ├── kb_registry.yaml            # 见 3.2
│   ├── agent_grants.yaml           # Agent → 允许 (kb_id, 前缀) 白名单
│   └── orchestrator.yaml           # 并发上限、超时、重试
│
└── scripts/
    ├── kb_init.sh                  # 初始化目录、写 index.md 模板、注册
    ├── kb_index.sh                 # 手动触发索引
    └── git_hooks/post-merge        # 合并后触发增量索引
```

**`agent_grants.yaml` —— 授权的唯一来源：**

```yaml
grants:
  - agent_id: cursor-main
    allow:
      - { kb: erp-core,    prefixes: ["*"] }        # 你本人：全库可读
      - { kb: standards,   prefixes: ["*"] }
    write: proposal

  - agent_id: codex-worker-1                        # ERP 侧 Worker
    allow:
      - { kb: erp-core,    prefixes: ["spec/", "decisions/"] }
      - { kb: standards,   prefixes: ["standards/", "cross-system/"] }
    write: proposal

  - agent_id: gemini-worker-1                       # 映射校验 Worker
    allow:
      - { kb: standards,   prefixes: ["cross-system/"] }   # 只给契约分区
      - { kb: erp-core,    prefixes: ["spec/"] }
    write: proposal

  - agent_id: opencode-worker-1                     # OMS 侧 Worker
    allow:
      - { kb: oms-service, prefixes: ["spec/", "decisions/"] }
      - { kb: standards,   prefixes: ["standards/"] }
    write: none                                     # 只读，产出由调度 Agent 代提交
```

> `prefixes: ["*"]` 表示该 kb 全部分区。前缀同样支持 glob（`["api/**"]`），与注册表的 `prefix_rules` 用同一套匹配实现。

**默认拒绝**：`kb_search` 收到不在 grants 里的 `(kb_id, prefix)` 组合直接报错并记审计日志，而不是静默过滤。这样 Agent 的越权尝试会立刻暴露在你的日志里，而不是悄悄拿到空结果继续瞎写。

---

## 11. 部署与启动顺序

```bash
# 1. 基础安装（适用于线上模型，不安装 torch/transformers 等本地运行时）
uv sync
uv run kb-gateway init --config ~/.kb-gateway/kb_registry.yaml

# 2. 建唯一的"标准性资产"仓库（也可在 Web 新增）
mkdir -p D:/code/kb-standards/{standards,cross-system}
uv run kb-gateway kb add --id standards --source-type external --repo D:/code/kb-standards

# 3. 建项目内嵌知识库（Agent 可先调用 kb_init_guide 获取清单）
cd D:/code/erp-core
mkdir -p knowledge/{spec,decisions,_draft}
uv run --project D:/code/knowledge-base-mcp kb-gateway kb add --id erp-core --source-type embedded --repo . --knowledge-root knowledge

# 4. 在终端一启动常驻服务（MCP + Web + watcher + 队列消费者）
uv run --project D:/code/knowledge-base-mcp kb-gateway serve --transport http --host 127.0.0.1 --port 8765 --watch
# Web: http://127.0.0.1:8765/

# 5. 在终端二触发首次全量索引（异步入队；也可在 Web 操作）
uv run --project D:/code/knowledge-base-mcp kb-gateway reindex --all --full --ref main --progress

# 6. 接入各 Agent（见 4 章配置片段），验证
uv run --project D:/code/knowledge-base-mcp kb-gateway doctor --agent cursor-main

# 仅当准备运行本地模型时才需要安装；Web 首次启动本地模型会执行等价任务
uv sync --extra local-models
```

**`doctor` 子命令是必要的**——知识库这类基础设施的故障往往表现为"Agent 说没找到资料"，根因可能是授权配错、watcher 没起、队列积压、本地运行时缺失、embedding 维度不匹配、路径符号链接没解析。把这些检查收敛成一条命令，能省掉大量排查时间。

---

## 12. 分阶段实施

| 阶段 | 范围 | 预计工作量 | 验收 |
|---|---|---|---|
| **P0 打底** | uv 项目 + registry + Markdown 分块 + LanceDB + `kb_search`/`kb_read`/`kb_list` + `kb_init_guide` | 2~3 天 | Cursor 能检索并溯源；新项目仅凭初始化工具即可获得完整建库清单 |
| **P1 混合检索** | BM25 + RRF + front matter 过滤 + 每库 `vector_enabled` 与明确降级 | 2 天 | 精确字段命中映射行；关闭向量后仍可 BM25 检索且不产生向量任务 |
| **P2 双形态与队列** | embedded 库 + git hook + watcher + 定时对账 + SQLite 持久化队列 + Web 索引状态 | 1~2 天 | 提交后 30 秒内入队可检索；重复事件幂等；hook 缺失可收敛；重启任务恢复 |
| **P3 共享写与 Web** | proposal + base_version + 审计 + Web 知识库配置/提案 diff 审查 | 2 天 | 并发提案后者标 stale；Web 可新增配置知识库且不能批准 stale 提案 |
| **P4 调度与薄层** | 现成 Agent 作调度器（OpenCode / Claude Code 原生 subagent）+ worktree 分配 + 黑板 + 产物合并 | 2~3 天 | 调度 Agent 自行拆解并派发子代理，各自在独立 worktree 工作，产物可合并、黑板数据正确传递 |
| **P5（已实现）** | Web 线上/本地模型管理、按需 local-models、模型代次切换 + 产出归档/ADR/图片向量（架构图 / ER 图，双塔模型） | 2 天 | 基础安装无 ML 依赖；本地安装下载运行可观测；模型切换不混维度；文本与图片可分别重建；知识流转闭环可运行 |

**建议严格按 P0→P5 推进，每个阶段结束你都应该能实际用起来。** 不要一次把 P4 的编排写完再回头调检索——检索质量不到位时，并行 Worker 只会更快地产出错误代码。

---

## 13. 风险与避坑清单

| 风险 | 表现 | 对策 |
|---|---|---|
| **索引重复** | worktree 或重复事件导致同一文档被索引 N 次 | committed 索引走 git-object + 队列去重键 + 单写者发布 |
| **手工修改漏索引** | 绕过 Worker 改文档，或 hook 漏装/事件丢失 | watcher 去抖 + hook 通知 + 定时 ref/内容指纹对账；git-object 未提交只标待提交 |
| **队列状态失真** | hook 已写完成但 embedding 失败，或服务重启丢任务 | hook 只入队；全部任务成功后推进 indexed_rev；持久化租约与重试 |
| **契约漂移** | 多个 Worker 各自"理解"接口，代码对不上 | contract 库标记 `authoritative`，检索结果加权，提示词强制"契约优先" |
| **提案污染** | Agent 大量低质提案淹没审核队列 | 每任务提案数上限（如 3 条）+ `target_path` 白名单 + 自动去重（content_hash） |
| **黑板死锁** | Worker 崩溃后 key 租约不释放 | 租约 `expires_at` + 调度器定期清理 |
| **检索噪音** | 语义检索把无关文档排前面 | 强制传 `kb_id + prefixes` + `doc_type`/`status` 前置过滤 + RRF 融合 |
| **embedding 打架** | 不同模型/维度混入同一索引，检索结果不可比 | 全局唯一活动配置；模型切换新建 model_generation，完整重建后按库原子切换 |
| **本地依赖过重** | 只用线上模型也被迫下载 torch 等大型库 | 基础 uv 依赖排除 ML 库；仅 Web 启动本地模型时安装 local-models extra |
| **密钥或模型路径泄露** | API 回显密钥，或模型下载写到任意目录 | secret_ref + 响应脱敏；下载路径限制在 model_cache_path 并拒绝目录穿越 |
| **Agent 越权** | Worker 检索到不该看的目录 | grants 的 (kb_id, prefix) 白名单 + 默认拒绝 + 审计日志告警 |
| **上下文爆炸** | 一次检索返回几十块塞满窗口 | `top_k` 默认 5，返回内容截断 + 只回 `chunk` 不回全文 + 需要时再 `kb_read` |
| **表格丢失** | 映射表按行拍平，字段搜不到 | 表格整表切分 + 重复表头（3.5） |
| **路径符号链接** | 知识库根目录是软链，watcher 不跟随 | 注册表加载时 `realpath` 归一化，全部内部用绝对真实路径 |

---

## 14. 与现成方案的对比（为什么自建是对的）

| 维度 | 本方案（自建） | TencentDB-Agent-Memory | Dify 知识库 | Munder Difflin |
|---|---|---|---|---|
| 知识库两种物理形态（独立/项目内嵌） | ✅ 原生支持 | ⚠️ 需手动同步 | ❌ 仅平台内 | ❌ 无 |
| 库/分区授权 + 越权拒绝 | ✅ 白名单硬校验 | ✅ 有 ACL | ⚠️ 权限较粗 | ❌ |
| 契约/过程/产出三类资产分层 | ✅ authority + write_policy | ✅ 有资产分类 | ⚠️ 需靠标签 | ❌ |
| Markdown 表格/代码块专项处理 | ✅ 自控 | ❌ 通用切片 | ❌ 通用切片 | ❌ |
| 增量索引（watcher + hook + 对账 + 持久化队列） | ✅ | ❌ 手动 ingest | ⚠️ 手动/部分 | ❌ |
| 异构 Worker（codex/opencode/gemini） | ✅ Adapter 自由 | ⚠️ 需走 Proxy | ❌ 不涉及 | ✅ 原生 |
| 黑板通信 | ✅ 完全自控 | ⚠️ 记忆层非通信层 | ❌ | ✅ 内置 |
| 部署复杂度 | 低（uv + 单进程 + 嵌入式存储，本地模型按需） | 中（PG/TCVDB + 服务） | 高（容器/DB/账号） | 低（桌面应用） |
| 可改造性 | ✅ 全代码在手 | ⚠️ 团队向，改动成本高 | ⚠️ 二次开发门槛 | ❌ 黑盒 |
| 适合你的场景（个人/多项目/契约协同） | ✅ | ⚠️ 团队包袱重 | ⚠️ 太重且不灵活 | ⚠️ 只能验证不能长期 |

**结论**：你的核心诉求是"共享 + 授权 + 双形态 + 契约优先 + 增量"，这五项组合没有任何现成系统同时满足。TencentDB-Agent-Memory 最接近，但它的定位是团队记忆底座（多租户、成员、权限体系都是为多人设计的），且缺文件监听和表格专项处理；Dify 定位是应用侧 RAG，物理形态被平台锁死。自建的成本集中在 P0~P2（约 5~7 天），换来的是这套底座未来所有项目都能复用、且随时可以按需扩展。

---

## 15. Web 管理与向量模型

### 15.1 单实例管理面

`kb-gateway serve --transport http` 在同一进程挂载 `/mcp`、管理 REST `/api` 和 Web UI。Watcher、定时对账、任务调度器、索引写入器和模型管理器都由这一实例持有；Web 不另起索引进程。默认仅监听 `127.0.0.1`，如绑定非回环地址必须另配访问认证。

| 页面 | 核心能力 | 主要 API |
|---|---|---|
| 知识库 | 新增、编辑、启停、校验路径与授权、设置 `vector_enabled`、触发全量/增量重建 | `GET/POST /api/kbs`、`GET/PATCH /api/kbs/{kb_id}`、`POST /api/kbs/{kb_id}/reindex` |
| 索引状态 | 展示 `observed_rev/indexed_rev`、向量块数/维度、dirty/待提交、队列进度、模型代次、最后错误；重试失败任务 | `GET /api/kbs/{kb_id}/index-status`、`GET /api/jobs`、`POST /api/jobs/{job_id}/retry` |
| 提案审查 | 查看 diff、提交者、理由、base_version 和审计；批准/拒绝，禁止批准 stale | `GET /api/proposals`、`GET /api/proposals/{id}`、`POST /api/proposals/{id}/approve|reject` |
| 模型配置 | 弹窗新增/编辑配置、已安装模型选择、线上连接测试、活动切换、本地下载/启动/停止与真实字节进度、全局下载设置 | `/api/models`、`/api/models/inventory`、`/api/models/settings`、`/api/models/{id}/test|activate|download|start|stop`、`/api/models/install` |

知识库新增和配置修改先校验 `kb_id` 唯一性、真实路径、Git 仓库边界和目录权限，再原子更新 registry 并记录审计。关闭向量不会删除文档和 BM25；模型、索引及提案操作全部复用第 9 章的持久化任务与状态，不通过 UI 同步阻塞执行。

### 15.2 线上与本地模型

模型配置支持多个 profile，但 `embedding.active_profile` 同时只有一个，所有启用向量的库共用该活动配置，避免同一检索链路混入不同模型或维度。

- **线上模型**：填写 provider、endpoint、model、dim、batch_size 和 API key。密钥保存为 `secret_ref`，读取接口只返回 `configured: true` 等脱敏状态；连接测试不会触发任何本地机器学习依赖安装。
- **本地模型**：通过弹窗填写受支持的模型 ID、固定 revision 和运行时参数；切换到本地类型后可从已安装/推荐清单选择，自动回填 `model/dim/revision/modality`。模型文件只能下载到 `storage.model_cache_path` 内由服务生成的目录，拒绝自定义越界路径与目录穿越。
- **模型清单**：`GET /api/models/inventory` 扫描模型缓存，只有存在权重文件的快照才列为已安装；若失败下载留下较新的空快照，选择最新的完整快照而不是直接判为未安装。按 `modality=text|vision|ocr` 区分文本、视觉与 OCR 模型，并提供 `BAAI/bge-m3`、`OFA-Sys/chinese-clip-vit-base-patch16` 与 OCR 三个默认推荐项。OCR 仓库名随下载源切换（HuggingFace `SWHL/RapidOCR`、ModelScope `RapidAI/RapidOCR`），且只下载中文 PP-OCRv4 运行子集，避免拉取 torch/paddle/mnn 全量权重。页面不再单列“本地运行库”区，运行库依赖在下载模型时自动安装。
- **模型目录**：页面与 `POST /api/models/open-folder` 可调用系统文件管理器打开已安装模型的快照目录。后端只接受清单中已扫描到的模型和 revision，并校验目标仍位于 `storage.model_cache_path` 内，不接受任意本机路径。
- **revision 归一化**：表单提交的空字符串在模型校验时归一化为 `None`，避免 `snapshot_download(revision="")` 拼出 `/revision` 之类的无效地址而 404。
- **下载来源**：`embedding.download` 支持 `source: huggingface|modelscope`、`hf_endpoint`、`modelscope_endpoint` 与 `proxy`。HuggingFace 通过 `snapshot_download` 的文件级进度聚合字节；ModelScope 通过公开文件接口逐文件流式下载，两种来源落到同一缓存结构，进度口径一致。代理以临时环境变量方式注入，下载结束即恢复，不污染进程环境。
- **OCR**：`ocr_profile` 与文本、视觉 profile 并列，`modality=ocr` 且 `dim=0`。启用后索引会对架构图、ER 图与截图做文字提取，把结果并入图片 caption 与图片分块，使图内文字可被关键词与文本向量召回；RapidOCR 依赖或模型缺失时记录一次降级原因，不影响其他模态。切换 OCR profile 会入队全量重建。
- **状态展示**：运行时安装、模型下载、模型运行是三个独立状态。Web 分别展示 `installing/installed/failed`、由真实下载字节聚合出的百分比/已下载量/总量/速度/ETA，以及 `stopped/starting/running/unhealthy`；只有本地下载和加载都成功才写 100%，失败可重试，切换模型后按第 9 章重建索引代次。
- **视觉模型**：`vision_profile` 与 `active_profile` 分离管理，各自独立安装、下载、启停与切换。换视觉模型只重建图片表 `kb_<kb_id>__img`，文本代次不动；任一模型不可用时只降级对应模态，另一模态继续服务。

### 15.3 uv 与按需依赖

项目由 uv 管理，`pyproject.toml` 声明基础依赖和可选 extra，`uv.lock` 锁定版本：

```toml
[project.optional-dependencies]
local-models = [
  "torch",
  "transformers",
  "sentence-transformers",
  "rapidocr-onnxruntime",
]
```

基础 `uv sync` 和纯线上模式只安装 MCP、Web、解析、检索等基础依赖，**不得包含本地机器学习库**，服务入口也不得在启动时导入这些库。在 Web 点击“下载”或“启动”本地模型时，下载任务会先检测对应运行库，缺失则在同一任务里执行 `uv sync --extra local-models`，成功后再下载模型并展示真实进度；本地运行时采用延迟导入/独立子进程隔离。CLI 可执行等价的 `uv sync --extra local-models`。

---

## 附录 A：Agent 提示词模板（直接放进规则文件）

```markdown
## 知识库使用规则

本项目可用知识范围（越权调用会直接报错，不是返回空结果）：
- `{project_kb}` + 前缀 `spec/`、`decisions/`：本项目已冻结设计与决策记录
- `{project_kb}` + 前缀 `_draft/`：本分支草稿（默认降权，仅自己使用）
- `standards` + 前缀 `cross-system/`：跨系统契约与字段映射
- `standards` + 前缀 `standards/`：通用编码与命名规范

强制规则：
1. 涉及接口、字段映射、状态机、同步规则时，**必须先检索 `standards/cross-system/` 和本项目 `spec/`**，
   不允许凭记忆或推测编写契约相关内容。
2. 检索结果中 authoritative=true 的片段是最高优先级事实，与之冲突的代码/注释一律以知识库为准。
3. 检索结果 status=deprecated 的片段不得作为实现依据。
4. 每次检索必须显式给出 kb_id 与 prefixes；需要未授权的资料时，报告缺少授权而不是绕过。
5. 任务完成后，若产生了新的决策、踩坑结论或可复用脚本，调用 kb_write_candidate 提交提案，
   target_path 只能是 `decisions/` 或 `_draft/`，不得提交 `spec/` 与 `standards/cross-system/`（契约必须人工合并）。
6. 需要读全文时用 kb_read(abs_path)，不要用 kb_search 反复试关键词。   ← 省 token 的关键
```

## 附录 B：关键技术参数建议

| 参数 | 建议值 | 说明 |
|---|---|---|
| 分块大小 | 512 token / 重叠 64 | 技术文档的甜点区；表格例外 |
| 向量召回宽度 | `top_k * 3` | 给 RRF 留融合空间 |
| RRF 常数 k | 60 | 通用经验值 |
| 权威加权 | contract ×1.15，frozen ×1.1 | 契约优先但不绝对压制 |
| 并发 Worker 上限 | 3~4（本地模型）/ 6~8（云端模型） | 受 embedding 与 LLM 限流约束 |
| 图片长边上限 | 2048（最低 224） | 兼顾 ER 图小字可读性与编码耗时，再大对 CLIP 收益递减 |
| 单图向量维度 | 512（Chinese-CLIP ViT-B/16） | 图片表独立维度，与文本表解耦 |
| 图片任务并发 | 1~2 | 图像编码在 CPU 上明显慢于文本，避免挤占文本队列 |
| watcher debounce | 5s | 兼顾实时性与 embedding 开销 |
| worktree 保留 | 合并后保留 7 天 | 供人工审查，之后按需清理 |
| 提案单任务上限 | 3 条 | 防审核队列被淹没 |
</content>
