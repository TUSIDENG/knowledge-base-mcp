"""LanceDB 向量存储与 SQLite 索引状态。"""

from __future__ import annotations

import sqlite3
import warnings
from datetime import datetime, timezone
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

_CHUNK_COLUMNS = tuple(name for name, _ in _FIELDS)


def _schema(dim: int) -> pa.Schema:
    return pa.schema([*_FIELDS, ("vector", pa.list_(pa.float32(), dim))])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


class StateStore:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kb_state (
                kb_id TEXT PRIMARY KEY,
                last_indexed TEXT,
                indexed_rev TEXT,
                doc_count INTEGER DEFAULT 0,
                chunk_count INTEGER DEFAULT 0,
                vector_dim INTEGER
            );
            CREATE TABLE IF NOT EXISTS docs (
                kb_id TEXT NOT NULL,
                path TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                partition TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL,
                git_ref TEXT NOT NULL DEFAULT '',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL,
                vector_hash TEXT,
                vector_ready INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (kb_id, path)
            );
            CREATE TABLE IF NOT EXISTS chunks (
                kb_id TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                path TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                partition TEXT NOT NULL DEFAULT '',
                chunk_index INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT '',
                heading_path TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                enriched TEXT NOT NULL,
                doc_type TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                domain TEXT NOT NULL DEFAULT '',
                systems TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '',
                authority TEXT NOT NULL DEFAULT 'note',
                authoritative INTEGER NOT NULL DEFAULT 0,
                effective_from TEXT NOT NULL DEFAULT '',
                git_ref TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL,
                PRIMARY KEY (kb_id, doc_id, chunk_index)
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_rel_path ON chunks(kb_id, rel_path);
            CREATE INDEX IF NOT EXISTS idx_chunks_status ON chunks(kb_id, status);
            """
        )
        doc_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(docs)")}
        if "vector_hash" not in doc_columns:
            self._conn.execute("ALTER TABLE docs ADD COLUMN vector_hash TEXT")
        if "vector_ready" not in doc_columns:
            self._conn.execute("ALTER TABLE docs ADD COLUMN vector_ready INTEGER NOT NULL DEFAULT 0")
        self._conn.commit()

    def docs(self, kb_id: str) -> dict[str, sqlite3.Row]:
        rows = self._conn.execute("SELECT * FROM docs WHERE kb_id = ?", (kb_id,)).fetchall()
        return {row["path"]: row for row in rows}

    def put_doc(
        self,
        kb_id: str,
        path: str,
        doc_id: str,
        partition: str,
        content_hash: str,
        git_ref: str,
        chunk_count: int,
        vector_hash: str | None = None,
        vector_ready: bool = False,
    ) -> None:
        """写入文档元数据及向量代次状态，供后续增量索引判断是否需要补建。"""
        self._conn.execute(
            """
            INSERT INTO docs (
                kb_id, path, doc_id, partition, content_hash, git_ref, chunk_count, indexed_at,
                vector_hash, vector_ready
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kb_id, path) DO UPDATE SET
                doc_id = excluded.doc_id,
                partition = excluded.partition,
                content_hash = excluded.content_hash,
                git_ref = excluded.git_ref,
                chunk_count = excluded.chunk_count,
                indexed_at = excluded.indexed_at,
                vector_hash = excluded.vector_hash,
                vector_ready = excluded.vector_ready
            """,
            (
                kb_id,
                path,
                doc_id,
                partition,
                content_hash,
                git_ref,
                chunk_count,
                _now(),
                vector_hash,
                int(vector_ready),
            ),
        )

    def replace_chunks(self, kb_id: str, doc_id: str, rows: list[dict]) -> None:
        """整体替换一个文档的 SQLite 分块，确保变化后不会残留旧分块。"""
        self._conn.execute("DELETE FROM chunks WHERE kb_id = ? AND doc_id = ?", (kb_id, doc_id))
        if not rows:
            return
        columns = ", ".join(_CHUNK_COLUMNS)
        placeholders = ", ".join("?" for _ in _CHUNK_COLUMNS)
        self._conn.executemany(
            f"INSERT INTO chunks ({columns}) VALUES ({placeholders})",
            [tuple(row[column] for column in _CHUNK_COLUMNS) for row in rows],
        )

    def delete_chunks(self, kb_id: str, doc_ids: list[str]) -> None:
        """按文档标识删除全文检索分块，与向量删除使用同一批标识。"""
        self._conn.executemany(
            "DELETE FROM chunks WHERE kb_id = ? AND doc_id = ?", [(kb_id, doc_id) for doc_id in doc_ids]
        )

    def drop_docs(self, kb_id: str, paths: list[str]) -> None:
        """删除文档元数据及其分块，避免删除文档后仍能被 BM25 命中。"""
        doc_ids: list[str] = []
        for path in paths:
            row = self._conn.execute(
                "SELECT doc_id FROM docs WHERE kb_id = ? AND path = ?", (kb_id, path)
            ).fetchone()
            if row:
                doc_ids.append(row["doc_id"])
        self.delete_chunks(kb_id, doc_ids)
        self._conn.executemany("DELETE FROM docs WHERE kb_id = ? AND path = ?", [(kb_id, path) for path in paths])

    def doc_chunks_ready(self, kb_id: str, doc_id: str, expected_count: int) -> bool:
        """检查持久化分块数量是否与文档元数据一致，以识别需回填的旧数据库。"""
        row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM chunks WHERE kb_id = ? AND doc_id = ?", (kb_id, doc_id)
        ).fetchone()
        return bool(row and row["count"] == expected_count)

    def query_chunks(
        self, kb_id: str, filters: dict | None = None, prefixes: list[str] | None = None
    ) -> list[dict]:
        """在全文评分前按元数据和目录前缀裁剪候选分块。

        Args:
            kb_id: 待检索的知识库标识。
            filters: 与向量检索一致的 front matter 过滤条件。
            prefixes: 已规范化的 knowledge_root 相对目录前缀。

        Returns:
            符合过滤条件的分块字典列表，不包含向量数据。
        """
        filters = filters or {}
        clauses = ["kb_id = ?"]
        params: list[object] = [kb_id]
        statuses = filters.get("status")
        if statuses:
            values = statuses if isinstance(statuses, list) else [statuses]
            clauses.append(f"status IN ({', '.join('?' for _ in values)})")
            params.extend(str(item) for item in values)
        else:
            clauses.append("status != 'deprecated'")

        for key in ("doc_type", "authority", "effective_from"):
            value = filters.get(key)
            if value:
                clauses.append(f"{key} = ?")
                params.append(str(value))
        for key in ("domain", "systems"):
            value = filters.get(key)
            if value:
                clauses.append(f"{key} LIKE ?")
                params.append(f"%{value}%")
        if prefixes:
            prefix_clauses: list[str] = []
            for prefix in prefixes:
                prefix_clauses.append("(rel_path = ? OR rel_path LIKE ?)")
                params.extend([prefix, prefix + "/%"])
            clauses.append("(" + " OR ".join(prefix_clauses) + ")")

        rows = self._conn.execute(
            "SELECT * FROM chunks WHERE " + " AND ".join(clauses), params
        ).fetchall()
        return [dict(row) for row in rows]

    def set_kb_state(
        self, kb_id: str, rev: str, doc_count: int, chunk_count: int, vector_dim: int | None
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO kb_state (kb_id, last_indexed, indexed_rev, doc_count, chunk_count, vector_dim)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(kb_id) DO UPDATE SET
                last_indexed = excluded.last_indexed,
                indexed_rev = excluded.indexed_rev,
                doc_count = excluded.doc_count,
                chunk_count = excluded.chunk_count,
                vector_dim = excluded.vector_dim
            """,
            (kb_id, _now(), rev, doc_count, chunk_count, vector_dim),
        )

    def kb_state(self, kb_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM kb_state WHERE kb_id = ?", (kb_id,)).fetchone()

    def get_doc(self, kb_id: str, path: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM docs WHERE kb_id = ? AND path = ?", (kb_id, path)
        ).fetchone()

    def find_doc(self, doc_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM docs WHERE doc_id = ? LIMIT 1", (doc_id,)).fetchone()

    def partitions(self, kb_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT partition FROM docs WHERE kb_id = ? ORDER BY partition", (kb_id,)
        ).fetchall()
        return [row["partition"] for row in rows if row["partition"]]

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
