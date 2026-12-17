"""模型运行时状态持久化：安装进度、下载进度、运行状态。

状态独立于注册表（注册表描述配置，本表描述运行时），存放在同一个 meta.db 中，
供 Web / API 观测本地模型的安装、下载与启停过程。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    """返回当前 UTC 时间的 ISO 字符串，与 state 模块保持一致。"""
    return datetime.now(timezone.utc).isoformat()


# 全局 local-models extra 的安装状态用一个固定 profile_id 占位。
GLOBAL_INSTALL_KEY = "__local_extra__"

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_runtime (
    profile_id TEXT PRIMARY KEY,
    install_status TEXT NOT NULL DEFAULT 'idle',
    download_progress INTEGER NOT NULL DEFAULT 0,
    download_total INTEGER NOT NULL DEFAULT 0,
    download_bytes INTEGER NOT NULL DEFAULT 0,
    download_total_bytes INTEGER NOT NULL DEFAULT 0,
    download_speed REAL NOT NULL DEFAULT 0,
    download_eta_seconds REAL,
    runtime_status TEXT NOT NULL DEFAULT 'stopped',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""

INSTALL_STATUSES = {"idle", "installing", "installed", "failed"}
RUNTIME_STATUSES = {"stopped", "starting", "running", "unhealthy"}


class ModelRuntimeStore:
    """模型运行时状态的读写封装。"""

    def __init__(self, sqlite_path: str | Path) -> None:
        """打开模型状态数据库并执行幂等建表。"""
        self._path = str(Path(sqlite_path).expanduser())
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(model_runtime)")}
        for column, ddl in (
            ("download_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("download_total_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ("download_speed", "REAL NOT NULL DEFAULT 0"),
            ("download_eta_seconds", "REAL"),
        ):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE model_runtime ADD COLUMN {column} {ddl}")
        self._conn.commit()

    def close(self) -> None:
        """关闭当前线程持有的连接。"""
        self._conn.close()

    def get(self, profile_id: str) -> dict | None:
        """读取单个 profile 或全局安装占位的状态。"""
        row = self._conn.execute(
            "SELECT * FROM model_runtime WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        return dict(row) if row else None

    def all(self) -> list[dict]:
        """按 profile_id 列出全部运行时状态。"""
        rows = self._conn.execute("SELECT * FROM model_runtime ORDER BY profile_id").fetchall()
        return [dict(row) for row in rows]

    def set(self, profile_id: str, **fields) -> None:
        """写入或覆盖一个 profile 的运行时状态字段。"""
        allowed = {
            "install_status",
            "download_progress",
            "download_total",
            "download_bytes",
            "download_total_bytes",
            "download_speed",
            "download_eta_seconds",
            "runtime_status",
            "last_error",
        }
        clean = {key: value for key, value in fields.items() if key in allowed}
        if not clean:
            return
        clean["updated_at"] = now_iso()
        columns = ", ".join(clean.keys())
        placeholders = ", ".join("?" for _ in clean)
        updates = ", ".join(f"{key} = excluded.{key}" for key in clean)
        self._conn.execute(
            f"INSERT INTO model_runtime (profile_id, {columns}) VALUES (?, {placeholders})"
            f" ON CONFLICT(profile_id) DO UPDATE SET {updates}",
            (profile_id, *clean.values()),
        )
        self._conn.commit()

    def delete(self, profile_id: str) -> None:
        """删除已移除 profile 的运行时状态。"""
        self._conn.execute("DELETE FROM model_runtime WHERE profile_id = ?", (profile_id,))
        self._conn.commit()
