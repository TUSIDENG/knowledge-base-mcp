"""索引自动化所需的 SQLite 持久化队列与按 ref 状态。"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..common import now_iso

JOB_STATUSES = ("queued", "running", "retry_wait", "succeeded", "failed")
ACTIVE_STATUSES = ("queued", "running", "retry_wait")
MODEL_JOB_TYPES = ("runtime_install", "model_download")
MAINTENANCE_JOB_TYPE = "maintenance"
JOB_SCOPES = ("knowledge", "model")


def _job_dict(row: sqlite3.Row) -> dict[str, Any]:
    """把 SQLite 任务行转换为 JSON 可序列化字典。

    除原始字段外补出派生的 ``scope``：模型运行库安装与模型下载归为 ``model``，
    其余归为 ``knowledge``，供任务列表按作用域区分与过滤。

    Args:
        row: 任务表查询结果行。

    Returns:
        可直接序列化的任务字典。
    """
    job = dict(row)
    job["full"] = bool(job["full"])
    job["report"] = json.loads(job.pop("report_json") or "{}")
    job["deduplicated"] = False
    job["scope"] = "model" if job.get("job_type") in MODEL_JOB_TYPES else "knowledge"
    return job


class AutomationStore:
    """用独立表持久化索引任务；每次操作使用独立连接以支持跨线程调用。"""

    def __init__(self, path: str | Path):
        """初始化自动化数据库表，但不保留可跨线程共享的连接。

        Args:
            path: 与索引元数据共用的 SQLite 文件路径。
        """
        self.path = str(Path(path))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """提供短生命周期连接，写事务立即加锁避免通知竞争产生重复任务。

        Args:
            write: 为真时开启 `BEGIN IMMEDIATE` 写事务。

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
        """创建任务和自动化状态表，保留 P0/P1 已有表不变。"""
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS automation_jobs (
                    job_id TEXT PRIMARY KEY,
                    kb_id TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    full INTEGER NOT NULL DEFAULT 0,
                    observed_rev TEXT,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    next_retry_at REAL,
                    lease_owner TEXT,
                    lease_expires_at REAL,
                    error TEXT,
                    dedupe_key TEXT NOT NULL,
                    report_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS automation_jobs_active
                    ON automation_jobs(kb_id, ref, status, next_retry_at);
                CREATE INDEX IF NOT EXISTS automation_jobs_created
                    ON automation_jobs(created_at DESC);
                CREATE TABLE IF NOT EXISTS automation_state (
                    kb_id TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    observed_rev TEXT,
                    indexed_rev TEXT,
                    dirty INTEGER NOT NULL DEFAULT 0,
                    waiting_commit INTEGER NOT NULL DEFAULT 0,
                    dirty_paths_json TEXT NOT NULL DEFAULT '[]',
                    content_fingerprint TEXT,
                    last_error TEXT,
                    last_reconciled_at TEXT,
                    last_success_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kb_id, ref)
                );
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(automation_jobs)")}
            if "job_type" not in columns:
                conn.execute("ALTER TABLE automation_jobs ADD COLUMN job_type TEXT NOT NULL DEFAULT 'reindex'")

    @staticmethod
    def _ensure_state(conn: sqlite3.Connection, kb_id: str, ref: str, now: str) -> None:
        """确保按知识库和 ref 的状态行存在。

        Args:
            conn: 当前事务连接。
            kb_id: 知识库标识。
            ref: 已登记的 Git ref 或文件系统 ref。
            now: ISO 格式时间。
        """
        conn.execute(
            """
            INSERT OR IGNORE INTO automation_state (kb_id, ref, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (kb_id, ref, now, now),
        )

    def enqueue(
        self,
        kb_id: str,
        ref: str,
        full: bool = False,
        observed_rev: str | None = None,
        source: str = "manual",
        max_attempts: int = 3,
        content_fingerprint: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """幂等入队，并把未开始任务推进到最新观察版本。

        Args:
            kb_id: 知识库标识。
            ref: 允许索引的 ref。
            full: 是否要求全量重建；可把未开始增量任务升级为全量任务。
            observed_rev: 通知方观察到的提交哈希或内容指纹。
            source: 事件来源，如 watcher、git-object、manual。
            max_attempts: 包括首次执行在内的最大尝试次数。
            content_fingerprint: watcher 最近一次稳定的内容指纹。
            force: 为真时忽略“该版本已索引完成”的短路，人工点击必须产生可观察的任务；
                watcher / hook 等自动通知保持默认 False，避免重复入队。

        Returns:
            已创建或去重命中的任务；`deduplicated` 表明是否复用任务。
        """
        now = time.time()
        stamp = now_iso()
        dedupe_key = f"reindex:{kb_id}:{ref}"
        with self._connection(write=True) as conn:
            self._ensure_state(conn, kb_id, ref, stamp)
            conn.execute(
                """
                UPDATE automation_state
                SET observed_rev = COALESCE(?, observed_rev),
                    content_fingerprint = COALESCE(?, content_fingerprint),
                    updated_at = ?
                WHERE kb_id = ? AND ref = ?
                """,
                (observed_rev, content_fingerprint, stamp, kb_id, ref),
            )
            if not full and observed_rev and not force:
                current = conn.execute(
                    "SELECT indexed_rev FROM automation_state WHERE kb_id = ? AND ref = ?",
                    (kb_id, ref),
                ).fetchone()
                if current and current["indexed_rev"] == observed_rev:
                    row = conn.execute(
                        """
                        SELECT * FROM automation_jobs
                        WHERE kb_id = ? AND ref = ? AND observed_rev = ? AND status = 'succeeded'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (kb_id, ref, observed_rev),
                    ).fetchone()
                    if row:
                        job = _job_dict(row)
                        job["deduplicated"] = True
                        return job
                    return {
                        "job_id": None,
                        "kb_id": kb_id,
                        "ref": ref,
                        "full": False,
                        "observed_rev": observed_rev,
                        "source": source,
                        "status": "succeeded",
                        "attempt": 0,
                        "dedupe_key": dedupe_key,
                        "deduplicated": True,
                    }

            running = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE dedupe_key = ? AND status = 'running' ORDER BY created_at LIMIT 1
                """,
                (dedupe_key,),
            ).fetchone()
            if running and running["observed_rev"] == observed_rev and int(full) <= running["full"]:
                job = _job_dict(running)
                job["deduplicated"] = True
                return job

            row = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE dedupe_key = ? AND status IN ('queued', 'retry_wait')
                ORDER BY created_at LIMIT 1
                """,
                (dedupe_key,),
            ).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE automation_jobs
                    SET observed_rev = COALESCE(?, observed_rev), full = MAX(full, ?),
                        source = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (observed_rev, int(full), source, stamp, row["job_id"]),
                )
                job = _job_dict(
                    conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
                )
                job["deduplicated"] = True
                return job

            if source in {"watcher", "reconcile"} and not full and observed_rev:
                failed = conn.execute(
                    """
                    SELECT * FROM automation_jobs
                    WHERE dedupe_key = ? AND observed_rev = ? AND status = 'failed'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (dedupe_key, observed_rev),
                ).fetchone()
                if failed:
                    job = _job_dict(failed)
                    job["deduplicated"] = True
                    return job

            job_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO automation_jobs (
                    job_id, kb_id, ref, full, observed_rev, source, status, max_attempts,
                    next_retry_at, dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kb_id,
                    ref,
                    int(full),
                    observed_rev,
                    source,
                    max_attempts,
                    now,
                    dedupe_key,
                    stamp,
                    stamp,
                ),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def enqueue_model(
        self,
        job_type: str,
        ref: str,
        source: str = "web",
        max_attempts: int = 2,
    ) -> dict[str, Any]:
        """入队模型运行时任务（安装 / 下载），按类型与 ref 去重。

        Args:
            job_type: 任务类型，如 runtime_install、model_download。
            ref: 对 model_download 为 profile_id；对 runtime_install 固定为空串。
            source: 触发来源。
            max_attempts: 最大尝试次数。

        Returns:
            已创建或去重命中的任务。
        """
        now = time.time()
        stamp = now_iso()
        dedupe_key = f"{job_type}:{ref}"
        with self._connection(write=True) as conn:
            active = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE dedupe_key = ? AND status IN ('queued', 'running', 'retry_wait')
                ORDER BY created_at LIMIT 1
                """,
                (dedupe_key,),
            ).fetchone()
            if active:
                job = _job_dict(active)
                job["deduplicated"] = True
                return job
            job_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO automation_jobs (
                    job_id, kb_id, ref, full, job_type, source, status, max_attempts,
                    next_retry_at, dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, 0, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (job_id, "", ref, job_type, source, max_attempts, now, dedupe_key, stamp, stamp),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def enqueue_maintenance(
        self,
        kb_id: str,
        ref: str,
        source: str = "index",
        max_attempts: int = 2,
    ) -> dict[str, Any]:
        """入队向量表维护任务，按知识库与 ref 去重。

        索引收尾只调用本方法排队，由后台 worker 异步执行 optimize；同一知识库已有
        排队或运行中的维护任务时直接复用，避免连续索引产生重复 compaction。

        Args:
            kb_id: 知识库标识。
            ref: 主索引 ref。
            source: 触发来源，默认为索引收尾。
            max_attempts: 最大尝试次数。

        Returns:
            新任务或去重命中的活动任务。
        """
        now = time.time()
        stamp = now_iso()
        dedupe_key = f"{MAINTENANCE_JOB_TYPE}:{kb_id}:{ref}"
        with self._connection(write=True) as conn:
            active = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE dedupe_key = ? AND status IN ('queued', 'running', 'retry_wait')
                ORDER BY created_at LIMIT 1
                """,
                (dedupe_key,),
            ).fetchone()
            if active:
                job = _job_dict(active)
                job["deduplicated"] = True
                return job
            job_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO automation_jobs (
                    job_id, kb_id, ref, full, job_type, source, status, max_attempts,
                    next_retry_at, dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, 0, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kb_id,
                    ref,
                    MAINTENANCE_JOB_TYPE,
                    source,
                    max_attempts,
                    now,
                    dedupe_key,
                    stamp,
                    stamp,
                ),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def list_jobs(
        self,
        kb_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        """按创建时间倒序列出持久化任务，供 CLI 与管理 API 查询。

        Args:
            kb_id: 可选知识库过滤条件。
            status: 可选状态过滤条件。
            limit: 最大返回数量，限制在 1 到 500。
            scope: 可选作用域过滤，``knowledge`` 只看索引任务，``model`` 只看模型运行库与下载任务。

        Returns:
            任务字典列表，每项附带派生字段 ``scope``。

        Raises:
            ValueError: 状态或作用域不是已知取值。
        """
        if status is not None and status not in JOB_STATUSES:
            raise ValueError(f"未知任务状态：{status}")
        if scope is not None and scope not in JOB_SCOPES:
            raise ValueError(f"未知任务作用域：{scope}")
        limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if kb_id:
            clauses.append("kb_id = ?")
            params.append(kb_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if scope == "model":
            clauses.append(f"job_type IN ({','.join('?' * len(MODEL_JOB_TYPES))})")
            params.extend(MODEL_JOB_TYPES)
        elif scope == "knowledge":
            clauses.append(f"job_type NOT IN ({','.join('?' * len(MODEL_JOB_TYPES))})")
            params.extend(MODEL_JOB_TYPES)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM automation_jobs{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [_job_dict(row) for row in rows]

    def get_job(self, job_id: str) -> dict[str, Any]:
        """读取单个任务，不存在时给出可供 API 转换的键错误。

        Args:
            job_id: 任务标识。

        Returns:
            完整任务状态。

        Raises:
            KeyError: 任务不存在。
        """
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"未知索引任务：{job_id}")
        return _job_dict(row)

    def recover_expired(self, now: float | None = None) -> int:
        """回收过期 running 租约，使服务重启后任务可以重放。

        Args:
            now: 当前 Unix 时间，默认取系统时间。

        Returns:
            恢复为 queued 的任务数量。
        """
        current = time.time() if now is None else now
        stamp = now_iso()
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                """
                UPDATE automation_jobs
                SET status = 'queued', next_retry_at = ?, lease_owner = NULL,
                    lease_expires_at = NULL, error = '执行租约已过期，任务已回收', updated_at = ?
                WHERE status = 'running' AND lease_expires_at <= ?
                """,
                (current, stamp, current),
            )
            return cursor.rowcount

    def claim_next(self, owner: str, lease_seconds: float = 60.0) -> dict[str, Any] | None:
        """原子领取一个到期任务并递增尝试次数。

        Args:
            owner: 当前后台 worker 的租约标识。
            lease_seconds: 执行租约时长。

        Returns:
            新 running 任务；没有可执行任务时返回 None。
        """
        now = time.time()
        stamp = now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                """
                UPDATE automation_jobs
                SET status = 'queued', next_retry_at = ?, lease_owner = NULL,
                    lease_expires_at = NULL, error = '执行租约已过期，任务已回收', updated_at = ?
                WHERE status = 'running' AND lease_expires_at <= ?
                """,
                (now, stamp, now),
            )
            row = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE status IN ('queued', 'retry_wait') AND next_retry_at <= ?
                ORDER BY next_retry_at, created_at, rowid LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE automation_jobs
                SET status = 'running', attempt = attempt + 1, lease_owner = ?, lease_expires_at = ?,
                    started_at = COALESCE(started_at, ?), finished_at = NULL, error = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (owner, now + lease_seconds, stamp, stamp, row["job_id"]),
            )
            claimed = conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
            return _job_dict(claimed)

    def mark_succeeded(
        self,
        job_id: str,
        owner: str,
        indexed_rev: str | None,
        report: dict[str, Any],
        advance_state: bool = True,
    ) -> dict[str, Any]:
        """在任务成功后标记状态，并按需推进该任务观察到的版本。

        Args:
            job_id: 任务标识。
            owner: 持有执行租约的 worker。
            indexed_rev: 已成功索引的提交哈希或内容指纹。
            report: `IndexReport` 或维护报告的序列化结果。
            advance_state: 为假时不改写 ``automation_state``，用于维护任务，
                避免把“最后一次索引成功时间”错误地刷新。

        Returns:
            更新后的任务。

        Raises:
            ValueError: 任务不再由该 worker 持有。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or row["status"] != "running" or row["lease_owner"] != owner:
                raise ValueError(f"任务 {job_id} 的执行租约已失效")
            conn.execute(
                """
                UPDATE automation_jobs
                SET status = 'succeeded', lease_owner = NULL, lease_expires_at = NULL,
                    next_retry_at = NULL, error = NULL, report_json = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (json.dumps(report, ensure_ascii=False), stamp, stamp, job_id),
            )
            if not advance_state:
                return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())
            self._ensure_state(conn, row["kb_id"], row["ref"], stamp)
            conn.execute(
                """
                UPDATE automation_state
                SET indexed_rev = COALESCE(?, indexed_rev), last_error = NULL,
                    last_success_at = ?, updated_at = ?
                WHERE kb_id = ? AND ref = ?
                """,
                (indexed_rev, stamp, stamp, row["kb_id"], row["ref"]),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def mark_failed(
        self,
        job_id: str,
        owner: str,
        error: str,
        retry_base: float = 2.0,
        advance_state: bool = True,
    ) -> dict[str, Any]:
        """按指数退避重试失败任务，达到次数后进入 failed。

        Args:
            job_id: 任务标识。
            owner: 持有执行租约的 worker。
            error: 最近一次执行错误。
            retry_base: 首次重试的退避秒数。
            advance_state: 为假时不再写入 ``automation_state.last_error``，用于维护任务，
                避免把向量维护失败误报成索引失败。

        Returns:
            更新后的 retry_wait 或 failed 任务。
        """
        now = time.time()
        stamp = now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or row["status"] != "running" or row["lease_owner"] != owner:
                raise ValueError(f"任务 {job_id} 的执行租约已失效")
            retryable = row["attempt"] < row["max_attempts"]
            status = "retry_wait" if retryable else "failed"
            next_retry = now + retry_base * (2 ** max(0, row["attempt"] - 1)) if retryable else None
            conn.execute(
                """
                UPDATE automation_jobs
                SET status = ?, next_retry_at = ?, lease_owner = NULL, lease_expires_at = NULL,
                    error = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (status, next_retry, error, None if retryable else stamp, stamp, job_id),
            )
            if not advance_state:
                return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())
            self._ensure_state(conn, row["kb_id"], row["ref"], stamp)
            conn.execute(
                """
                UPDATE automation_state SET last_error = ?, updated_at = ? WHERE kb_id = ? AND ref = ?
                """,
                (error, stamp, row["kb_id"], row["ref"]),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def retry(self, job_id: str) -> dict[str, Any]:
        """把失败任务重新置为 queued，并清空旧尝试计数。

        Args:
            job_id: failed 或 retry_wait 任务标识。

        Returns:
            可执行任务；若已有同键活动任务则返回该去重任务。

        Raises:
            ValueError: 当前状态不允许手工重试。
        """
        now = time.time()
        stamp = now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"未知索引任务：{job_id}")
            if row["status"] not in {"failed", "retry_wait"}:
                raise ValueError(f"只有 failed 或 retry_wait 任务可重试，当前为 {row['status']}")
            active = conn.execute(
                """
                SELECT * FROM automation_jobs
                WHERE dedupe_key = ? AND job_id != ? AND status IN ('queued', 'running', 'retry_wait')
                ORDER BY created_at LIMIT 1
                """,
                (row["dedupe_key"], job_id),
            ).fetchone()
            if active:
                job = _job_dict(active)
                job["deduplicated"] = True
                return job
            conn.execute(
                """
                UPDATE automation_jobs
                SET status = 'queued', attempt = 0, next_retry_at = ?, lease_owner = NULL,
                    lease_expires_at = NULL, error = NULL, report_json = '{}', started_at = NULL,
                    finished_at = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (now, stamp, job_id),
            )
            return _job_dict(conn.execute("SELECT * FROM automation_jobs WHERE job_id = ?", (job_id,)).fetchone())

    def observe(
        self,
        kb_id: str,
        ref: str,
        observed_rev: str | None,
        content_fingerprint: str | None = None,
    ) -> None:
        """记录观察版本而不推进 indexed_rev。

        Args:
            kb_id: 知识库标识。
            ref: 目标 ref。
            observed_rev: 当前提交哈希或内容指纹。
            content_fingerprint: watcher 的稳定内容指纹。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            self._ensure_state(conn, kb_id, ref, stamp)
            conn.execute(
                """
                UPDATE automation_state
                SET observed_rev = COALESCE(?, observed_rev),
                    content_fingerprint = COALESCE(?, content_fingerprint), updated_at = ?
                WHERE kb_id = ? AND ref = ?
                """,
                (observed_rev, content_fingerprint, stamp, kb_id, ref),
            )

    def set_dirty(
        self,
        kb_id: str,
        ref: str,
        dirty: bool,
        paths: list[str],
        content_fingerprint: str,
    ) -> None:
        """记录 Git 工作区 dirty 和待提交路径，不创建主索引任务。

        Args:
            kb_id: 知识库标识。
            ref: 主索引 ref。
            dirty: 是否存在未提交内容变化。
            paths: 变更的仓库相对路径。
            content_fingerprint: 当前 dirty 状态的指纹。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            self._ensure_state(conn, kb_id, ref, stamp)
            conn.execute(
                """
                UPDATE automation_state
                SET dirty = ?, waiting_commit = ?, dirty_paths_json = ?, content_fingerprint = ?, updated_at = ?
                WHERE kb_id = ? AND ref = ?
                """,
                (
                    int(dirty),
                    int(dirty),
                    json.dumps(paths, ensure_ascii=False),
                    content_fingerprint,
                    stamp,
                    kb_id,
                    ref,
                ),
            )

    def mark_reconciled(self, kb_id: str, ref: str) -> None:
        """记录最近一次定时对账时间，便于诊断离线恢复。

        Args:
            kb_id: 知识库标识。
            ref: 主索引 ref。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            self._ensure_state(conn, kb_id, ref, stamp)
            conn.execute(
                "UPDATE automation_state SET last_reconciled_at = ?, last_error = NULL, updated_at = ? "
                "WHERE kb_id = ? AND ref = ?",
                (stamp, stamp, kb_id, ref),
            )

    def record_error(self, kb_id: str, ref: str, error: str) -> None:
        """保存扫描或对账错误，同时保持旧 indexed_rev 不变。

        Args:
            kb_id: 知识库标识。
            ref: 主索引 ref。
            error: 可读错误信息。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            self._ensure_state(conn, kb_id, ref, stamp)
            conn.execute(
                "UPDATE automation_state SET last_error = ?, updated_at = ? WHERE kb_id = ? AND ref = ?",
                (error, stamp, kb_id, ref),
            )

    def kb_status(self, kb_id: str, ref: str) -> dict[str, Any]:
        """汇总单库单 ref 的版本、dirty、错误和任务计数。

        计数只统计索引类任务：维护任务（maintenance）不改变知识库的可检索性，
        计入会让“索引中”状态与活动任务数长期虚高。

        Args:
            kb_id: 知识库标识。
            ref: 要查询的 ref。

        Returns:
            可直接并入 kb_stat 或 kb_list 的状态字典。
        """
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM automation_state WHERE kb_id = ? AND ref = ?", (kb_id, ref)
            ).fetchone()
            counts = {status: 0 for status in JOB_STATUSES}
            for count_row in conn.execute(
                """
                SELECT status, COUNT(*) AS count FROM automation_jobs
                WHERE kb_id = ? AND ref = ? AND job_type != ?
                GROUP BY status
                """,
                (kb_id, ref, MAINTENANCE_JOB_TYPE),
            ):
                counts[count_row["status"]] = count_row["count"]
        result = {
            "kb_id": kb_id,
            "ref": ref,
            "observed_rev": row["observed_rev"] if row else None,
            "indexed_rev": row["indexed_rev"] if row else None,
            "dirty": bool(row["dirty"]) if row else False,
            "waiting_commit": bool(row["waiting_commit"]) if row else False,
            "dirty_paths": json.loads(row["dirty_paths_json"]) if row else [],
            "content_fingerprint": row["content_fingerprint"] if row else None,
            "last_error": row["last_error"] if row else None,
            "last_reconciled_at": row["last_reconciled_at"] if row else None,
            "last_success_at": row["last_success_at"] if row else None,
            "queue": counts,
        }
        result["active_jobs"] = sum(counts[status] for status in ACTIVE_STATUSES)
        return result
