"""向量与 BM25 混合检索：前置过滤、RRF 融合、权威加权与降级。"""

from __future__ import annotations

import math
import re

import httpx

from .bm25 import bm25_search
from .embedder import Embedder, build_embedder
from .registry import KnowledgeBase, RegistryContext
from .store import StateStore, VectorStore

_ALLOWED = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff./\-]*$")
_CACHE: dict[str, Embedder] = {}

AUTHORITY_WEIGHT = {"contract": 1.15, "frozen": 1.10, "note": 1.0, "draft": 0.9}


def embedder_for(ctx: RegistryContext) -> tuple[Embedder, int]:
    """按当前模型代次获取缓存 Embedder，避免每次向量检索重复加载模型。"""
    profile = ctx.registry.embedding.active()
    key = f"{profile.profile_id}:{profile.type}:{profile.model}:{profile.revision}:{profile.dim}"
    if key not in _CACHE:
        _CACHE[key] = build_embedder(profile, ctx.registry.storage.model_cache_path)
    return _CACHE[key], profile.dim


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _normalize_prefixes(prefixes: list[str], knowledge_root: str) -> list[str]:
    root = knowledge_root.strip("./")
    cleaned: list[str] = []
    for prefix in prefixes:
        value = prefix.strip().strip("/")
        if value.startswith("./"):
            value = value[2:]
        if root and value == root:
            value = ""
        elif root and value.startswith(root + "/"):
            value = value[len(root) + 1:]
        if value in {"", "."}:
            continue
        if not _ALLOWED.match(value):
            raise ValueError(f"非法前缀：{prefix}")
        cleaned.append(value)
    return cleaned


def build_where(filters: dict | None, prefixes: list[str]) -> str | None:
    """构造 LanceDB 前置过滤表达式，并与 SQLite 候选过滤保持一致。"""
    clauses: list[str] = []
    filters = filters or {}

    statuses = filters.get("status")
    if statuses:
        values = ", ".join(_quote(str(item)) for item in _as_list(statuses))
        clauses.append(f"status IN ({values})")
    else:
        clauses.append("status != 'deprecated'")

    for key in ("doc_type", "authority", "effective_from"):
        value = filters.get(key)
        if value:
            clauses.append(f"{key} = {_quote(str(value))}")

    for key in ("domain", "systems"):
        value = filters.get(key)
        if value:
            if not _ALLOWED.match(str(value)):
                raise ValueError(f"非法过滤值：{value}")
            clauses.append(f"{key} LIKE {_quote(f'%{value}%')}")

    if prefixes:
        likes = [f"rel_path LIKE {_quote(prefix + '/%')}" for prefix in prefixes]
        equals = [f"rel_path = {_quote(prefix)}" for prefix in prefixes]
        clauses.append("(" + " OR ".join([*equals, *likes]) + ")")

    return " AND ".join(clauses) if clauses else None


def _as_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _snippet(content: str, limit: int = 200) -> str:
    flat = " ".join(content.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _weight(row: dict) -> float:
    weight = AUTHORITY_WEIGHT.get(row.get("authority", "note"), 1.0)
    if row.get("status") == "frozen" and row.get("authority") != "frozen":
        weight *= 1.10
    return weight


def _result(row: dict, score: float, matched_by: list[str]) -> dict:
    """把 LanceDB 或 SQLite 分块统一整形成兼容的溯源结果。"""
    finite_score = float(score) if math.isfinite(float(score)) else 0.0
    return {
        "kb_id": row["kb_id"],
        "doc_id": row["doc_id"],
        "path": row["path"],
        "partition": row["partition"],
        "heading": row["heading_path"],
        "content": row["content"],
        "snippet": _snippet(row["content"]),
        "score": round(finite_score, 4),
        "authority": row["authority"],
        "status": row["status"],
        "git_ref": row["git_ref"],
        "chunk_index": row["chunk_index"],
        "matched_by": matched_by,
    }


def _sorted_results(rows: list[tuple[dict, float, list[str]]], top_k: int) -> list[dict]:
    ordered = sorted(
        rows,
        key=lambda item: (
            -(float(item[1]) if math.isfinite(float(item[1])) else 0.0),
            item[0]["path"],
            item[0]["chunk_index"],
        ),
    )
    return [_result(row, score, matched_by) for row, score, matched_by in ordered[:top_k]]


def _vector_recall(
    ctx: RegistryContext, kb: KnowledgeBase, query: str, where: str | None, limit: int
) -> list[dict]:
    """执行向量召回，调用方决定运行时故障是否需要降级。"""
    embedder, dim = embedder_for(ctx)
    vector = embedder.embed([query])[0]
    store = VectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, dim)
    return store.search(vector, where, limit)


def _bm25_recall(
    state: StateStore, kb_id: str, query: str, prefixes: list[str], filters: dict | None, limit: int
) -> list[tuple[dict, float]]:
    """从已前置过滤的 SQLite 候选分块执行全文召回，不调用向量模型。"""
    candidates = state.query_chunks(kb_id, filters, prefixes)
    return bm25_search(candidates, query, limit)


