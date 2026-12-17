# knowledge-base-mcp

> 自建的多 Agent 共享知识库网关。用一套 MCP 协议，让 Cursor / Codex / OpenCode / Gemini 等编码 Agent 共用多项目、可溯源的知识。**当前重点是跨项目知识库共享，不是多 Agent 并发修改同一项目。**

**当前稳定范围：P0–P3 + P5 模型与知识闭环**。包含 Registry、混合检索、索引自动化、Web 状态与提案审查、线上/本地模型管理、模型代次隔离及图片向量。P4 的 worktree、黑板和产物合并代码仅作实验性保留，**并行开发暂缓演进、未经完整测试，不建议用于生产**；完整 working-ref 路由尚未启用。服务提供 13 个 MCP 工具与对应 CLI，其中 4 个黑板工具同属实验能力。

---

## 这是什么

一句话：**给 Agent 装一个外挂的、多项目共享的、可溯源的长期记忆。**

它解决三个现实问题：

1. **Agent 之间知识不共享** —— 每个 Agent 的上下文窗口是孤岛，上一个任务里踩过的坑，下一个任务重新踩。
2. **跨项目契约不一致** —— OMS、PDM、ERP 等项目的 Agent 各自基于“记忆里的接口”写代码，缺少统一、可溯源的契约来源。
3. **知识无法沉淀** —— 开发产出散落在各个分支、各个窗口里，项目做完就丢了。

---

## 核心设计（三条规则）

1. **Agent 只认 `kb_id`，不认目录。**
   知识库物理上在哪（独立仓库，还是项目仓库里的 `knowledge/`），对 Agent 完全透明。

2. **仓库 = 知识库，目录 = 分区。**
   `kb_id` 绑定 Git 仓库边界，不绑定内容主题。库内分类用目录前缀（`prefixes`），不为分类拆出新库。
   实测结论：同一仓库里拆多个 kb_id 是纯负收益（索引遍历 ×N、ref 追踪 ×N、跨分区检索失效），收益为零。

3. **知识库只读，产出走提案。**
   Worker 不能直接改知识库正文，只能写黑板和提案队列。多 Agent 并发下，契约变更必须人工确认后归档。

---

## 关键概念

| 概念 | 定义 | 对应实现 |
|---|---|---|
| `kb_id` | 一个 Git 仓库 | `standards` / `knowledge-base-mcp` / 各项目仓库 |
| 分区（partition） | 仓库内的目录前缀 | `spec/`、`decisions/`、`cross-system/` |
| `authority` | 内容权威级 | `contract`（检索结果加权，提示词最高优先级）/ `note` |
| `write_policy` | 写入通道 | `read_only` / `proposal_only` / `true`（允许直写） |
| `ref` | 当前唯一服务的知识版本 | 仅 `kb.index_ref`（通常 `main`）；`feature/*`、`working:<task>` 会明确拒绝 |
| 提案（proposal） | Agent 的知识写回请求 | 带 `base_version` 校验，防止并发覆盖 |
| 黑板（blackboard） | 实验性的跨 Worker 状态 | 代码保留但暂缓演进，未经完整测试 |

---

## 架构速览

```
Agent(codex/opencode/gemini) ──MCP──▶ KB Gateway ──▶ 存储
                                    ↑        ↑
 调度 Agent（实验性，暂缓）           │        └─ Watcher / Git Hook / 定时对账
                              Web 管理 UI + /api
```

