"""黑板存储：让异构 Worker 在开始前读入、完成后写出共享数据契约。

黑板使用独立 SQLite 表实现，与索引元数据共用同一个数据库文件，便于备份。
同一 ``(run_id, key)`` 允许并存多个版本，写入租约带过期时间，冲突通过
``blackboard_conflict`` 登记后由调度 Agent 或人工仲裁。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..common import iso_after, new_ulid, now_iso

CONTENT_TYPES = ("markdown", "json", "sql", "diff", "text")
READ_SCOPES = ("run", "global")
ENTRY_STATUSES = ("draft", "ready", "superseded", "conflict")
RESOLUTIONS = ("pending", "auto_merged", "human_decided", "rolled_back")


def _entry_dict(row: sqlite3.Row) -> dict[str, Any]:
    """把黑板条目行转换为 JSON 可序列化字典。

    Args:
        row: 查询 ``blackboard_entry`` 得到的行。

    Returns:
        仅包含对外字段的字典。
    """
    return {
        "entry_id": row["entry_id"],
        "run_id": row["run_id"],
        "key": row["key"],
        "version": row["version"],
        "status": row["status"],
        "content_type": row["content_type"],
        "read_scope": row["read_scope"],
        "writer_agent": row["writer_agent"],
        "writer_task": row["writer_task"],
        "content": row["content"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _conflict_dict(row: sqlite3.Row) -> dict[str, Any]:
    """把冲突记录行转换为字典，并把版本 JSON 还原为列表。

    Args:
        row: 查询 ``blackboard_conflict`` 得到的行。

    Returns:
        包含 conflict_id、versions 与处理状态的字典。
    """
    item = dict(row)
    item["versions"] = json.loads(item.pop("versions") or "[]")
    return item


class BlackboardStore:
    """基于 SQLite WAL 的黑板读写入口，每次操作使用独立连接。"""

    def __init__(self, path: str | Path):
        """创建黑板表并保存数据库路径。

        Args:
            path: 与索引元数据共用的 SQLite 文件路径。
        """
        self.path = str(Path(path))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """提供短生命周期连接，写操作立即加锁避免并发写入版本冲突。

        Args:
            write: 为真时开启 ``BEGIN IMMEDIATE`` 写事务。

        Yields:
            已设置行工厂和忙等待的 SQLite 连接。
        """
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        """创建黑板条目、访问记录、租约与冲突表。"""
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS blackboard_entry (
                    entry_id       TEXT PRIMARY KEY,
                    run_id         TEXT NOT NULL,
                    key            TEXT NOT NULL,
                    writer_agent   TEXT NOT NULL,
                    writer_task    TEXT NOT NULL,
                    content        TEXT NOT NULL,
                    content_type   TEXT NOT NULL DEFAULT 'markdown',
                    version        INTEGER NOT NULL DEFAULT 1,
                    status         TEXT NOT NULL DEFAULT 'ready',
                    read_scope     TEXT NOT NULL DEFAULT 'run',
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL,
                    UNIQUE (run_id, key, version)
                );
                CREATE TABLE IF NOT EXISTS blackboard_access (
                    access_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id     TEXT NOT NULL REFERENCES blackboard_entry(entry_id) ON DELETE CASCADE,
                    agent_id     TEXT NOT NULL,
                    task_id      TEXT NOT NULL,
                    access_type  TEXT NOT NULL CHECK (access_type IN ('read','write')),
                    read_version INTEGER,
                    accessed_at  TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS blackboard_lease (
                    key          TEXT NOT NULL,
                    run_id       TEXT NOT NULL,
                    holder_agent TEXT NOT NULL,
                    acquired_at  TEXT NOT NULL,
                    expires_at   TEXT NOT NULL,
                    PRIMARY KEY (run_id, key)
                );
                CREATE TABLE IF NOT EXISTS blackboard_conflict (
                    conflict_id  INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id       TEXT NOT NULL,
                    key          TEXT NOT NULL,
                    versions     TEXT NOT NULL,
                    diff_summary TEXT,
                    resolution   TEXT NOT NULL DEFAULT 'pending',
                    decided_by   TEXT,
                    decided_at   TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_bb_run_key
                    ON blackboard_entry(run_id, key, version DESC);
                CREATE INDEX IF NOT EXISTS idx_bb_writer
                    ON blackboard_entry(writer_agent, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bb_status
                    ON blackboard_entry(run_id, status);
                CREATE INDEX IF NOT EXISTS idx_acc_entry
                    ON blackboard_access(entry_id, access_type);
                CREATE INDEX IF NOT EXISTS idx_lease_holder
                    ON blackboard_lease(run_id, holder_agent);
                """
            )

    def write(
        self,
        run_id: str,
        key: str,
        content: str,
        writer_agent: str,
        writer_task: str,
        content_type: str = "markdown",
        read_scope: str = "run",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """写入一个新版本；版本号递增，旧版本被标记为 superseded。

        当传入 ``expected_version`` 且与最新版本不一致时，不会覆盖旧内容，
        而是把新条目标记为 ``conflict`` 并登记冲突记录，等待仲裁。

        Args:
            run_id: 一次调度会话标识。
            key: 逻辑键，例如 ``schema.oms_order``。
            content: 正文，Markdown / JSON / SQL 等。
            writer_agent: 写入者 agent_id。
            writer_task: 来源任务 ID。
            content_type: 正文类型，取值见 ``CONTENT_TYPES``。
            read_scope: ``run`` 仅本次调度可见，``global`` 跨调度持久。
            expected_version: 调用方基于的版本号；不一致时登记冲突。

        Returns:
            包含 ``entry``、``conflict_id`` 与 ``latest_version`` 的字典。

        Raises:
            ValueError: 参数非法、key 被其他 Agent 租用或版本冲突。
        """
        self._require(run_id, "run_id")
        self._require(key, "key")
        self._require(writer_agent, "writer_agent")
        self._require(writer_task, "writer_task")
        if content_type not in CONTENT_TYPES:
            raise ValueError(f"content_type 必须是 {CONTENT_TYPES} 之一")
        if read_scope not in READ_SCOPES:
            raise ValueError(f"read_scope 必须是 {READ_SCOPES} 之一")

        now = now_iso()
        with self._connection(write=True) as conn:
            lease = conn.execute(
                "SELECT * FROM blackboard_lease WHERE run_id=? AND key=?",
                (run_id, key),
            ).fetchone()
            if lease and lease["expires_at"] > now and lease["holder_agent"] != writer_agent:
                raise ValueError(
                    f"黑板 key {key} 正被 {lease['holder_agent']} 租用至 {lease['expires_at']}"
                )
            if lease and lease["expires_at"] <= now:
                conn.execute("DELETE FROM blackboard_lease WHERE run_id=? AND key=?", (run_id, key))

            latest = conn.execute(
                "SELECT version FROM blackboard_entry WHERE run_id=? AND key=? "
                "ORDER BY version DESC LIMIT 1",
                (run_id, key),
            ).fetchone()
            latest_version = latest["version"] if latest else 0
            version = latest_version + 1
            entry_id = new_ulid()
            conflict_id: int | None = None
            status = "ready"

            if expected_version is not None and expected_version != latest_version:
                status = "conflict"
                conn.execute(
                    "UPDATE blackboard_entry SET status='conflict', updated_at=? "
                    "WHERE run_id=? AND key=? AND version=?",
                    (now, run_id, key, latest_version),
                )
                cursor = conn.execute(
                    "INSERT INTO blackboard_conflict "
                    "(run_id, key, versions, diff_summary, resolution) VALUES (?, ?, ?, ?, 'pending')",
                    (
                        run_id,
                        key,
                        json.dumps([latest_version, version]),
                        f"期望基于 v{expected_version}，实际最新为 v{latest_version}",
                    ),
                )
                conflict_id = int(cursor.lastrowid)

            conn.execute(
                "INSERT INTO blackboard_entry "
                "(entry_id, run_id, key, writer_agent, writer_task, content, content_type, "
                " version, status, read_scope, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    run_id,
                    key,
                    writer_agent,
                    writer_task,
                    content,
                    content_type,
                    version,
                    status,
                    read_scope,
                    now,
                    now,
                ),
            )
            if conflict_id is None:
                conn.execute(
                    "UPDATE blackboard_entry SET status='superseded', updated_at=? "
                    "WHERE run_id=? AND key=? AND version<? AND status='ready'",
                    (now, run_id, key, version),
                )
            conn.execute(
                "INSERT INTO blackboard_access "
                "(entry_id, agent_id, task_id, access_type, read_version, accessed_at) "
                "VALUES (?, ?, ?, 'write', NULL, ?)",
                (entry_id, writer_agent, writer_task, now),
            )
            row = conn.execute(
                "SELECT * FROM blackboard_entry WHERE entry_id=?", (entry_id,)
            ).fetchone()

        return {
            "entry": _entry_dict(row),
            "conflict_id": conflict_id,
            "latest_version": version,
        }

    def read(
        self,
        run_id: str,
        key: str,
        agent_id: str = "unknown",
        task_id: str = "",
        version: int | None = None,
    ) -> dict[str, Any]:
        """读取指定版本或最新版本，并记录谁在何时读到了第几版。

        Args:
            run_id: 调度会话标识。
            key: 逻辑键。
            agent_id: 读取者 agent_id。
            task_id: 读取者任务 ID。
            version: 指定版本；为 None 时读取最新版本。

        Returns:
            条目内容，并附带 ``latest_version`` 与 ``outdated`` 标记。

        Raises:
            KeyError: 指定 key 或版本不存在。
        """
        self._require(run_id, "run_id")
        self._require(key, "key")
        now = now_iso()
        with self._connection(write=True) as conn:
            latest = conn.execute(
                "SELECT version FROM blackboard_entry WHERE run_id=? AND key=? "
                "AND status<>'superseded' ORDER BY version DESC LIMIT 1",
                (run_id, key),
            ).fetchone()
            if latest is None:
                latest = conn.execute(
                    "SELECT version FROM blackboard_entry WHERE run_id=? AND key=? "
                    "ORDER BY version DESC LIMIT 1",
                    (run_id, key),
                ).fetchone()
            if latest is None:
                raise KeyError(f"黑板中不存在 {run_id}/{key}")
            target_version = version if version is not None else latest["version"]
            row = conn.execute(
                "SELECT * FROM blackboard_entry WHERE run_id=? AND key=? AND version=?",
                (run_id, key, target_version),
            ).fetchone()
            if row is None:
                raise KeyError(f"黑板 {run_id}/{key} 不存在版本 v{target_version}")
            conn.execute(
                "INSERT INTO blackboard_access "
                "(entry_id, agent_id, task_id, access_type, read_version, accessed_at) "
                "VALUES (?, ?, ?, 'read', ?, ?)",
                (row["entry_id"], agent_id, task_id, target_version, now),
            )
            result = _entry_dict(row)

        result["latest_version"] = latest["version"]
        result["outdated"] = target_version < latest["version"]
        return result

    def acquire_lease(
        self,
        run_id: str,
        key: str,
        holder_agent: str,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """获取或续期写入租约；已过期的租约会被自动清理。

        Args:
            run_id: 调度会话标识。
            key: 逻辑键。
            holder_agent: 租用者 agent_id。
            ttl_seconds: 租约有效期，超时后其他 Agent 可接管。

        Returns:
            包含 ``run_id``、``key``、``holder_agent`` 与 ``expires_at`` 的字典。

        Raises:
            ValueError: key 正被其他 Agent 持有且未过期。
        """
        self._require(run_id, "run_id")
        self._require(key, "key")
        self._require(holder_agent, "holder_agent")
        now = now_iso()
        expires_at = iso_after(max(ttl_seconds, 0))
        with self._connection(write=True) as conn:
            conn.execute(
                "DELETE FROM blackboard_lease WHERE run_id=? AND key=? AND expires_at<=?",
                (run_id, key, now),
            )
            row = conn.execute(
                "SELECT * FROM blackboard_lease WHERE run_id=? AND key=?",
                (run_id, key),
            ).fetchone()
            if row and row["holder_agent"] != holder_agent:
                raise ValueError(
                    f"黑板 key {key} 正被 {row['holder_agent']} 租用至 {row['expires_at']}"
                )
            conn.execute(
                "INSERT INTO blackboard_lease "
                "(run_id, key, holder_agent, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, key) DO UPDATE SET "
                "holder_agent=excluded.holder_agent, acquired_at=excluded.acquired_at, "
                "expires_at=excluded.expires_at",
                (run_id, key, holder_agent, now, expires_at),
            )
        return {
            "run_id": run_id,
            "key": key,
            "holder_agent": holder_agent,
            "expires_at": expires_at,
        }

    def release_lease(self, run_id: str, key: str, holder_agent: str) -> dict[str, Any]:
        """释放自己持有的租约；释放他人租约不会产生副作用。

        Args:
            run_id: 调度会话标识。
            key: 逻辑键。
            holder_agent: 租用者 agent_id。

        Returns:
            包含 ``released`` 布尔值的字典。
        """
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                "DELETE FROM blackboard_lease WHERE run_id=? AND key=? AND holder_agent=?",
                (run_id, key, holder_agent),
            )
            released = cursor.rowcount > 0
        return {"run_id": run_id, "key": key, "holder_agent": holder_agent, "released": released}

    def list_entries(
        self,
        run_id: str | None = None,
        key: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按版本倒序列出黑板条目，可按调度会话与逻辑键过滤。

        Args:
            run_id: 调度会话标识；为 None 时跨会话查询。
            key: 逻辑键；为 None 时返回全部。
            limit: 最大返回条数。

        Returns:
            条目字典列表。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        if key:
            clauses.append("key=?")
            params.append(key)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(limit, 1))
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM blackboard_entry {where} ORDER BY created_at DESC, version DESC LIMIT ?",
                params,
            ).fetchall()
        return [_entry_dict(row) for row in rows]

    def list_conflicts(
        self,
        run_id: str | None = None,
        resolution: str = "pending",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出待仲裁或历史冲突记录。

        Args:
            run_id: 调度会话标识；为 None 时跨会话查询。
            resolution: 冲突状态过滤，默认只看 ``pending``。
            limit: 最大返回条数。

        Returns:
            冲突字典列表。
        """
        clauses = ["resolution=?"]
        params: list[Any] = [resolution]
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        params.append(max(limit, 1))
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM blackboard_conflict WHERE {' AND '.join(clauses)} "
                "ORDER BY conflict_id DESC LIMIT ?",
                params,
            ).fetchall()
        return [_conflict_dict(row) for row in rows]

    def resolve_conflict(
        self,
        conflict_id: int,
        resolution: str,
        decided_by: str,
        chosen_version: int | None = None,
    ) -> dict[str, Any]:
        """登记冲突处理结果；指定版本时把它恢复为 ready，其余版本标记 superseded。

        Args:
            conflict_id: 冲突记录主键。
            resolution: ``auto_merged``、``human_decided`` 或 ``rolled_back``。
            decided_by: 仲裁者标识，例如调度 Agent 或人工。
            chosen_version: 选定的版本号；``rolled_back`` 时可为空。

        Returns:
            更新后的冲突记录。

        Raises:
            ValueError: resolution 非法。
            KeyError: 冲突记录不存在。
        """
        if resolution not in RESOLUTIONS or resolution == "pending":
            raise ValueError(f"resolution 必须是 {RESOLUTIONS[1:]} 之一")
        now = now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM blackboard_conflict WHERE conflict_id=?", (conflict_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"冲突记录不存在：{conflict_id}")
            conn.execute(
                "UPDATE blackboard_conflict SET resolution=?, decided_by=?, decided_at=? "
                "WHERE conflict_id=?",
                (resolution, decided_by, now, conflict_id),
            )
            if chosen_version is not None:
                conn.execute(
                    "UPDATE blackboard_entry SET status='superseded', updated_at=? "
                    "WHERE run_id=? AND key=? AND version<>? AND status='conflict'",
                    (now, row["run_id"], row["key"], chosen_version),
                )
                conn.execute(
                    "UPDATE blackboard_entry SET status='ready', updated_at=? "
                    "WHERE run_id=? AND key=? AND version=?",
                    (now, row["run_id"], row["key"], chosen_version),
                )
            elif resolution == "rolled_back":
                conn.execute(
                    "UPDATE blackboard_entry SET status='superseded', updated_at=? "
                    "WHERE run_id=? AND key=? AND status='conflict'",
                    (now, row["run_id"], row["key"]),
                )
            updated = conn.execute(
                "SELECT * FROM blackboard_conflict WHERE conflict_id=?", (conflict_id,)
            ).fetchone()
        return _conflict_dict(updated)

    @staticmethod
    def _require(value: str, name: str) -> None:
        """校验必填字符串非空。

        Args:
            value: 待校验值。
            name: 参数名，用于错误信息。

        Raises:
            ValueError: 值为空。
        """
        if not value or not str(value).strip():
            raise ValueError(f"{name} 不能为空")