def _bm25_results(ranked: list[tuple[dict, float]], top_k: int) -> list[dict]:
    return _sorted_results([(row, score * _weight(row), ["bm25"]) for row, score in ranked], top_k)


def _vector_results(rows: list[dict], top_k: int) -> list[dict]:
    weighted: list[tuple[dict, float, list[str]]] = []
    for row in rows:
        distance = float(row.get("_distance", 1.0))
        similarity = max(0.0, 1.0 - distance / 2.0)
        score = min(1.0, similarity * _weight(row))
        weighted.append((row, score, ["vector"]))
    return _sorted_results(weighted, top_k)


def _hybrid_results(
    vector_rows: list[dict], bm25_rows: list[tuple[dict, float]], top_k: int
) -> list[dict]:
    """按名次倒数融合两路召回，同一分块保留全部 matched_by 来源。"""
    fused: dict[tuple[str, int], dict] = {}
    for source, rows in (("vector", vector_rows), ("bm25", [row for row, _ in bm25_rows])):
        for rank, row in enumerate(rows, start=1):
            key = (row["doc_id"], int(row["chunk_index"]))
            entry = fused.setdefault(key, {"row": row, "score": 0.0, "matched_by": []})
            entry["score"] += 1.0 / (60.0 + rank)
            entry["matched_by"].append(source)
    return _sorted_results(
        [
            (entry["row"], entry["score"] * _weight(entry["row"]), entry["matched_by"])
            for entry in fused.values()
        ],
        top_k,
    )


def search(
    ctx: RegistryContext,
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
) -> dict:
    """检索知识库分块，支持向量、全文及 RRF 混合模式。

    Args:
        ctx: 注册表上下文。
        kb_id: 已注册且已索引的知识库标识。
        query: 非空自然语言或精确字段名查询。
        prefixes: knowledge_root 相对目录前缀，召回前生效。
        filters: doc_type、status、domain、systems、authority、effective_from 过滤条件。
        top_k: 最终返回数量，范围为 1 到 50。
        mode: hybrid、vector 或 bm25；关闭向量时 hybrid 自动降级为全文。

    Returns:
        包含 results、effective_mode 和 degraded_reason 的兼容响应。

    Raises:
        ValueError: 查询、top_k、mode、前缀或过滤值非法，或知识库尚未索引。
    """
    if mode not in {"hybrid", "vector", "bm25"}:
        raise ValueError("mode 只能是 hybrid、vector 或 bm25")
    kb = ctx.kb(kb_id)
    if not query.strip():
        raise ValueError("query 不能为空")
    if not 1 <= top_k <= 50:
        raise ValueError("top_k 必须在 1~50 之间")

    normalized_prefixes = _normalize_prefixes(prefixes or [], kb.knowledge_root)
    where = build_where(filters, normalized_prefixes)
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        if state.kb_state(kb_id) is None:
            raise ValueError(f"知识库 {kb_id} 尚未索引，请先执行 kb-gateway reindex")
        known = state.partitions(kb_id)
        for prefix in normalized_prefixes:
            top = prefix.split("/", 1)[0]
            if known and top not in known:
                raise ValueError(f"前缀 {prefix} 不在已索引分区中（可用：{', '.join(known)}）")

        if not kb.vector_enabled and mode == "vector":
            return {"results": [], "effective_mode": "vector", "degraded_reason": "vector_disabled"}

        bm25_rows = (
            _bm25_recall(state, kb_id, query, normalized_prefixes, filters, top_k * 3)
            if mode in {"hybrid", "bm25"}
            else []
        )
        if mode == "bm25":
            return {"results": _bm25_results(bm25_rows, top_k), "effective_mode": "bm25", "degraded_reason": None}
        if not kb.vector_enabled:
            return {
                "results": _bm25_results(bm25_rows, top_k),
                "effective_mode": "bm25",
                "degraded_reason": "vector_disabled",
            }

        documents = state.docs(kb_id)
        if not all(row["vector_ready"] for row in documents.values()):
            if mode == "vector":
                return {"results": [], "effective_mode": "vector", "degraded_reason": "vector_not_ready"}
            return {
                "results": _bm25_results(bm25_rows, top_k),
                "effective_mode": "bm25",
                "degraded_reason": "vector_not_ready",
            }

        if mode == "vector":
            vector_rows = _vector_recall(ctx, kb, query, where, top_k * 3)
            return {
                "results": _vector_results(vector_rows, top_k),
                "effective_mode": "vector",
                "degraded_reason": None,
            }

        try:
            vector_rows = _vector_recall(ctx, kb, query, where, top_k * 3)
        except (RuntimeError, OSError, httpx.HTTPError):
            return {
                "results": _bm25_results(bm25_rows, top_k),
                "effective_mode": "bm25",
                "degraded_reason": "vector_unavailable",
            }
        return {
            "results": _hybrid_results(vector_rows, bm25_rows, top_k),
            "effective_mode": "hybrid",
            "degraded_reason": None,
        }
    finally:
        state.close()
