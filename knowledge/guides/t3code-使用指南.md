---
title: T3 Code 使用指南（调度控制面）
doc_type: guide
status: active
domain: [kb-gateway, orchestration]
systems: [t3-code, codex, claude-code, opencode]
owner: david
version: 1.0
---

# T3 Code 使用指南

本文说明 T3 Code（`pingdotgg/t3code`）是什么、怎么装、怎么接入本项目的知识库 MCP，以及配合调度 Agent 干活的典型流程。T3 Code 在架构里是**可选的外层控制面**（见《多 Agent 共享知识库架构》5.5），默认不依赖；不用它，模式一/模式二照样跑。

> 适用读者：想用桌面/网页/手机统一管理 Codex、Claude Code、OpenCode 等 Agent，并让它们都能查本项目知识库的人。
> 免责声明：T3 Code 迭代很快，安装入口与界面措辞以 [官方站](https://t3.codes) 与 [仓库 README](https://github.com/pingdotgg/t3code) 为准；本文记录的是 2026-11 的主流用法。

---

## 0. 一句话定位

T3 Code 是**开源的 Agent 控制面**：自己不带模型、不写代码，在你机器上跑一个 server 接管已登录的 Agent CLI，再用桌面 / 网页 / iOS / Android 客户端去管理它们。它解决的是"在场方式"问题——多端看进度、批权限、回滚、远程控制，而不是"哪个 Agent 更强"。

- 仓库：<https://github.com/pingdotgg/t3code>（MIT，TypeScript）
- 官网 / 下载：<https://t3.codes>

---

## 1. 必须先搞清的三个概念

### 1.1 执行留在拥有工作区的机器

服务端跑在哪台机器，provider 进程、终端、Git、项目文件就属于哪台机器。网页/手机客户端只是遥控器，**不能用客户端自己的文件系统、凭据或机器状态替代服务端环境**。所以：

- 桌面端：自带服务端，笔记本上不用额外装东西。
- 网页端 / 手机端：连到你跑服务端的那台机器（局域网直连 / Tailscale / SSH / T3 Connect 隧道）。

### 1.2 记忆分两层，别混淆

| 记忆类型 | 归属 | 内容 |
|---|---|---|
| 会话级记忆 | **T3 Code** | 线程/会话历史、checkpoint、diff、恢复状态 → 存在 T3 自己的 SQLite + 事件日志 |
| 模型级上下文与长期记忆 | **各 Provider** | 对话上下文、`.claude`、各自的 memory 功能、工具调用产生的状态 |

T3 记录"线程跑到哪一轮、能不能回滚"，但不替 Codex/Claude 维护模型语义记忆。**换 provider，模型上下文换一套；T3 那层会话记录可以跨 provider 存在。**

### 1.3 它不替代调度逻辑

任务拆解和 subagent 派发仍由 OpenCode / Claude Code 等原生完成，T3 只是把它们的 CLI 管起来。所以本项目的"薄层编排"（worktree / 黑板 / 合并）职责不变，T3 只是在外层多了一层多端与持久化。

---

## 2. 安装

### 2.1 桌面端（最简单，推荐起步）

1. 到 <https://t3.codes/download> 下载桌面客户端（Windows / macOS / Linux）。
2. 桌面端自带服务端，安装后直接启动即可，**不需要单独起 server**。
3. 首次启动按向导选择本地环境（本机即执行环境）。

### 2.2 网页端 / 手机端（远程控制）

- 网页端：在跑服务端的机器上由 `t3` 命令提供 `localhost` 前端；远程访问需配路由（见 7）。
- 手机端：App Store / Google Play 搜 "T3 Code"。手机通过局域网或 T3 Connect 隧道连回你的机器。

> 仓库较大（checkout 近 700MB），**不建议从源码构建起步**；直接用官方发布的客户端。要自托管 / fork 再走源码路线。

---

## 3. 准备 Provider（必须自备）

T3 不带 agent，必须先装好并登录至少一个 CLI Agent，否则 T3 里没有可用 agent：

```powershell
# 任选其一或多个，以各自官方文档为准
codex login            # OpenAI Codex CLI
claude auth login      # Claude Code
# opencode 首次运行会引导配置模型 / API Key
```

登录完成后，在 T3 的环境设置里添加该 provider，T3 通过适配器（JSON-RPC over stdio）驱动它的原生 CLI——agent 行为和在终端里完全一致。

支持的 provider（以官方为准）：Claude Code、Codex、OpenCode、Cursor、Grok、Antigravity，以及兼容 ACP 的其他 harness。

---

## 4. 接入本项目知识库

本项目的 `kb-gateway` 是一个 MCP server，T3 不插手 MCP 链路——**provider 自己连 MCP、调 `kb_search`**。接入分两种方式。

### 4.1 方式 A：provider 各自配置 MCP（主路径，推荐）

和你把知识库配给 Cursor / Trae 完全一样：先在独立 PowerShell 窗口常驻启动 HTTP MCP 服务，再在每个 provider 的 MCP 配置里指向它。

**启动 MCP 服务（HTTP 单实例，多 worker 必须用这个）：**

```powershell
# 保持窗口运行；关闭即停止
D:\code\knowledge-base-mcp\.venv\Scripts\python.exe -m kb_gateway.cli serve `
  --config D:\code\knowledge-base-mcp\config\kb_registry.yaml `
  --transport streamable-http --host 127.0.0.1 --port 8787
```

各 provider 的配置写法见 [agent-mcp-配置.md](./agent-mcp-配置.md)（Codex / Claude Code / OpenCode / Cursor / Trae 全覆盖）。要点：

- **多 Worker 并发必须用 HTTP 单实例**，不能用 stdio（否则每个 worker 各起一个网关进程，索引写入竞争）。
- 每个 worker 用不同的 `X-Agent-Id`（或环境变量 `KB_AGENT_ID`）区分来源。
- T3 启动 provider 时，provider 会读到它自己的 MCP 配置，`kb_search` 工具随之可用——这一步和 T3 无关。

### 4.2 方式 B：把知识库 MCP 挂到 T3 环境级别（进阶）

T3 自身也能管理 MCP server（`t3-mcp`，设置 → Sharing & access / MCP），可以把一个 MCP server 注册到环境级别，让该环境下所有 provider 共享同一个知识库入口，而不必在每个 provider 里重复配置。

大致步骤（以官方界面为准）：

1. 确保 `kb-gateway` 已以 HTTP 模式常驻（见 4.1）。
2. 在 T3 设置里添加 MCP server，填入 `http://127.0.0.1:8787/mcp` 及访问凭据。
3. T3 以 MCP 客户端身份接入后，各 provider 可通过 T3 暴露的 `/mcp` 调用知识库工具。

> 方式 B 适合"一台机器跑多种 provider，不想逐个配 MCP"的场景；方式 A 更直接、排错更简单。二选一即可，不要同时配导致重复工具。

### 4.3 验证

在 T3 里用任一 provider 开一个线程，输入：

```
用 kb_search 查一下 kb_id=standards、prefixes=["cross-system/"] 里关于订单号映射的内容
```

能返回命中块即说明接入成功；若工具不可用，先确认 provider 自身的 MCP 配置是否加载（`codex mcp list` 等），再看 MCP 服务窗口是否报错。

---

## 5. 典型使用流程

1. **启动**：打开桌面端（或确保 server 在目标机器运行）。
2. **配对客户端**（手机/网页）：扫码或输配对码连接到本机环境；先探测环境再发凭据，别把 token 发给陌生地址。
3. **开线程**：新建线程 → 选 provider（Codex / Claude / OpenCode）→ 选工作区（项目仓库）。
4. **权限档位**（四档，按 provider 能力映射）：
   - Supervised：命令和改文件都要批
   - Auto-accept edits：自动批文件改动
   - Auto：用 provider 自己的自动审查
   - Full access：不问（**新线程默认此档，自托管请先去设置收紧**）
5. **干活 + 审批**：Agent 跑任务，你在任何一端审批权限请求、看流式输出；卡住的一轮可以在客户端掐掉。
6. **Checkpoint / 回滚**：T3 用隐藏 Git ref 存工作区快照（不污染你的分支），可按需生成 diff 并回滚；回滚会同时协调工作区与 provider 对话。
7. **合并回流**：审查各 worktree 的 diff → 合并到主分支 → 知识库正文走提案（`kb_write_candidate`），索引队列自动回流。

---

## 6. 与本项目配合的调度工作流（示例）

目标：让 T3 里的调度 Agent 并发拆解一个需求，多个子代理各自查知识库、在独立 worktree 产出。

1. 在 T3 开一个线程，选具备 subagent 能力的 provider（OpenCode 或 Claude Code）作为调度器。
2. 把本项目的 `AGENTS.md` / 任务规则喂给调度器，声明每个任务的 `(kb_id, prefixes)` 授权。
3. 调度器原生派发子代理；**每个子代理绑定一个 `kb-gateway worktree add` 建出的独立 worktree**（文件系统隔离）。
4. 子代理通过 `kb_search` 检索知识库（HTTP 单实例，各 worker 用不同 `KB_AGENT_ID`），通过黑板共享数据契约。
5. 你在 T3 任意一端盯进度、批权限；完成后调度器汇总 diff，走提案回流知识库。

> 这套流程里，T3 提供"多端可见 + 会话不丢 + 远程审批"，本项目提供"知识库检索 + worktree 隔离 + 黑板 + 提案回流"，两层正交。

---

## 7. 跨环境 / 跨机（Peer Link，可选）

T3 的 peer link 允许 A 环境的 agent 以外部 MCP 客户端身份访问 B 环境的 `/mcp`：可以把知识库 MCP 挂在一台机器上，让另一台机器（或手机触发的远程环境）里的 agent 通过配对链接调用。

- 配对在 B 环境的 Settings → Sharing & access 完成，生成配对码；A 环境凭码登录 `/mcp`。
- 模式只收窄不放大（plan 模式不能借 full-access 链接越权）。
- 适合"知识库集中托管，开发机分散"的多机场景；单机不需要。

---

## 8. 注意事项与边界

| 项 | 说明 |
|---|---|
| 不是沙箱 | agent 仍以你的用户身份运行，能读密钥、动仓库；权限档位只是加闸，不是进程隔离 |
| 必须自备 provider | 没登录任何 CLI，T3 里没有 agent 可用 |
| 新线程默认 Full access | 自托管能改你仓库的工具，建议先在设置/项目里改成 Supervised 或 Auto-accept edits |
| 会话 ≠ 模型记忆 | 清 T3 会话不影响 provider 自己的长期记忆；反之亦然 |
| 项目很早期 | 官方 README 自述"极早期，预期有 bug"，大功能迭代快，遇到异常先查 issue |
| checkpoint 不污染分支 | 用隐藏 Git ref，但回滚要 provider 支持回滚自己的对话，否则会在动文件系统前拒绝 |
| 远程要自己配 | 直连 / Tailscale / SSH / T3 Connect 四条路，别把端口直接暴露公网 |

---

## 9. 排错速查

| 现象 | 排查方向 |
|---|---|
| T3 里没有可用 agent | 先在终端确认 `codex login` / `claude auth login` 成功，再回 T3 环境设置添加 provider |
| `kb_search` 工具不出现 | provider 自身 MCP 配置未加载：检查 `codex mcp list` / provider 的 mcp.json；确认 MCP 服务窗口在运行 |
| 多 worker 检索结果互相串 / 重复索引 | 误用了 stdio 模式；改用 HTTP 单实例，并给每个 worker 不同 `KB_AGENT_ID` |
| 手机连不上本机 | 路由是否可达（同局域网 / Tailscale / T3 Connect）；先探测到环境再发凭据；注意家用 IP 易主 |
| 线程重启后状态丢了 | T3 会话持久化在服务端本机的 SQLite；确认连的是同一个环境（环境 ID 不变，路由可换） |
| 回滚失败 / 被拒 | 该 provider 不支持回滚自己的对话，T3 会在动文件系统前拒绝；换支持的 provider 或手动 `git` 回退 |

---

## 10. 参考

- 官网 / 下载：<https://t3.codes>
- 仓库：<https://github.com/pingdotgg/t3code>
- 本项目 MCP 接入配置：[agent-mcp-配置.md](./agent-mcp-配置.md)
- 架构定位：《多 Agent 共享知识库架构》5.5 调度控制面
