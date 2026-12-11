"""P4 编排薄层：worktree 生命周期、黑板与产物合并。

调度 Agent 仍使用 OpenCode / Claude Code 原生子代理能力；本包只提供
跨子代理共享与隔离所需的最小能力，不实现 planner 或 DAG 引擎。
"""

from . import artifacts, merger, worktree

__all__ = ["artifacts", "merger", "worktree"]