- **KB Gateway**：单实例 MCP + Web 服务，当前 13 个工具，含 `kb_write_candidate` 提案入口与 4 个黑板工具
- **初始化指导**：其他项目调用 `kb_init_guide` 即可获得目录、front matter、registry、首次索引与接入清单；工具本身不写文件
- **知识库配置**：调用 `kb_register` 可新增或部分更新知识库（仓库目录、知识子目录、索引方式、读写策略、向量开关）；写入前做单库与整体校验，`install_hooks=true` 时可选同机安装 Git hooks。CLI `kb add` 与 MCP `kb_register` 共用同一注册入口与校验，默认值完全一致；`kb add` 仅用于新增，kb_id 重复会直接报错，repo 统一写回绝对路径
- **Hook 模板**：远程客户端调用 `kb_hooks_template` 拿到渲染好的 `post-commit` / `post-merge` 内容与目标路径，由 Agent 以 LF 写入本地 `.git/hooks`；同机场景直接用 `kb_register(install_hooks=true)` 或 CLI，无需 git 命令即可安装
- **检索链路**：front matter 过滤 → 向量召回（每库可关闭）+ SQLite BM25 → RRF 融合 → 权威加权；向量关闭、未就绪或运行不可用时明确降级。`kb_search` / `kb_read` / `kb_reindex` 只服务配置的 `index_ref`，其他 ref 明确报错
- **版本边界**：`serve_refs` 与 `allow_working_ref` 仅为预留配置，不启用多 ref 或 working 草稿；避免不同分支覆盖同一套索引
- **图片/图表检索（P5）**：Markdown 中的架构图、ER 图会生成 caption 文本分块；配置 `vision_profile` 后使用本地 CLIP 双塔写入独立图片表 `kb_<kb_id>__img`，视觉依赖不可用时保留 caption 检索
- **索引**：committed 内容走 Git 对象库（`git show <ref>:<path>`）；watcher、hook 和定时对账统一进入 SQLite 持久化队列，支持幂等、重试和重启恢复
- **Web 管理面**：HTMX + Jinja2 单实例管理页，包含索引状态、知识库新增/编辑、向量模型与提案 diff 审查；提案批准前再次校验 base_version，stale 提案禁止批准
- **模型依赖**：uv 管理项目；线上模型零本地 ML 依赖，只有首次运行本地模型才安装 `local-models` extra 并下载模型
- **并发隔离（实验性，暂缓）**：每个 Worker 一个独立 `git worktree`；代码保留但未经完整测试
- **黑板通信（实验性，暂缓）**：4 个 MCP 工具覆盖写、读、租约与冲突仲裁，不属于当前知识共享稳定闭环
- **产物合并（实验性，暂缓）**：`artifact merge` 默认 dry-run，`--apply` 才合并；多任务 apply 非原子，冲突只 abort 当前合并
- **调度控制面（可选）**：可用 T3 Code 作为外层控制面包裹 Codex / Claude Code / OpenCode 等，提供多端访问、会话持久化与远程审批；与知识库 MCP 正交集成（见 [使用指南](knowledge/guides/t3code-使用指南.md)）

---

## 仓库结构

```
knowledge-base-mcp/
├── README.md                     # 本文件
├── knowledge/                    # 本项目内嵌知识库（kb_id: knowledge-base-mcp）
│   ├── index.md                  # 库入口
│   ├── spec/                     # 冻结设计文档（contract 级）
│   │   ├── 01-多Agent共享知识库架构.md
│   │   └── 02-Branch与Worktree与内嵌知识库.md
│   ├── guides/                   # 接入配置与使用指南
│   └── decisions/                # ADR 与选型记录
│
└── 代码目录
    ├── pyproject.toml + uv.lock   # uv 项目；local-models 为可选 extra；jinja2 用于 Web 模板
    ├── kb_gateway/
    │   ├── common.py             # 通用工具：run_git / matches_glob / as_str_list / now_iso / new_ulid
    │   ├── config/               # 配置层：models（注册表模型）+ registry（上下文与 YAML 加载保存）
    │   ├── core/                 # 纯逻辑层：chunker / parser / image_parser / bm25 / embedder（文本与视觉）
    │   ├── models/               # P5：模型代次 / 运行时安装下载 / 状态存储 / ModelManager
    │   ├── storage/              # 持久化层：文本与图片 vector / state / jobs / proposals / blackboard
    │   ├── services/             # 用例编排层：indexing / search / automation / proposals
    │   ├── orchestrator/         # P4 薄层：worktree 生命周期 / 产物收集 / 三方合并与冲突回退
    │   ├── tool/                 # MCP 工具实现：guides / hooks / register / status / search / read / reindex / write / blackboard
    │   ├── api/                  # 协议适配层：mcp_tools（MCP 声明）/ http（REST 与 HTMX 片段）/ app（组装与 serve）
    │   │   └── web/              # Jinja2 模板与 HTMX、diff2html 静态资源
    │   ├── cli.py                # 命令行入口
    │   └── desktop.py            # 桌面控制台
    ├── scripts/git_hooks/        # post-commit / post-merge 异步通知模板
    ├── tests/                    # pytest 套件
    ├── packaging/                # PyInstaller spec 与构建脚本
    └── config/                   # kb_registry.yaml；授权配置仍属后续阶段
```

> 注意这个仓库自身的示范性：**它既是网关的代码工程，同时又是一个 `source_type: embedded` 的知识库**。`knowledge/` 目录随代码一起 Git 版本管理，改了设计文档和改代码走同一套评审。

---

## 快速开始

