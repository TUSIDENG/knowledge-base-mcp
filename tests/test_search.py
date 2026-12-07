import math
import sqlite3

import pytest
import yaml

import kb_gateway.services.indexing as indexer
import kb_gateway.services.search as search_module
from kb_gateway.core.embedder import HashEmbedder
from kb_gateway.config import load_registry
from kb_gateway.services.indexing import index_kb
from kb_gateway.services.search import search
from kb_gateway.storage.state import StateStore
from kb_gateway.storage.vector import VectorStore

ORDER_DOC = """---
title: 订单同步契约
doc_type: api
status: active
domain: [oms]
systems: [order-service]
authority: contract
effective_from: 2026-01-01
---

# 订单字段

订单号用于幂等同步，重复请求返回相同结果。

| 字段 | 说明 |
| --- | --- |
| order_id | 订单号 |
| retry_count | 重试次数 |
"""

LEGACY_DOC = """---
title: 旧版订单字段
doc_type: api
status: deprecated
domain: [oms]
systems: [order-service]
---

# 旧版订单字段

旧版 order_id 已下线。
"""

SPEC_DOC = """---
title: 发票映射规格
doc_type: spec
status: frozen
domain: [billing]
systems: [invoice-service]
authority: frozen
effective_from: 2026-02-01
---

# 发票字段

invoice_id 是发票唯一标识。
"""


