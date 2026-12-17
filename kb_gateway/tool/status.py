"""kb_list / kb_stat：合并注册表、索引状态与持久化队列的可读状态。"""

from __future__ import annotations

from pathlib import Path

from ..config import KnowledgeBase, RegistryContext
from ..storage.jobs import AutomationStore
from ..storage.state import StateStore


def _maybe_state(ctx: RegistryContext) -> StateStore | None:
    path = Path(ctx.registry.storage.sqlite_path)
    if not ctx.registry.storage.sqlite_path or not path.exists():
        return None
    return StateStore(str(path))


def _maybe_automation(ctx: RegistryContext) -> AutomationStore | None:
    """仅在 SQLite 已存在时读取自动化状态，避免只读工具初始化新库。

    Args:
        ctx: 注册表上下文。

    Returns:
        自动化存储门面；没有索引数据库时返回 None。
    """
    path = Path(ctx.registry.storage.sqlite_path)
    if not ctx.registry.storage.sqlite_path or not path.exists():
        return None
    return AutomationStore(path)


def _automation_fields(store: AutomationStore | None, kb: KnowledgeBase, fallback_rev: str | None) -> dict:
    """合并自动化状态与 P0 索引状态，兼容尚未运行 watcher 的知识库。

    Args:
        store: 可选自动化存储。
        kb: 知识库配置。
        fallback_rev: P0 `kb_state` 中已有的 indexed_rev。

    Returns:
        版本、dirty、队列计数与最后错误的统一字段。
    """
    empty_queue = {status: 0 for status in ("queued", "running", "retry_wait", "succeeded", "failed")}
    status = store.kb_status(kb.kb_id, kb.index_ref) if store else None
    return {
        "observed_rev": status["observed_rev"] if status else None,
        "indexed_rev": (status["indexed_rev"] or fallback_rev) if status else fallback_rev,
        "dirty": status["dirty"] if status else False,
        "waiting_commit": status["waiting_commit"] if status else False,
        "dirty_paths": status["dirty_paths"] if status else [],
        "queue": status["queue"] if status else empty_queue,
        "active_jobs": status["active_jobs"] if status else 0,
        "last_error": status["last_error"] if status else None,
        "last_reconciled_at": status["last_reconciled_at"] if status else None,
    }


def _status_value(row, automation: dict) -> str:
    """根据持久化索引、队列和 dirty 状态生成可读阶段。

    Args:
        row: P0 的 kb_state 行或 None。
        automation: `_automation_fields` 返回的状态。

    Returns:
        ready、not_indexed、indexing、failed 或 waiting_commit。
    """
    if automation["active_jobs"]:
        return "indexing"
    if automation["last_error"] and automation["queue"]["failed"]:
        return "failed"
    if automation["dirty"]:
        return "waiting_commit"
    return "ready" if row else "not_indexed"


def kb_list(ctx: RegistryContext, include_prefixes: bool = False) -> dict:
    """列出知识库并合并索引版本、dirty 和持久化队列状态。

    Args:
        ctx: 注册表上下文。
        include_prefixes: 是否附带已索引分区列表。

    Returns:
        知识库列表与 embedding 配置状态。
    """
    state = _maybe_state(ctx)
    automation = _maybe_automation(ctx)
    items: list[dict] = []
    try:
        for kb in ctx.registry.knowledge_bases:
            row = state.kb_state(kb.kb_id) if state else None
            automated = _automation_fields(automation, kb, row["indexed_rev"] if row else None)
            item = {
                "kb_id": kb.kb_id,
                "display_name": kb.display_name or kb.kb_id,
                "source_type": kb.source_type,
                "repo": str(ctx.repo_path(kb)),
                "knowledge_root": kb.knowledge_root,
                "index_mode": kb.index_mode,
                "index_ref": kb.index_ref,
                "serve_refs": kb.serve_refs,
                "vector_enabled": kb.vector_enabled,
                "effective_mode": "hybrid" if kb.vector_enabled else "bm25",
                "default_authority": kb.default_authority,
                "default_write": kb.default_write,
                "doc_count": row["doc_count"] if row else 0,
                "chunk_count": row["chunk_count"] if row else 0,
                "vector_dim": row["vector_dim"] if row else None,
                "model_generation": row["model_generation"] if row else None,
                "vision_generation": row["vision_generation"] if row else None,
                "image_dim": row["image_dim"] if row else None,
                "image_count": row["image_count"] if row else 0,
                "last_indexed": row["last_indexed"] if row else None,
                **automated,
                "status": _status_value(row, automated),
            }
            if include_prefixes:
                item["prefixes"] = state.partitions(kb.kb_id) if state else []
            if not kb.vector_enabled:
                item["degraded_reason"] = "vector_disabled"
            items.append(item)
    finally:
        if state:
            state.close()
    return {
        "knowledge_bases": items,
        "active_embedding_profile": ctx.registry.embedding.active_profile
        or (ctx.registry.embedding.profiles[0].profile_id if ctx.registry.embedding.profiles else None),
        "embedding_ready": bool(ctx.registry.embedding.profiles),
    }


def _within_prefixes(path: str, kb: KnowledgeBase, prefixes: list[str]) -> bool:
    """判断索引文档路径是否位于 kb_stat 请求的前缀内。

    Args:
        path: 仓库相对文档路径。
        kb: 知识库配置。
        prefixes: 知识目录内前缀。

    Returns:
        空前缀或任一前缀命中时为真。
    """
    root = kb.knowledge_root.strip("./")
    rel = path[len(root) + 1:] if root and path.startswith(root + "/") else path
    for prefix in prefixes:
        cleaned = prefix.strip().strip("/")
        if root and cleaned.startswith(root + "/"):
            cleaned = cleaned[len(root) + 1:]
        if cleaned in {"", ".", root} or rel == cleaned or rel.startswith(cleaned + "/"):
            return True
    return False


def kb_stat(ctx: RegistryContext, kb_id: str, prefixes: list[str] | None = None) -> dict:
    """返回单库文档统计、版本、dirty、队列计数和最后错误。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        prefixes: 可选目录前缀；提供时文档和分块计数只统计这些范围。

    Returns:
        单个知识库的可读索引状态。
    """
    kb = ctx.kb(kb_id)
    state = _maybe_state(ctx)
    automation_store = _maybe_automation(ctx)
    try:
        row = state.kb_state(kb_id) if state else None
        doc_count = row["doc_count"] if row else 0
        chunk_count = row["chunk_count"] if row else 0
        if prefixes is not None and state:
            docs = [doc for path, doc in state.docs(kb_id).items() if _within_prefixes(path, kb, prefixes)]
            doc_count = len(docs)
            chunk_count = sum(doc["chunk_count"] for doc in docs)
        automated = _automation_fields(automation_store, kb, row["indexed_rev"] if row else None)
        return {
            "kb_id": kb_id,
            "index_mode": kb.index_mode,
            "index_ref": kb.index_ref,
            "vector_enabled": kb.vector_enabled,
            "effective_mode": "hybrid" if kb.vector_enabled else "bm25",
            "doc_count": doc_count,
            "chunk_count": chunk_count,
            "vector_dim": row["vector_dim"] if row else None,
            "model_generation": row["model_generation"] if row else None,
            "vision_generation": row["vision_generation"] if row else None,
            "image_dim": row["image_dim"] if row else None,
            "image_count": row["image_count"] if row else 0,
            "last_indexed": row["last_indexed"] if row else None,
            **automated,
            "status": _status_value(row, automated),
            "prefixes": prefixes,
        }
    finally:
        if state:
            state.close()