```bash
# 1. 基础安装（使用线上向量模型或内置占位模型；不安装本地机器学习依赖）
uv sync

# 2. 首次使用：复制本地注册表（含本机路径，不提交 Git）
cp config/kb_registry.example.yaml config/kb_registry.yaml
# PowerShell：Copy-Item config/kb_registry.example.yaml config/kb_registry.yaml

# 3. 按需注册其他知识库（也可用 kb_init_guide 获取清单）
#    与 MCP kb_register 同一套校验：repo 目录必须存在，非法 kb_id 直接报错；输出附 checks 提示
uv run kb-gateway kb add --config config/kb_registry.yaml --id demo --source-type external --repo D:/code/kb-demo --knowledge-root knowledge

# 4. 构建索引（默认增量；--full 忽略内容哈希全量重建）
uv run kb-gateway reindex --config config/kb_registry.yaml --kb knowledge-base-mcp --full

# 5. 查看索引状态与分区
uv run kb-gateway list --config config/kb_registry.yaml --prefixes

# 6. 启动 MCP + Web + watcher + 队列消费者（客户端连接 http://127.0.0.1:8787/mcp）
uv run kb-gateway serve --config config/kb_registry.yaml --transport streamable-http --host 127.0.0.1 --port 8787

#   Web 索引状态：http://127.0.0.1:8787/
#   Web 向量模型：http://127.0.0.1:8787/models
#   本地模型点“启动”后会依次入队 runtime_install 与 model_download，状态和错误在页面轮询展示
#   由客户端拉起进程时改用 --transport stdio；stdio 需要后台索引时追加 --watch

# 7. 为内嵌 Git 仓库安装异步通知 hook（只通知，不阻塞提交）
#    其他项目的 Agent 可改用 MCP 工具 kb_hooks_template 获取脚本后自行写入 .git/hooks
uv run kb-gateway hooks install --config config/kb_registry.yaml --kb knowledge-base-mcp --url http://127.0.0.1:8787

# 8. 查看持久化任务；失败任务用 jobs retry <job_id> 重试
uv run kb-gateway jobs list --config config/kb_registry.yaml --kb knowledge-base-mcp

# 以下 9-11 是实验性并行开发命令，不是知识库共享的必要步骤。
# 该方向暂缓演进且未经完整测试，生产环境请勿使用。

# 9. 为并行任务创建独立 worktree（默认分支 agent/<task>，目录 .worktrees/w-<task>）
uv run kb-gateway worktree add --repo . --task w-t1

# 10. 收集任务产物；默认 dry-run 检查冲突，--apply 才实际合并
uv run kb-gateway artifact collect --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1
uv run kb-gateway artifact merge --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1
uv run kb-gateway artifact merge --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1 --apply

# 11. 查看黑板条目与待仲裁冲突（写入/读取走 MCP 的 kb_blackboard_* 工具）
uv run kb-gateway blackboard list --config config/kb_registry.yaml --run-id run-1

# 仅当准备运行本地向量模型时才安装；纯线上模式不需要
uv sync --extra local-models
```

Web“模型配置”页通过弹窗新增或编辑配置。切换到本地类型后，可从 `GET /api/models/inventory` 提供的已安装/推荐清单中选择模型并自动回填 ID、维度、revision 与用途（文本/视觉/OCR），也可保存后立即启动。本地模型库推荐 `BAAI/bge-m3`（文本）、`OFA-Sys/chinese-clip-vit-base-patch16`（视觉）和 OCR 模型；OCR 仓库名随下载源切换（HuggingFace 为 `SWHL/RapidOCR`，ModelScope 为 `RapidAI/RapidOCR`），且只下载运行所需的约 15MB onnx 子集，不会拉取 torch/paddle 等 400MB+ 的全量权重。下载任一模型时会先自动安装 `local-models` 运行库，再按全局下载设置拉取模型。

下载设置（`embedding.download`）支持 `source: huggingface|modelscope`、`hf_endpoint` 镜像地址、`modelscope_endpoint` 与 `proxy` 代理，可在页面“下载设置”区块修改。HuggingFace 走真实文件进度，ModelScope 走其公开文件接口逐文件流式下载，两者都展示百分比、已下载/总大小、速度和预计剩余时间。配置 OCR 模型后，架构图与截图中的文字会被提取并进入 caption 与文本分块，参与关键词与向量检索。

模型清单会跳过中断下载留下的空快照，选择最新的完整版本；已安装模型可通过页面“打开文件夹”或 `POST /api/models/open-folder` 打开实际缓存目录，接口只接受清单中已扫描到的模型，不能打开任意路径。

