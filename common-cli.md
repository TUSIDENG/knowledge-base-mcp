# 常用命令

`kb-gateway` 的常用命令清单。[README](README.md) 只保留最小启动步骤，其余命令集中在这里。

所有子命令都接受 `--config`（默认取 `KB_CONFIG`，再默认 `~/.kb-gateway/kb_registry.yaml`）。下文示例统一写 `--config config/kb_registry.yaml`；已通过 `KB_CONFIG` 指定时可直接省略。

## 安装

```bash
# 基础安装：线上向量模型或内置占位模型，不装本地机器学习依赖
uv sync

# 仅在需要运行本地向量 / 视觉 / OCR 模型时安装
uv sync --extra local-models
```

## 注册表

```bash
# 首次使用：复制模板（含本机路径，不提交 Git）
cp config/kb_registry.example.yaml config/kb_registry.yaml
# PowerShell：Copy-Item config/kb_registry.example.yaml config/kb_registry.yaml

# 生成注册表模板；--force 覆盖已有文件
uv run kb-gateway init --config config/kb_registry.yaml
```

## 注册知识库

```bash
uv run kb-gateway kb add --config config/kb_registry.yaml \
  --id demo --source-type external --repo D:/code/kb-demo --knowledge-root knowledge
```

- 与 MCP `kb_register`、Web 表单共用同一入口与校验：repo 目录必须存在，非法 `kb_id` 直接报错，输出附 `checks` 提示，repo 统一写回绝对路径。
- 新增成功即自动为该仓库安装 `post-commit` / `post-merge` 通知 hook，无需再单独执行 hook 命令。
- `kb add` 只用于新增，`kb_id` 重复直接报错（改用 Web 或 `kb_register` 做部分更新）。
- 可选参数：`--display-name`、`--index-mode`、`--index-ref`、`--authority`、`--no-vector`（关闭向量，仅 BM25）。

## 索引与状态

```bash
# 增量索引（按内容哈希跳过未变文档）；--full 忽略哈希全量重建
uv run kb-gateway reindex --config config/kb_registry.yaml --kb knowledge-base-mcp
uv run kb-gateway reindex --config config/kb_registry.yaml --all --full

# 查看知识库与索引状态；--prefixes 附带分区列表
uv run kb-gateway list --config config/kb_registry.yaml --prefixes
```

## 持久化任务

```bash
uv run kb-gateway jobs list --config config/kb_registry.yaml --kb knowledge-base-mcp
uv run kb-gateway jobs list --config config/kb_registry.yaml --scope model --status failed
uv run kb-gateway jobs list --config config/kb_registry.yaml --status failed --limit 50
uv run kb-gateway jobs retry <job_id>
```

`--status` 可选 `queued` / `running` / `retry_wait` / `succeeded` / `failed`；`--scope` 可选 `knowledge`（索引任务）或 `model`（运行库安装与模型下载），缺省为全部。模型任务的 `kb_id` 为空、`ref` 是模型配置的 `profile_id`。

## Hook

新增知识库时已自动安装。需要为已有知识库重装，或网关地址不是默认值时：

```bash
uv run kb-gateway hooks install --config config/kb_registry.yaml --kb knowledge-base-mcp --url http://127.0.0.1:8787
```

仓库不在服务所在机器（HTTP 远程客户端）时，改用 MCP 工具 `kb_hooks_template` 取回渲染好的脚本与目标路径，由 Agent 以 LF 换行写入本地 `.git/hooks`。

## 启动服务

```bash
# HTTP 服务：MCP + Web + watcher + 队列消费者，客户端连接 http://127.0.0.1:8787/mcp
uv run kb-gateway serve --config config/kb_registry.yaml --transport streamable-http --host 127.0.0.1 --port 8787

# 由客户端拉起的 stdio 模式；需要后台索引时追加 --watch
uv run kb-gateway serve --config config/kb_registry.yaml --transport stdio --watch
```

Web 入口：`/` 查看索引状态、新增/编辑知识库与审查提案；`/models` 管理线上/本地模型（下载设置、安装与下载进度、打开模型目录）。

## 实验性并行开发

并行开发方向暂缓演进、未经完整测试，不是知识库共享的必要步骤，生产环境请勿使用。

```bash
# 为并行任务创建独立 worktree（默认分支 agent/<task>，目录 .worktrees/w-<task>）
uv run kb-gateway worktree add --repo . --task w-t1
uv run kb-gateway worktree list --repo .
uv run kb-gateway worktree remove --repo . --task w-t1

# 收集任务产物；默认 dry-run 检查冲突，--apply 才实际合并
uv run kb-gateway artifact collect --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1
uv run kb-gateway artifact merge --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1
uv run kb-gateway artifact merge --config config/kb_registry.yaml --repo . --task w-t1 --run-id run-1 --apply

# 查看黑板条目与待仲裁冲突（写入/读取走 MCP 的 kb_blackboard_* 工具）
uv run kb-gateway blackboard list --config config/kb_registry.yaml --run-id run-1
```
