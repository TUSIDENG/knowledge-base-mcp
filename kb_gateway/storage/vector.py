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
