"""LanceDB 向量存储：按知识库分表，schema 与 SQLite 分块字段保持一致。"""

from __future__ import annotations

import warnings
from pathlib import Path

import lancedb
import pyarrow as pa

_FIELDS: list[tuple[str, pa.DataType]] = [
    ("kb_id", pa.string()),
    ("doc_id", pa.string()),
    ("path", pa.string()),
    ("rel_path", pa.string()),
    ("abs_path", pa.string()),
    ("partition", pa.string()),
    ("chunk_index", pa.int32()),
    ("kind", pa.string()),
    ("heading_path", pa.string()),
    ("content", pa.string()),
    ("enriched", pa.string()),
    ("doc_type", pa.string()),
    ("status", pa.string()),
    ("domain", pa.string()),
    ("systems", pa.string()),
    ("version", pa.string()),
    ("authority", pa.string()),
    ("authoritative", pa.bool_()),
    ("effective_from", pa.string()),
    ("git_ref", pa.string()),
    ("content_hash", pa.string()),
]


def _schema(dim: int) -> pa.Schema:
    return pa.schema([*_FIELDS, ("vector", pa.list_(pa.float32(), dim))])


class VectorStore:
    def __init__(self, path: str, kb_id: str, dim: int):
        Path(path).mkdir(parents=True, exist_ok=True)
        self._db = lancedb.connect(path)
        self._name = f"kb_{kb_id.replace('-', '_')}"
        self.dim = dim
        self._table = self._open_or_create(dim, overwrite=False)

    def _names(self) -> list[str]:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return list(self._db.table_names())

    def _open_or_create(self, dim: int, overwrite: bool):
        if overwrite or self._name not in self._names():
            if not overwrite and self._name in self._names():
                return self._db.open_table(self._name)
            return self._db.create_table(self._name, schema=_schema(dim), mode="overwrite")
        return self._db.open_table(self._name)

    def reset(self) -> None:
        self._table = self._open_or_create(self.dim, overwrite=True)

    def upsert_doc(self, rows: list[dict]) -> None:
        if not rows:
            return
        doc_id = rows[0]["doc_id"]
        self._table.delete(f"doc_id = '{doc_id}'")
        self._table.add(rows)

    def delete_docs(self, doc_ids: list[str]) -> None:
        if not doc_ids:
            return
        joined = "', '".join(doc_id.replace("'", "") for doc_id in doc_ids)
        self._table.delete(f"doc_id IN ('{joined}')")

    def count(self) -> int:
        return self._table.count_rows()

    def search(self, vector: list[float], where: str | None, limit: int) -> list[dict]:
        query = self._table.search(vector).metric("cosine")
        if where:
            query = query.where(where, prefilter=True)
        return query.limit(limit).to_list()


_IMAGE_FIELDS: list[tuple[str, pa.DataType]] = [
    ("kb_id", pa.string()),
    ("image_hash", pa.string()),
    ("doc_id", pa.string()),
    ("path", pa.string()),
    ("rel_path", pa.string()),
    ("abs_path", pa.string()),
    ("caption", pa.string()),
    ("mime", pa.string()),
    ("partition", pa.string()),
    ("git_ref", pa.string()),
    ("vision_generation", pa.string()),
]


class ImageVectorStore:
    """图片向量独立分表，与文本表维度、重建生命周期完全隔离。"""

    def __init__(self, path: str, kb_id: str, dim: int):
        """打开指定知识库的图片表，维度由视觉 profile 独立决定。"""
        Path(path).mkdir(parents=True, exist_ok=True)
        self._db = lancedb.connect(path)
        self._name = f"kb_{kb_id.replace('-', '_')}__img"
        self.dim = dim
        self._table = self._open_or_create(overwrite=False)

    def _names(self) -> list[str]:
        """读取 LanceDB 表名并屏蔽上游弃用警告。"""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return list(self._db.table_names())

    def _schema(self) -> pa.Schema:
        """生成图片元数据与固定维度向量的 Arrow schema。"""
        return pa.schema([*_IMAGE_FIELDS, ("vector", pa.list_(pa.float32(), self.dim))])

    def _open_or_create(self, overwrite: bool):
        """打开图片表，或按当前 schema 创建/覆盖。"""
        if overwrite or self._name not in self._names():
            return self._db.create_table(self._name, schema=self._schema(), mode="overwrite")
        return self._db.open_table(self._name)

    def reset(self) -> None:
        """清空并按当前视觉维度重建图片表，不影响文本向量表。"""
        self._table = self._open_or_create(overwrite=True)

    def upsert_doc(self, rows: list[dict]) -> None:
        """整体替换一个文档的图片向量行。"""
        if not rows:
            return
        doc_id = rows[0]["doc_id"].replace("'", "")
        self._table.delete(f"doc_id = '{doc_id}'")
        self._table.add(rows)

    def delete_docs(self, doc_ids: list[str]) -> None:
        """删除指定文档引用的全部图片向量。"""
        if not doc_ids:
            return
        joined = "', '".join(doc_id.replace("'", "") for doc_id in doc_ids)
        self._table.delete(f"doc_id IN ('{joined}')")

    def count(self) -> int:
        """返回图片引用向量行数。"""
        return self._table.count_rows()

    def search(self, vector: list[float], limit: int) -> list[dict]:
        """按余弦距离召回图片，调用方依据引用文档做权限与目录过滤。"""
        return self._table.search(vector).metric("cosine").limit(limit).to_list()
