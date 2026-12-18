"""向量表维护服务：索引收尾只负责排队，真正的 optimize 交给后台任务执行。"""

from __future__ import annotations

from typing import Any

from ..config import KnowledgeBase, RegistryContext
from ..storage.jobs import MAINTENANCE_JOB_TYPE, AutomationStore
from ..storage.vector import optimize_tables

__all__ = ["MAINTENANCE_JOB_TYPE", "optimize_vectors", "schedule_maintenance"]


def schedule_maintenance(ctx: RegistryContext, kb: KnowledgeBase) -> dict[str, Any] | None:
    """把本轮索引后的向量表维护排入持久化任务队列。

    索引主流程不直接执行 optimize：compaction 与旧版本清理耗时不可控，放到后台
    worker 里执行可以避免阻塞索引、也避免与查询线程争抢同一张表。``maintenance.optimize``
    关闭时返回 None，调用方据此跳过入队。

    Args:
        ctx: 注册表上下文，提供 storage 与 maintenance 配置。
        kb: 本轮完成写入的知识库。

    Returns:
        新任务或去重命中的任务；未启用维护时返回 None。
    """
    if not ctx.registry.maintenance.optimize:
        return None
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    return store.enqueue_maintenance(kb.kb_id, kb.index_ref, source="index")


def optimize_vectors(
    ctx: RegistryContext,
    kb: KnowledgeBase,
    retention_days: int | None = None,
) -> dict[str, Any]:
    """同步对知识库的文本与图片向量表执行 optimize。

    Args:
        ctx: 注册表上下文。
        kb: 目标知识库。
        retention_days: 覆盖注册表保留期；None 表示沿用 ``maintenance.retention_days``。

    Returns:
        可直接写入任务报告的结构，包含知识库、保留期与各表执行结果。

    Raises:
        ValueError: 保留天数为负或 storage 未配置。
    """
    ctx.registry.require_storage()
    days = ctx.registry.maintenance.retention_days if retention_days is None else retention_days
    if days < 0:
        raise ValueError("retention_days 不能为负")
    tables = optimize_tables(ctx.registry.storage.lancedb_path, kb.kb_id, days)
    failed = {
        label: info["error"] for label, info in tables.items() if info["status"] == "error"
    }
    if failed:
        # 单表失败仍尝试另一张表，随后统一抛出，让任务进入重试状态而不是静默成功。
        detail = "；".join(f"{label} 表维护失败：{message}" for label, message in failed.items())
        raise RuntimeError(detail)
    return {
        "kb_id": kb.kb_id,
        "retention_days": days,
        "tables": tables,
    }
