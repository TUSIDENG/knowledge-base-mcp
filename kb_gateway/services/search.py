"""向量与 BM25 混合检索：前置过滤、RRF 融合、权威加权与降级。"""

from __future__ import annotations

import math
import re

import httpx

from ..common import as_str_list
from ..config import KnowledgeBase, RegistryContext
from ..core.bm25 import bm25_search
from ..core.embedder import Embedder, build_embedder, build_vision_embedder
from ..models.generation import text_generation, vision_generation
from ..storage.state import StateStore
from ..storage.vector import ImageVectorStore, VectorStore

_ALLOWED = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff./\-]*$")
_CACHE: dict[str, Embedder] = {}


def invalidate_embedder_cache() -> None:
    """清空文本 embedder 缓存，profile 变更或模型切换后调用以避免复用旧实例。"""
    _CACHE.clear()

AUTHORITY_WEIGHT = {"contract": 1.15, "frozen": 1.10, "note": 1.0, "draft": 0.9}


def embedder_for(ctx: RegistryContext) -> tuple[Embedder, int]:
    """按当前模型代次获取缓存 Embedder，避免每次向量检索重复加载模型。"""
    profile = ctx.registry.embedding.active()
    key = f"{profile.profile_id}:{profile.type}:{profile.modality}:{profile.model}:{profile.revision}:{profile.dim}"
    if key not in _CACHE:
        _CACHE[key] = build_embedder(profile, str(ctx.registry.storage.cache_dir()))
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
        values = ", ".join(_quote(str(item)) for item in as_str_list(statuses))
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


