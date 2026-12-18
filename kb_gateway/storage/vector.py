"""LanceDB 向量存储：按知识库分表，schema 与 SQLite 分块字段保持一致。"""

from __future__ import annotations

import time
import warnings
from datetime import timedelta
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


def _text_table_name(kb_id: str) -> str:
    """返回知识库文本向量表名，连字符统一替换为下划线。"""
    return f"kb_{kb_id.replace('-', '_')}"


def _image_table_name(kb_id: str) -> str:
    """返回知识库图片向量表名，保持与文本表同前缀便于定位。"""
    return f"{_text_table_name(kb_id)}__img"


def _optimize(table, retention_days: int) -> None:
    """合并小 fragment 并清理超出保留期的历史版本。

    LanceDB 的 ``cleanup_older_than`` 缺省为 None 表示完全不清理，因此这里始终
    显式传入保留期；``delete_unverified`` 必须保持 False，否则并发写入会损坏数据集。

    Args:
        table: LanceDB 表句柄。
        retention_days: 历史版本保留天数；0 表示只保留最新版本。

    Raises:
        ValueError: 保留天数为负。
    """
    if retention_days < 0:
        raise ValueError("retention_days 不能为负")
    with warnings.catch_warnings():
        if retention_days == 0:
            # 0 天会删除全部旧版本，并发风险由配置文档与调用方声明，避免刷屏告警。
            warnings.simplefilter("ignore", UserWarning)
        table.optimize(
            cleanup_older_than=timedelta(days=retention_days),
            delete_unverified=False,
        )


def _data_file_count(path: str, name: str) -> int:
    """统计表目录 data/ 下的 fragment 文件数量，用于维护报告与验证压缩效果。"""
    data_dir = Path(path) / f"{name}.lance" / "data"
    if not data_dir.is_dir():
        return 0
    return sum(1 for _ in data_dir.glob("*.lance"))


def optimize_tables(path: str, kb_id: str, retention_days: int) -> dict[str, dict]:
    """对已存在的文本与图片向量表执行 optimize。

    不存在的表直接标记为 missing，不隐式建空表，避免维护任务污染存储目录。

    Args:
        path: LanceDB 根目录。
        kb_id: 知识库标识。
        retention_days: 历史版本保留天数；0 表示只保留最新版本。

    Returns:
        按 ``text`` / ``image`` 分组的执行结果，包含状态、耗时与 fragment 数量变化。
    """
    if not Path(path).is_dir():
        # 存储目录尚未创建时直接返回，避免维护命令顺带建出空库目录。
        return {"text": {"status": "missing"}, "image": {"status": "missing"}}
    db = lancedb.connect(path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        names = set(db.table_names())
    results: dict[str, dict] = {}
    for label, name in (("text", _text_table_name(kb_id)), ("image", _image_table_name(kb_id))):
        if name not in names:
            results[label] = {"status": "missing"}
            continue
        before = _data_file_count(path, name)
        started = time.perf_counter()
        try:
            _optimize(db.open_table(name), retention_days)
        except Exception as exc:  # noqa: BLE001 - 单表失败不应阻断另一张表
            results[label] = {"status": "error", "error": str(exc)}
            continue
        results[label] = {
            "status": "optimized",
            "seconds": round(time.perf_counter() - started, 3),
            "files_before": before,
            "files_after": _data_file_count(path, name),
        }
    return results


class VectorStore:
    def __init__(self, path: str, kb_id: str, dim: int):
        Path(path).mkdir(parents=True, exist_ok=True)
        self._db = lancedb.connect(path)
        self._name = _text_table_name(kb_id)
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

    def optimize(self, retention_days: int) -> None:
        """合并文本向量表的小文件，并按保留期清理历史版本。

        Args:
            retention_days: 历史版本保留天数；0 表示只保留最新版本。
        """
        _optimize(self._table, retention_days)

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
        self._name = _image_table_name(kb_id)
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

    def optimize(self, retention_days: int) -> None:
        """合并图片向量表的小文件，并按保留期清理历史版本。

        Args:
            retention_days: 历史版本保留天数；0 表示只保留最新版本。
        """
        _optimize(self._table, retention_days)

    def search(self, vector: list[float], limit: int) -> list[dict]:
        """按余弦距离召回图片，调用方依据引用文档做权限与目录过滤。"""
        return self._table.search(vector).metric("cosine").limit(limit).to_list()
