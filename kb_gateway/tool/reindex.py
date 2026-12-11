"""kb_reindex：手动重建请求统一进入持久化队列。"""

from __future__ import annotations

from ..config import RegistryContext
from ..services.automation import enqueue_reindex


def kb_reindex(
    ctx: RegistryContext,
    kb_id: str,
    ref: str | None = None,
    full: bool = False,
) -> dict:
    """把 MCP 手动重建请求写入持久化队列而不阻塞调用方。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        ref: 目标 ref；当前只允许 ``kb.index_ref``，``serve_refs`` 不改变该限制。
        full: 是否全量重建。

    Returns:
        包含 job_id、status 与去重信息的任务。
    """
    return enqueue_reindex(ctx, kb_id, ref=ref, full=full, source="mcp")