def _search_text(
    ctx: RegistryContext,
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
) -> dict:
    """检索文本分块，支持向量、全文及 RRF 混合模式。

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
        state_row = state.kb_state(kb_id)
        if state_row is None:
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

        # 模型已切换但索引尚未按新代次重建时，旧向量不可比，必须降级到 BM25。
        active_gen = text_generation(ctx.registry.embedding.active())
        state_gen = state_row["model_generation"]
        if state_gen and state_gen != active_gen:
            if mode == "vector":
                return {"results": [], "effective_mode": "vector", "degraded_reason": "model_generation_changed"}
            return {
                "results": _bm25_results(bm25_rows, top_k),
                "effective_mode": "bm25",
                "degraded_reason": "model_generation_changed",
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


def _caption_results(candidates: list[dict], query: str, top_k: int) -> list[dict]:
    """在 caption 分块上做全文召回，保证未安装视觉依赖时图片仍可被发现。"""
    image_candidates = [row for row in candidates if row["kind"] == "image"]
    results = _bm25_results(bm25_search(image_candidates, query, top_k * 3), top_k)
    for result in results:
        result["kind"] = "image"
        result["image"] = {"caption": result["content"]}
    return results


def _search_images(
    ctx: RegistryContext,
    kb_id: str,
    query: str,
    prefixes: list[str] | None,
    filters: dict | None,
    top_k: int,
    mode: str,
) -> dict:
    """检索图片表；用引用文档的元数据执行与文本相同的目录和状态过滤。"""
    kb = ctx.kb(kb_id)
    normalized_prefixes = _normalize_prefixes(prefixes or [], kb.knowledge_root)
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        state_row = state.kb_state(kb_id)
        if state_row is None:
            raise ValueError(f"知识库 {kb_id} 尚未索引，请先执行 kb-gateway reindex")
        known = state.partitions(kb_id)
        for prefix in normalized_prefixes:
            top = prefix.split("/", 1)[0]
            if known and top not in known:
                raise ValueError(f"前缀 {prefix} 不在已索引分区中（可用：{', '.join(known)}）")
        candidates = state.query_chunks(kb_id, filters, normalized_prefixes)
        if mode == "bm25":
            return {
                "results": _caption_results(candidates, query, top_k),
                "effective_mode": "bm25",
                "degraded_reason": None,
            }

        vision = ctx.registry.embedding.vision()
        if vision is None:
            degraded = "vision_disabled"
        elif state_row["vision_generation"] != vision_generation(vision):
            degraded = "vision_generation_changed"
        elif not state.images_vector_ready(kb_id):
            degraded = "vision_not_ready"
        else:
            degraded = None
        if degraded:
            return {
                "results": _caption_results(candidates, query, top_k) if mode == "hybrid" else [],
                "effective_mode": "bm25" if mode == "hybrid" else "vector",
                "degraded_reason": degraded,
            }

        metadata = {}
        for row in candidates:
            metadata.setdefault(row["doc_id"], row)
        if not metadata:
            return {"results": [], "effective_mode": "vector", "degraded_reason": None}
        try:
            embedder = build_vision_embedder(vision, ctx.registry.storage.cache_dir())
            if embedder is None:
                raise RuntimeError("视觉向量仅支持本地 CLIP 双塔模型")
            query_vector = embedder.encode_text([query])[0]
            store = ImageVectorStore(ctx.registry.storage.lancedb_path, kb_id, vision.dim)
            rows = store.search(query_vector, max(20, top_k * 5))
        except (ImportError, RuntimeError, OSError) as exc:
            _ = exc
            return {
                "results": _caption_results(candidates, query, top_k) if mode == "hybrid" else [],
                "effective_mode": "bm25" if mode == "hybrid" else "vector",
                "degraded_reason": "vision_unavailable",
            }

        results: list[dict] = []
        seen_hashes: set[str] = set()
        for raw in rows:
            source = metadata.get(raw["doc_id"])
            if source is None or raw["image_hash"] in seen_hashes:
                continue
            seen_hashes.add(raw["image_hash"])
            distance = float(raw.get("_distance", 1.0))
            score = min(1.0, max(0.0, 1.0 - distance / 2.0) * _weight(source))
            row = {
                "kb_id": kb_id,
                "doc_id": raw["doc_id"],
                "path": raw["path"],
                "partition": raw["partition"],
                "heading_path": raw["caption"],
                "content": raw["caption"],
                "authority": source["authority"],
                "status": source["status"],
                "git_ref": raw["git_ref"],
                "chunk_index": -1,
            }
            result = _result(row, score, ["vision"])
            result["kind"] = "image"
            result["image"] = {
                "hash": raw["image_hash"],
                "path": raw["rel_path"],
                "abs_path": raw["abs_path"],
                "caption": raw["caption"],
                "mime": raw["mime"],
            }
            results.append(result)
            if len(results) >= top_k:
                break
        return {"results": results, "effective_mode": "vector", "degraded_reason": None}
    finally:
        state.close()


def _merge_modalities(text_results: list[dict], image_results: list[dict], top_k: int) -> list[dict]:
    """按 RRF 融合文本与图片两路名次，同一块保留全部召回来源。"""
    fused: dict[tuple[str, int], dict] = {}
    for rows in (text_results, image_results):
        for rank, result in enumerate(rows, start=1):
            key = (result["doc_id"], int(result["chunk_index"]))
            entry = fused.setdefault(key, {"result": dict(result), "score": 0.0, "matched_by": []})
            entry["score"] += 1.0 / (60.0 + rank)
            for source in result.get("matched_by", []):
                if source not in entry["matched_by"]:
                    entry["matched_by"].append(source)
            if result.get("kind") == "image":
                entry["result"]["kind"] = "image"
                entry["result"]["image"] = result.get("image")
    ordered = sorted(
        fused.values(),
        key=lambda entry: (-entry["score"], entry["result"]["path"], entry["result"]["chunk_index"]),
    )
    merged = []
    for entry in ordered[:top_k]:
        result = entry["result"]
        result["score"] = round(entry["score"], 4)
        result["matched_by"] = entry["matched_by"]
        merged.append(result)
    return merged


def search(
    ctx: RegistryContext,
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
    modalities: list[str] | None = None,
) -> dict:
    """检索文本与可选图片，图片使用独立视觉向量表并按 RRF 融合。

    Args:
        ctx: 注册表上下文。
        kb_id: 已注册且已索引的知识库标识。
        query: 非空查询文本。
        prefixes: knowledge_root 相对目录前缀。
        filters: 文档元数据过滤条件。
        top_k: 最终返回数量，范围为 1 到 50。
        mode: hybrid、vector 或 bm25。
        modalities: text、image 的子集，默认仅 text；顺序不影响结果。

    Returns:
        包含 results、effective_mode、degraded_reason 和 modalities 的响应。

    Raises:
        ValueError: 检索参数或 modalities 非法。
    """
    selected = ["text"] if modalities is None else modalities
    selected = list(dict.fromkeys(str(item).lower() for item in selected))
    if not selected or any(item not in {"text", "image"} for item in selected):
        raise ValueError("modalities 只能是 text、image 的非空子集")
    if mode not in {"hybrid", "vector", "bm25"}:
        raise ValueError("mode 只能是 hybrid、vector 或 bm25")
    if not query.strip():
        raise ValueError("query 不能为空")
    if not 1 <= top_k <= 50:
        raise ValueError("top_k 必须在 1~50 之间")
    if selected == ["text"]:
        result = _search_text(ctx, kb_id, query, prefixes, filters, top_k, mode)
    elif selected == ["image"]:
        result = _search_images(ctx, kb_id, query, prefixes, filters, top_k, mode)
    else:
        text = _search_text(ctx, kb_id, query, prefixes, filters, top_k, mode)
        images = _search_images(ctx, kb_id, query, prefixes, filters, top_k, mode)
        result = {
            "results": _merge_modalities(text["results"], images["results"], top_k),
            "effective_mode": "hybrid" if not images["degraded_reason"] else text["effective_mode"],
            "degraded_reason": text["degraded_reason"] or images["degraded_reason"],
        }
    if modalities is not None:
        result["modalities"] = selected
    return result