`kb_search` 默认使用 `mode=hybrid`，向量与 BM25 经 RRF 融合。`vector_enabled=false` 时仍建立 SQLite 全文索引且不调用 Embedder，hybrid 自动降级为 BM25；向量补建未完成时返回 `vector_not_ready`。`kb_search` / `kb_read` 的可选 `ref` 目前只接受该库的 `index_ref`，`working:<task>` 和其他分支会明确报错。向量化默认使用 `type: builtin` 的离线哈希占位模型，仅用于冒烟，生产请配置 `online` 或 `local`。

图片检索通过 `kb_search(modalities=["image"])` 启用；`modalities=["text","image"]` 会对两路结果做 RRF 融合。文本模型切换后，旧代次不会与新模型混用，检索明确降级为 `model_generation_changed`，直至对应库完成全量重建；视觉模型切换只重建图片表。图片未配置视觉模型或本地依赖未安装时，仍可通过 caption 走 BM25，并返回 `vision_disabled` / `vision_unavailable` 等降级原因。

HTTP 服务默认启用 1 秒轮询 watcher、5 秒去抖和 15 分钟定时对账；Git 未提交修改只标记 `dirty/waiting_commit`，提交后由 hook 或对账入队。`doctor` 仍属后续增强项。

最小可用配置：

```yaml
# config/kb_registry.yaml
knowledge_bases:
  - kb_id: standards                 # 唯一的跨项目标准库（独立仓库）
    source_type: external
    repo: D:/code/kb-standards
    default_authority: contract
    default_write: read_only
    vector_enabled: true             # 每库开关；false 时仅 BM25

  - kb_id: knowledge-base-mcp        # 本项目（内嵌 knowledge/）
    source_type: embedded
    repo: D:/code/knowledge-base-mcp
    knowledge_root: knowledge
    index_mode: git-object
    index_ref: main
    default_authority: note
    default_write: proposal_only
    vector_enabled: true
    prefix_rules:
      - glob: "knowledge/spec/**"
        authority: contract         # 冻结设计 = 契约
      - glob: "knowledge/_draft/**"
        write: true                 # 草稿可直写
```

---

## 打包与分发（跨平台）

完整的安装、配置、升级与发布步骤见 [kb-gateway 安装使用与打包发布指南](knowledge/guides/kb-gateway-安装使用与打包发布指南.md)。

提供两种形态，代码与依赖完全一致：

| 形态 | 命令 | 产物 |
|---|---|---|
| wheel（首选） | `uv build` → `uv tool install dist/kb_gateway-*.whl` | 三平台通用，目标机需有 uv |
| 二进制 | `uv run --no-project python packaging/build.py` | `dist/kb-gateway-<版本>-<平台>.zip`（Windows）/ `.tar.gz`（macOS/Linux） |

- 二进制用 **PyInstaller onedir** 构建（[packaging/kb-gateway.spec](packaging/kb-gateway.spec)），必须在目标系统上构建，不能交叉编译；CI 见 [.github/workflows/release.yml](.github/workflows/release.yml)，推送 `v*` tag 触发 windows-x64 / macos-arm64 / macos-x64 / linux-x64 四平台矩阵，产物与 SHA256 一起发布到 GitHub Release。
- 同一解压目录产出两个程序：
  - **`kb-gateway`**：命令行版，保留全部子命令与 stdio 传输，供 MCP 客户端拉起；
  - **`kb-gateway-desktop`**：桌面控制台，双击打开窗口，无需命令行。