@pytest.fixture
def context(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    api = repo / "knowledge" / "api"
    spec = repo / "knowledge" / "spec"
    api.mkdir(parents=True)
    spec.mkdir(parents=True)
    (repo / "knowledge" / "index.md").write_text("# 索引\n\n订单与发票知识库。\n", encoding="utf-8")
    (api / "order.md").write_text(ORDER_DOC, encoding="utf-8")
    (api / "legacy.md").write_text(LEGACY_DOC, encoding="utf-8")
    (spec / "invoice.md").write_text(SPEC_DOC, encoding="utf-8")

    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "embedding": {
                    "active_profile": "hash",
                    "profiles": [{"profile_id": "hash", "type": "builtin", "dim": 64}],
                },
                "storage": {
                    "lancedb_path": "../data/lance",
                    "sqlite_path": "../data/meta.db",
                },
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "vector_enabled": False,
                        "default_authority": "note",
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(), api


def test_bm25_fields_and_vector_disabled(context, monkeypatch) -> None:
    ctx, _api = context

    def no_embedder(*_args, **_kwargs):
        raise AssertionError("关闭向量时不应创建 Embedder")

    monkeypatch.setattr(indexer, "build_embedder", no_embedder)
    monkeypatch.setattr(search_module, "embedder_for", no_embedder)
    report = index_kb(ctx, ctx.kb("demo"), full=True)
    assert report.added == 4

    chinese = search(ctx, "demo", "订单号", mode="bm25")
    english = search(ctx, "demo", "order_id", mode="bm25")
    assert chinese["results"][0]["path"] == "knowledge/api/order.md"
    assert english["results"][0]["path"] == "knowledge/api/order.md"
    assert english["results"][0]["matched_by"] == ["bm25"]
    assert all(item["status"] != "deprecated" for item in english["results"])

    hybrid = search(ctx, "demo", "order_id")
    assert hybrid["effective_mode"] == "bm25"
    assert hybrid["degraded_reason"] == "vector_disabled"
    assert hybrid["results"]
    explicit_vector = search(ctx, "demo", "order_id", mode="vector")
    assert explicit_vector == {"results": [], "effective_mode": "vector", "degraded_reason": "vector_disabled"}


def test_bm25_filters_prefixes_and_deprecated_override(context) -> None:
    ctx, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    filters = {
        "doc_type": "api",
        "status": "active",
        "domain": "oms",
        "systems": "order-service",
        "authority": "contract",
        "effective_from": "2026-01-01",
    }
    result = search(ctx, "demo", "字段", prefixes=["api"], filters=filters, mode="bm25")
    assert result["results"]
    assert {item["path"] for item in result["results"]} == {"knowledge/api/order.md"}

    with_deprecated = search(
        ctx,
        "demo",
        "order_id",
        prefixes=["api"],
        filters={"status": ["active", "deprecated"]},
        mode="bm25",
    )
    assert {item["status"] for item in with_deprecated["results"]} == {"active", "deprecated"}
    with pytest.raises(ValueError, match="不在已索引分区"):
        search(ctx, "demo", "订单", prefixes=["adr"], mode="bm25")


def test_hybrid_uses_rrf_and_marks_sources(context, monkeypatch) -> None:
    ctx, _api = context
    kb = ctx.kb("demo")
    kb.vector_enabled = True
    index_kb(ctx, kb, full=True)

    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        rows = state.query_chunks("demo", prefixes=["api"])
    finally:
        state.close()
    target = next(row for row in rows if "order_id" in row["content"])
    vector_only = next(
        row for row in rows if row["doc_id"] == target["doc_id"] and row["chunk_index"] != target["chunk_index"]
    )
    captured_where = []

    def fake_vector_recall(_ctx, _kb, _query, where, _limit):
        captured_where.append(where)
        return [vector_only, target]

    monkeypatch.setattr(search_module, "_vector_recall", fake_vector_recall)
    filters = {"domain": "oms", "systems": "order-service", "authority": "contract"}
    result = search(ctx, "demo", "order_id", prefixes=["api"], filters=filters, top_k=2)
    assert result["effective_mode"] == "hybrid"
    assert result["degraded_reason"] is None
    assert result["results"][0]["chunk_index"] == target["chunk_index"]
    assert result["results"][0]["matched_by"] == ["vector", "bm25"]
    assert result["results"][1]["matched_by"] == ["vector"]
    expected = round((1.0 / 62.0 + 1.0 / 61.0) * 1.15, 4)
    assert result["results"][0]["score"] == expected
    assert all(math.isfinite(item["score"]) for item in result["results"])
    assert "status != 'deprecated'" in captured_where[0]
    assert "domain LIKE '%oms%'" in captured_where[0]
    assert "rel_path LIKE 'api/%'" in captured_where[0]


def test_vector_not_ready_degrades_without_calling_embedder(context, monkeypatch) -> None:
    """重新开启向量但未补建时，检索使用 BM25 并明确报告未就绪。"""
    ctx, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    ctx.kb("demo").vector_enabled = True

    def no_embedder(*_args, **_kwargs):
        raise AssertionError("向量未就绪时不应调用 Embedder")

    monkeypatch.setattr(search_module, "embedder_for", no_embedder)
    hybrid = search(ctx, "demo", "order_id")
    assert hybrid["effective_mode"] == "bm25"
    assert hybrid["degraded_reason"] == "vector_not_ready"
    assert hybrid["results"]
    assert search(ctx, "demo", "order_id", mode="vector") == {
        "results": [],
        "effective_mode": "vector",
        "degraded_reason": "vector_not_ready",
    }


def test_hybrid_vector_runtime_failure_degrades_without_hiding_errors(context, monkeypatch) -> None:
    ctx, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    ctx.kb("demo").vector_enabled = True
    index_kb(ctx, ctx.kb("demo"))

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(search_module, "_vector_recall", unavailable)
    result = search(ctx, "demo", "order_id")
    assert result["effective_mode"] == "bm25"
    assert result["degraded_reason"] == "vector_unavailable"
    assert result["results"]

    def programming_error(*_args, **_kwargs):
        raise ValueError("programming error")

    monkeypatch.setattr(search_module, "_vector_recall", programming_error)
    with pytest.raises(ValueError, match="programming error"):
        search(ctx, "demo", "order_id")


def test_reenabling_vectors_backfills_then_skips(context, monkeypatch) -> None:
    ctx, _api = context
    kb = ctx.kb("demo")
    index_kb(ctx, kb, full=True)

    embed_calls = []

    class CountingEmbedder(HashEmbedder):
        def embed(self, texts):
            embed_calls.append(list(texts))
            return super().embed(texts)

    monkeypatch.setattr(indexer, "build_embedder", lambda *_args: CountingEmbedder(64))
    kb.vector_enabled = True
    backfilled = index_kb(ctx, kb)
    assert backfilled.updated == 4
    assert backfilled.skipped == 0
    assert embed_calls

    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        docs = state.docs("demo")
        assert all(row["vector_ready"] and row["vector_hash"] for row in docs.values())
    finally:
        state.close()

    call_count = len(embed_calls)
    skipped = index_kb(ctx, kb)
    assert skipped.skipped == 4
    assert skipped.updated == 0
    assert len(embed_calls) == call_count


def test_delete_cleans_sqlite_chunks_and_vectors(context) -> None:
    ctx, api = context
    kb = ctx.kb("demo")
    kb.vector_enabled = True
    index_kb(ctx, kb, full=True)
    path = "knowledge/api/legacy.md"
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        doc = state.get_doc("demo", path)
        doc_id = doc["doc_id"]
        removed_chunks = doc["chunk_count"]
    finally:
        state.close()
    store = VectorStore(ctx.registry.storage.lancedb_path, "demo", 64)
    before = store.count()

    (api / "legacy.md").unlink()
    report = index_kb(ctx, kb)
    assert report.deleted == 1
    refreshed_store = VectorStore(ctx.registry.storage.lancedb_path, "demo", 64)
    assert refreshed_store.count() == before - removed_chunks
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        assert state.get_doc("demo", path) is None
        assert all(row["doc_id"] != doc_id for row in state.query_chunks("demo", {"status": ["active", "deprecated"]}))
    finally:
        state.close()


def test_state_store_migrates_legacy_database(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE docs (
            kb_id TEXT NOT NULL,
            path TEXT NOT NULL,
            doc_id TEXT NOT NULL,
            partition TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            git_ref TEXT NOT NULL DEFAULT '',
            chunk_count INTEGER NOT NULL DEFAULT 0,
            indexed_at TEXT NOT NULL,
            PRIMARY KEY (kb_id, path)
        )
        """
    )
    connection.execute(
        "INSERT INTO docs VALUES ('demo', 'knowledge/api/old.md', 'sha1:old', 'api', 'hash', 'worktree', 1, 'now')"
    )
    connection.commit()
    connection.close()

    state = StateStore(str(path))
    try:
        doc = state.get_doc("demo", "knowledge/api/old.md")
        assert doc["vector_ready"] == 0
        assert doc["vector_hash"] is None
        assert not state.doc_chunks_ready("demo", "sha1:old", 1)
    finally:
        state.close()
