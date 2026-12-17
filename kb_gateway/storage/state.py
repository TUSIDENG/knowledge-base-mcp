"""SQLite 索引状态与全文分块存储。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ..common import now_iso

# 与 vector.py 中 LanceDB schema 的字段保持一致，新增列时需两边同步。
_CHUNK_COLUMNS = (
    "kb_id",
    "doc_id",
    "path",
    "rel_path",
    "abs_path",
    "partition",
    "chunk_index",
    "kind",
    "heading_path",
    "content",
    "enriched",
    "doc_type",
    "status",
    "domain",
    "systems",
    "version",
    "authority",
    "authoritative",
    "effective_from",
    "git_ref",
    "content_hash",
)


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
                vector_dim INTEGER,
                model_generation TEXT,
                vision_generation TEXT,
                image_dim INTEGER,
                image_count INTEGER DEFAULT 0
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
            CREATE TABLE IF NOT EXISTS image_docs (
                kb_id TEXT NOT NULL,
                image_hash TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                mime TEXT NOT NULL DEFAULT '',
                width INTEGER,
                height INTEGER,
                caption TEXT NOT NULL DEFAULT '',
                doc_id TEXT NOT NULL,
                path TEXT NOT NULL,
                partition TEXT NOT NULL DEFAULT '',
                git_ref TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                vector_ready INTEGER NOT NULL DEFAULT 0,
                vision_generation TEXT,
                indexed_at TEXT NOT NULL,
                PRIMARY KEY (kb_id, image_hash, doc_id)
            );
            CREATE INDEX IF NOT EXISTS idx_image_docs_doc ON image_docs(kb_id, doc_id);
            CREATE INDEX IF NOT EXISTS idx_image_docs_hash ON image_docs(kb_id, image_hash);
            """
        )
        doc_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(docs)")}
        if "vector_hash" not in doc_columns:
            self._conn.execute("ALTER TABLE docs ADD COLUMN vector_hash TEXT")
        if "vector_ready" not in doc_columns:
            self._conn.execute("ALTER TABLE docs ADD COLUMN vector_ready INTEGER NOT NULL DEFAULT 0")
        state_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(kb_state)")}
        for column, ddl in (
            ("model_generation", "TEXT"),
            ("vision_generation", "TEXT"),
            ("image_dim", "INTEGER"),
            ("image_count", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in state_columns:
                self._conn.execute(f"ALTER TABLE kb_state ADD COLUMN {column} {ddl}")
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
                now_iso(),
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
        self._conn.executemany(
            "DELETE FROM docs WHERE kb_id = ? AND path = ?", [(kb_id, path) for path in paths]
        )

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
        self,
        kb_id: str,
        rev: str,
        doc_count: int,
        chunk_count: int,
        vector_dim: int | None,
        model_generation: str | None = None,
        vision_generation: str | None = None,
        image_dim: int | None = None,
        image_count: int = 0,
    ) -> None:
        """写入知识库索引状态，含文本/视觉模型代次与图片统计。

        Args:
            kb_id: 知识库标识。
            rev: 已索引的提交哈希或内容指纹。
            doc_count: 文档总数。
            chunk_count: 文本分块总数。
            vector_dim: 文本向量维度；向量关闭时为 None。
            model_generation: 当前文本向量代次；切换后需全量重建才会更新。
            vision_generation: 当前视觉向量代次；未配置视觉模型时为 None。
            image_dim: 图片向量维度；未配置或未就绪时为 None。
            image_count: 已索引图片引用行数（含同图多文档引用）。
        """
        self._conn.execute(
            """
            INSERT INTO kb_state (
                kb_id, last_indexed, indexed_rev, doc_count, chunk_count, vector_dim,
                model_generation, vision_generation, image_dim, image_count
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kb_id) DO UPDATE SET
                last_indexed = excluded.last_indexed,
                indexed_rev = excluded.indexed_rev,
                doc_count = excluded.doc_count,
                chunk_count = excluded.chunk_count,
                vector_dim = excluded.vector_dim,
                model_generation = excluded.model_generation,
                vision_generation = excluded.vision_generation,
                image_dim = excluded.image_dim,
                image_count = excluded.image_count
            """,
            (
                kb_id,
                now_iso(),
                rev,
                doc_count,
                chunk_count,
                vector_dim,
                model_generation,
                vision_generation,
                image_dim,
                image_count,
            ),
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

    # ------------------------------------------------------------------
    # 图片元数据：与图片向量表分离，用于去重、增量判断与状态统计
    # ------------------------------------------------------------------

    _IMAGE_COLUMNS = (
        "kb_id",
        "image_hash",
        "rel_path",
        "abs_path",
        "mime",
        "width",
        "height",
        "caption",
        "doc_id",
        "path",
        "partition",
        "git_ref",
        "content_hash",
        "vector_ready",
        "vision_generation",
        "indexed_at",
    )

    def replace_doc_images(self, kb_id: str, doc_id: str, images: list[dict]) -> None:
        """整体替换一个文档引用的全部图片元数据，变化后不残留旧引用。

        Args:
            kb_id: 知识库标识。
            doc_id: 引用图片的文档标识。
            images: 图片字典列表，字段与 image_docs 表一致（不含 indexed_at）。
        """
        self._conn.execute("DELETE FROM image_docs WHERE kb_id = ? AND doc_id = ?", (kb_id, doc_id))
        if not images:
            return
        placeholders = ", ".join("?" for _ in self._IMAGE_COLUMNS)
        # 把 vector_ready 归一化为整型，indexed_at 写入当前时间，其余保持原值。
        normalized: list[tuple] = []
        for image in images:
            row = []
            for column in self._IMAGE_COLUMNS:
                if column == "indexed_at":
                    row.append(now_iso())
                elif column == "vector_ready":
                    row.append(int(bool(image.get(column, False))))
                else:
                    row.append(image.get(column, ""))
            normalized.append(tuple(row))
        self._conn.executemany(
            f"INSERT INTO image_docs ({', '.join(self._IMAGE_COLUMNS)}) VALUES ({placeholders})",
            normalized,
        )

    def delete_doc_images(self, kb_id: str, doc_ids: list[str]) -> None:
        """按文档标识删除图片元数据，向量表的级联清理由调用方负责。"""
        if not doc_ids:
            return
        self._conn.executemany(
            "DELETE FROM image_docs WHERE kb_id = ? AND doc_id = ?",
            [(kb_id, doc_id) for doc_id in doc_ids],
        )

    def drop_images(self, kb_id: str) -> None:
        """清空单库全部图片元数据，用于视觉模型切换后的全量重建。"""
        self._conn.execute("DELETE FROM image_docs WHERE kb_id = ?", (kb_id,))

    def list_images(self, kb_id: str) -> list[dict]:
        """返回单库全部图片元数据，供索引增量判断与状态展示。"""
        rows = self._conn.execute("SELECT * FROM image_docs WHERE kb_id = ?", (kb_id,)).fetchall()
        return [dict(row) for row in rows]

    def images_for_doc(self, kb_id: str, doc_id: str) -> list[dict]:
        """返回单个文档引用的图片元数据。"""
        rows = self._conn.execute(
            "SELECT * FROM image_docs WHERE kb_id = ? AND doc_id = ?", (kb_id, doc_id)
        ).fetchall()
        return [dict(row) for row in rows]

    def image_hashes(self, kb_id: str) -> set[str]:
        """返回单库已登记的图片哈希集合，用于二进制去重。"""
        rows = self._conn.execute(
            "SELECT DISTINCT image_hash FROM image_docs WHERE kb_id = ?", (kb_id,)
        ).fetchall()
        return {row["image_hash"] for row in rows}

    def count_images(self, kb_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM image_docs WHERE kb_id = ?", (kb_id,)
        ).fetchone()
        return int(row["count"]) if row else 0

    def images_vector_ready(self, kb_id: str) -> bool:
        """判断单库图片向量是否全部就绪（无图片或未配置视觉时也视为就绪）。"""
        row = self._conn.execute(
            "SELECT COUNT(*) AS total, SUM(vector_ready) AS ready FROM image_docs WHERE kb_id = ?",
            (kb_id,),
        ).fetchone()
        if not row or row["total"] == 0:
            return True
        return bool(row["ready"] == row["total"])

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