- 桌面版提供：查看服务状态与各知识库索引信息、启动/停止 MCP 服务、浏览器打开 Web 面板、启用/取消登录自启、选择或生成注册表、安装 Git hooks。关闭窗口不会停止后台服务，只有点“停止 MCP 服务”才会结束进程；Web 面板由服务提供，随服务启停。首次启动若找不到注册表，会自动在 `~/.kb-gateway/kb_registry.yaml` 生成模板，并在日志中提示补充 `knowledge_bases`。
- 注册表默认放用户目录（`~/.kb-gateway/kb_registry.yaml`）：安装目录可能只读，升级或覆盖解压也不会丢失配置。若程序目录或当前目录已存在 `config/kb_registry.yaml`，桌面版会优先复用它，但你手动选择的路径会被记住。
- 登录自启按当前用户安装：Windows 写入 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`，macOS 写入 `~/Library/LaunchAgents`，Linux 写入 `~/.config/autostart`。自启模式会打开窗口并自动启动服务。
- 冻结版不含本地向量模型：`embedding` profile 只能用 `builtin` 或 `online`；需要 `local` 请改用 wheel 安装版。
- 配置与数据都在包外：注册表走 `--config` / `KB_CONFIG`（默认 `~/.kb-gateway/kb_registry.yaml`），索引数据默认 `~/.kb-gateway/data`，桌面版 PID 与日志在 `~/.kb-gateway/desktop`。
- 体积主要来自 LanceDB 原生扩展与 pyarrow，解压后约 350–450 MB 属正常；Linux 产物要求 glibc ≥ 2.35（由构建机决定），macOS 未签名产物首次运行需 `xattr -dr com.apple.quarantine`。构建环境缺少 tkinter 时自动跳过桌面版，仅产出行命令版。

---

## 分阶段计划

| 阶段 | 范围 | 验收 |
|---|---|---|
| **P0（已实现）** | uv 项目 + registry + Markdown 分块 + LanceDB + `kb_search`/`kb_read`/`kb_list` + `kb_init_guide` | Cursor 能检索并溯源；其他项目仅凭工具即可获得完整建库清单 |
| **P1（已实现）** | SQLite BM25 + RRF + front matter 过滤 + 每库 `vector_enabled` 与明确降级 | 搜字段命中映射行；关闭向量仍可 BM25 检索且不产生向量任务 |
| **P2（已实现）** | git-object + watcher + hook + 定时对账 + SQLite 持久化队列 + Web 索引状态 | 提交后 30 秒内入队；重复事件幂等；hook 缺失可收敛；重启恢复任务 |
| **P3（已实现）** | 提案 + base_version + 审计 + Web 知识库配置与提案 diff 审查 | 并发提案后者标 stale；Web 不能批准 stale，可新增和配置知识库 |
| **P4（实验性，暂缓）** | worktree 分配 + 黑板 + 产物合并代码保留；不是当前项目重点 | 未经完整测试，不建议生产使用；完整 working-ref 路由与授权隔离未启用 |
| **P5（已实现）** | Web 线上/本地模型管理、按需 local-models、模型代次切换 + 产出归档/ADR + 图片向量（架构图 / ER 图） | 基础安装无 ML 依赖；本地模型全程可观测；切换不混维度；文本与图片可分别重建；知识流转闭环可运行 |

---

## 设计文档索引

以下文档是本仓库的知识源，也是实现依据：

| 文档 | 内容 |
|---|---|
| [knowledge/spec/01-多Agent共享知识库架构.md](knowledge/spec/01-多Agent共享知识库架构.md) | 知识共享架构、Registry、MCP 工具、持久化队列、检索降级与提案；并行调度/黑板为暂缓的目标设计 |
| [knowledge/spec/02-Branch与Worktree与内嵌知识库.md](knowledge/spec/02-Branch与Worktree与内嵌知识库.md) | 多分支/working-ref 的目标设计；当前只服务主 `index_ref`，不承诺该文档的并行语义已实现 |
| [knowledge/decisions/adr-003-向量模型与向量数据库选型.md](knowledge/decisions/adr-003-向量模型与向量数据库选型.md) | 向量与向量库原理、文本/图片模型候选对比、LanceDB 选型依据与代价、容量估算与演进路线 |
| [knowledge/guides/agent-mcp-配置.md](knowledge/guides/agent-mcp-配置.md) | kb-gateway HTTP MCP 常驻，Cursor / Trae / Codex / OpenCode / Claude Code 接入配置与排错 |
| [knowledge/guides/kb-gateway-安装使用与打包发布指南.md](knowledge/guides/kb-gateway-安装使用与打包发布指南.md) | kb-gateway 安装形态、首次配置、升级卸载、跨平台构建、GitHub Release 与 PyPI 发布边界 |
| [knowledge/guides/t3code-使用指南.md](knowledge/guides/t3code-使用指南.md) | T3 Code 定位/原理、记忆归属、安装、接入本项目知识库 MCP、调度工作流、peer link、边界与排错 |

---

## 明确不做

- 不做知识库的富文本编辑器（写文档用你的编辑器 / IDE / Obsidian）
- 不做 LLM 编排引擎（Worker 用现成 CLI Agent，本仓库只做调度与知识层）
- 不做多租户、成员管理、计费（个人 / 小团队场景不需要）
- 不做跨机分布式向量集群（单机 + 可选只读副本足够）
</content>
