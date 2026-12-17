"""P5 图片解析、独立向量索引、视觉降级与多模态检索测试。"""

from __future__ import annotations

import pytest
import yaml

import kb_gateway.services.indexing as indexer
import kb_gateway.services.search as search_module
from kb_gateway.config import load_registry
from kb_gateway.core.embedder import HashEmbedder
from kb_gateway.core.image_parser import extract_images
from kb_gateway.services.indexing import index_kb
from kb_gateway.services.search import search
from kb_gateway.storage.state import StateStore
from kb_gateway.storage.vector import ImageVectorStore


class FakeVisionEmbedder:
    """不依赖 torch 的确定性地视觉编码器，用于验证索引与检索数据流。"""

    def __init__(self, dim: int):
        self.dim = dim

    def encode_images(self, images: list[bytes]) -> list[list[float]]:
        return [[1.0] + [0.0] * (self.dim - 1) for _ in images]

    def encode_text(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]


@pytest.fixture
def image_context(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    assets = repo / "knowledge" / "assets"
    assets.mkdir(parents=True)
    (assets / "arch.png").write_bytes(b"fake-png-binary")
    (repo / "knowledge" / "arch.md").write_text(
        "---\ntitle: 系统架构\nstatus: active\n---\n\n# 系统架构\n\n![订单架构图](assets/arch.png)\n",
        encoding="utf-8",
    )
    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir()
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "embedding": {
                    "active_profile": "hash",
                    "vision_profile": None,
                    "profiles": [
                        {"profile_id": "hash", "type": "builtin", "dim": 16},
                        {"profile_id": "vision-a", "type": "local", "modality": "vision", "model": "fake/clip-a", "dim": 4},
                        {"profile_id": "vision-b", "type": "local", "modality": "vision", "model": "fake/clip-b", "dim": 6},
                    ],
                },
                "storage": {
                    "lancedb_path": "../data/lance",
                    "sqlite_path": "../data/meta.db",
                    "model_cache_path": "../data/models",
                },
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "vector_enabled": True,
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(), repo


def test_extract_images_resolves_local_and_ignores_remote() -> None:
    refs = extract_images(
        "![架构](../assets/a.png)\n<img src=\"./b.jpg\" alt=\"ER 图\">\n![远程](https://example.com/x.png)",
        "knowledge/spec/design.md",
    )
    assert [(ref.repo_rel, ref.caption) for ref in refs] == [
        ("knowledge/assets/a.png", "架构"),
        ("knowledge/spec/b.jpg", "ER 图"),
    ]


def test_empty_modalities_rejected(image_context) -> None:
    ctx, _repo = image_context
    with pytest.raises(ValueError, match="非空子集"):
        search(ctx, "demo", "架构", modalities=[])


def test_images_caption_fallback_then_vision_rebuild_only(image_context, monkeypatch) -> None:
    ctx, _repo = image_context
    report = index_kb(ctx, ctx.kb("demo"), full=True)
    assert report.images == 1 and report.image_vectors == 0
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        assert state.count_images("demo") == 1
        assert not state.images_vector_ready("demo")
        assert any(row["kind"] == "image" for row in state.query_chunks("demo"))
    finally:
        state.close()

    captions = search(ctx, "demo", "订单架构图", mode="bm25", modalities=["image"])
    assert captions["results"][0]["kind"] == "image"
    degraded = search(ctx, "demo", "订单架构图", modalities=["image"])
    assert degraded["degraded_reason"] == "vision_disabled"
    assert degraded["results"]

    text_calls = []
    monkeypatch.setattr(
        indexer,
        "build_vision_embedder",
        lambda profile, _cache: FakeVisionEmbedder(profile.dim),
    )
    monkeypatch.setattr(
        search_module,
        "build_vision_embedder",
        lambda profile, _cache: FakeVisionEmbedder(profile.dim),
    )

    def count_text_embedder(profile, cache_dir=""):
        text_calls.append(profile.profile_id)
        return HashEmbedder(profile.dim)

    monkeypatch.setattr(indexer, "build_embedder", count_text_embedder)
    ctx.registry.embedding.vision_profile = "vision-a"
    first = index_kb(ctx, ctx.kb("demo"))
    assert first.image_vectors == 1 and first.skipped == 1
    assert text_calls == [], "新增视觉模型不应重建文本向量"
    assert ImageVectorStore(ctx.registry.storage.lancedb_path, "demo", 4).count() == 1

    images = search(ctx, "demo", "架构", mode="vector", modalities=["image"])
    assert images["degraded_reason"] is None
    assert images["results"][0]["image"]["path"] == "knowledge/assets/arch.png"
    fused = search(ctx, "demo", "订单架构图", modalities=["text", "image"])
    assert any(item.get("kind") == "image" for item in fused["results"])

    ctx.registry.embedding.vision_profile = "vision-b"
    second = index_kb(ctx, ctx.kb("demo"))
    assert second.image_vectors == 1 and text_calls == []
    assert ImageVectorStore(ctx.registry.storage.lancedb_path, "demo", 6).count() == 1

    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        before_hash = state.list_images("demo")[0]["image_hash"]
    finally:
        state.close()
    (_repo / "knowledge" / "assets" / "arch.png").write_bytes(b"updated-image-binary")
    third = index_kb(ctx, ctx.kb("demo"))
    assert third.image_vectors == 1 and third.skipped == 1 and text_calls == []
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        assert state.list_images("demo")[0]["image_hash"] != before_hash
    finally:
        state.close()


def test_image_delete_cleans_metadata_and_vectors(image_context, monkeypatch) -> None:
    ctx, repo = image_context
    ctx.registry.embedding.vision_profile = "vision-a"
    monkeypatch.setattr(
        indexer,
        "build_vision_embedder",
        lambda profile, _cache: FakeVisionEmbedder(profile.dim),
    )
    index_kb(ctx, ctx.kb("demo"), full=True)
    (repo / "knowledge" / "arch.md").unlink()
    report = index_kb(ctx, ctx.kb("demo"))
    assert report.deleted == 1
    assert ImageVectorStore(ctx.registry.storage.lancedb_path, "demo", 4).count() == 0
    state = StateStore(ctx.registry.storage.sqlite_path)
    try:
        assert state.count_images("demo") == 0
    finally:
        state.close()
