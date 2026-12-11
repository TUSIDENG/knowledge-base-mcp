"""黑板工具层：为 MCP 与 CLI 提供读写、租约和冲突仲裁入口。"""

from __future__ import annotations

import os
from typing import Any

from ..config import RegistryContext
from ..storage.blackboard import BlackboardStore


def _store(ctx: RegistryContext) -> BlackboardStore:
    """按注册表存储配置创建黑板存储。

    Args:
        ctx: 注册表上下文。

    Returns:
        指向元数据 SQLite 的黑板存储实例。

    Raises:
        ValueError: 注册表未配置 storage。
    """
    ctx.registry.require_storage()
    return BlackboardStore(ctx.registry.storage.sqlite_path)


def _agent(agent_id: str | None) -> str:
    """解析调用方 Agent 标识。

    Args:
        agent_id: 显式传入的 Agent ID；为 None 时读取 ``KB_AGENT_ID``。

    Returns:
        非空的 Agent 标识，缺省为 ``unknown``。
    """
    return agent_id or os.environ.get("KB_AGENT_ID") or "unknown"


def kb_blackboard_write(
    ctx: RegistryContext,
    run_id: str,
    key: str,
    content: str,
    content_type: str = "markdown",
    read_scope: str = "run",
    expected_version: int | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """写入黑板的新版本；基于过期版本写入时自动登记冲突。

    Args:
        ctx: 注册表上下文。
        run_id: 调度会话标识。
        key: 逻辑键，例如 ``schema.oms_order``。
        content: 正文。
        content_type: Markdown / JSON / SQL / diff / text。
        read_scope: run（本次调度）或 global（跨调度）。
        expected_version: 调用方基于的版本号；不一致时进入冲突仲裁。
        agent_id: 写入者；缺省取 ``KB_AGENT_ID``。
        task_id: 来源任务 ID。

    Returns:
        包含 entry、conflict_id 与 latest_version 的字典。
    """
    return _store(ctx).write(
        run_id,
        key,
        content,
        writer_agent=_agent(agent_id),
        writer_task=task_id or "unknown",
        content_type=content_type,
        read_scope=read_scope,
        expected_version=expected_version,
    )


def kb_blackboard_read(
    ctx: RegistryContext,
    run_id: str,
    key: str,
    version: int | None = None,
    agent_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """读取黑板条目，并记录读取版本用于过期检测。

    Args:
        ctx: 注册表上下文。
        run_id: 调度会话标识。
        key: 逻辑键。
        version: 指定版本；为 None 时读取最新版本。
        agent_id: 读取者；缺省取 ``KB_AGENT_ID``。
        task_id: 读取者任务 ID。

    Returns:
        条目内容，附带 latest_version 与 outdated 标记。
    """
    return _store(ctx).read(
        run_id,
        key,
        agent_id=_agent(agent_id),
        task_id=task_id or "unknown",
        version=version,
    )


def kb_blackboard_lease(
    ctx: RegistryContext,
    run_id: str,
    key: str,
    ttl_seconds: int = 300,
    release: bool = False,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """获取、续期或释放写入租约，避免同一 key 被并发写。

    Args:
        ctx: 注册表上下文。
        run_id: 调度会话标识。
        key: 逻辑键。
        ttl_seconds: 租约有效期，超时后自动失效。
        release: 为真时释放租约，否则获取或续期。
        agent_id: 租用者；缺省取 ``KB_AGENT_ID``。

    Returns:
        租约信息或释放结果。
    """
    store = _store(ctx)
    holder = _agent(agent_id)
    if release:
        return store.release_lease(run_id, key, holder)
    return store.acquire_lease(run_id, key, holder, ttl_seconds=ttl_seconds)


def kb_blackboard_inspect(
    ctx: RegistryContext,
    run_id: str | None = None,
    key: str | None = None,
    limit: int = 50,
    resolve_conflict_id: int | None = None,
    resolution: str | None = None,
    decided_by: str | None = None,
    chosen_version: int | None = None,
) -> dict[str, Any]:
    """查看黑板条目与冲突；传入冲突 ID 时登记仲裁结果。

    Args:
        ctx: 注册表上下文。
        run_id: 调度会话标识；为 None 时跨会话查询。
        key: 只查看指定逻辑键。
        limit: 条目与冲突的最大返回条数。
        resolve_conflict_id: 要仲裁的冲突 ID。
        resolution: auto_merged / human_decided / rolled_back。
        decided_by: 仲裁者标识。
        chosen_version: 仲裁后保留的版本号。

    Returns:
        包含 entries、conflicts 与可选 resolved 的字典。

    Raises:
        ValueError: 仲裁参数不完整。
    """
    store = _store(ctx)
    resolved = None
    if resolve_conflict_id is not None:
        if not resolution or not decided_by:
            raise ValueError("仲裁冲突必须同时提供 resolution 与 decided_by")
        resolved = store.resolve_conflict(
            resolve_conflict_id,
            resolution,
            decided_by,
            chosen_version=chosen_version,
        )
    return {
        "entries": store.list_entries(run_id=run_id, key=key, limit=limit),
        "conflicts": store.list_conflicts(run_id=run_id, limit=limit),
        "resolved": resolved,
    }
