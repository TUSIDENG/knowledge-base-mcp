"""提案队列与审计日志的 SQLite 持久化。

提案正文、diff 和 base_version 与索引任务共用同一个 ``meta.db``，但使用独立表，
避免与队列状态机耦合。每次操作使用短生命周期连接，支持 MCP 与 Web 多线程调用。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..common import now_iso

PROPOSAL_STATUSES = ("pending", "approved", "rejected", "stale")

# 列表页只需要摘要字段，避免把 diff 和正文带进大响应。
_SUMMARY_COLUMNS = (
    "proposal_id",
    "kb_id",
    "target_path",
    "reason",
    "agent_id",
    "task_id",
    "status",
    "base_version",
    "content_hash",
    "reviewed_by",
    "review_note",
    "reviewed_at",
    "created_at",
    "updated_at",
)


def _proposal_dict(row: sqlite3.Row, include_content: bool = True) -> dict[str, Any]:
    """把提案行转换为 JSON 可序列化字典。

    Args:
        row: 提案表查询结果。
        include_content: 是否附带正文、基线内容和 diff。

    Returns:
        提案字典；摘要模式下省略大字段。
    """
    item = dict(row)
    if not include_content:
        for key in ("content", "base_content", "diff"):
            item.pop(key, None)
    return item


class ProposalStore:
    """持久化提案与审计记录，不保留可跨线程共享的连接。"""

    def __init__(self, path: str | Path):
        """初始化提案与审计表。

        Args:
            path: 与索引任务共用的 SQLite 文件路径。
        """
        self.path = str(Path(path))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """提供短生命周期连接，写操作使用立即事务避免并发覆盖。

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
        """创建提案和审计表，保留已有索引表不变。"""
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY,
                    kb_id TEXT NOT NULL,
                    target_path TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    base_version TEXT,
                    base_content TEXT,
                    diff TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    task_id TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewed_by TEXT,
                    review_note TEXT,
                    reviewed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS proposals_status
                    ON proposals(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS proposals_kb
                    ON proposals(kb_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS audit_log (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    kb_id TEXT,
                    target_type TEXT NOT NULL,
                    target_id TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS audit_target
                    ON audit_log(target_type, target_id, audit_id DESC);
                CREATE INDEX IF NOT EXISTS audit_kb
                    ON audit_log(kb_id, audit_id DESC);
                """
            )

    def create(
        self,
        kb_id: str,
        target_path: str,
        content: str,
        content_hash: str,
        base_version: str | None,
        base_content: str,
        diff: str,
        reason: str,
        agent_id: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """写入一条 pending 提案。

        Args:
            kb_id: 知识库标识。
            target_path: 仓库相对目标路径。
            content: 提案的新内容。
            content_hash: 新内容 SHA-256。
            base_version: 提案基于的旧内容 SHA-256；新文件为 None。
            base_content: 提案生成时的旧内容，用于审计与再次展示 diff。
            diff: unified diff 文本。
            reason: 提交理由。
            agent_id: 提交者标识。
            task_id: 可选任务标识。

        Returns:
            新建的完整提案。
        """
        proposal_id = uuid.uuid4().hex
        stamp = now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO proposals (
                    proposal_id, kb_id, target_path, content, content_hash, base_version,
                    base_content, diff, reason, agent_id, task_id, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    proposal_id,
                    kb_id,
                    target_path,
                    content,
                    content_hash,
                    base_version,
                    base_content,
                    diff,
                    reason,
                    agent_id,
                    task_id,
                    stamp,
                    stamp,
                ),
            )
            row = conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        return _proposal_dict(row)

    def get(self, proposal_id: str) -> dict[str, Any]:
        """读取单条提案的完整内容。

        Args:
            proposal_id: 提案标识。

        Returns:
            完整提案，包含正文与 diff。

        Raises:
            KeyError: 提案不存在。
        """
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise KeyError(f"未知提案：{proposal_id}")
        return _proposal_dict(row)

    def list(self, status: str | None = None, kb_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """按状态和知识库列出提案摘要。

        Args:
            status: 可选状态过滤。
            kb_id: 可选知识库过滤。
            limit: 最大返回数量，限制在 1 到 500。

        Returns:
            按创建时间倒序的提案摘要列表。

        Raises:
            ValueError: 状态不在允许集合内。
        """
        if status is not None and status not in PROPOSAL_STATUSES:
            raise ValueError(f"未知提案状态：{status}")
        limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kb_id:
            clauses.append("kb_id = ?")
            params.append(kb_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        columns = ", ".join(_SUMMARY_COLUMNS)
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT {columns} FROM proposals{where} ORDER BY created_at DESC, proposal_id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(row) for row in rows]

    def review(
        self,
        proposal_id: str,
        status: str,
        reviewer: str,
        note: str | None = None,
        allow_statuses: tuple[str, ...] = ("pending",),
    ) -> dict[str, Any]:
        """把提案转换为批准或拒绝，并记录审核人。

        Args:
            proposal_id: 提案标识。
            status: 目标状态，通常为 approved 或 rejected。
            reviewer: 审核人标识。
            note: 可选审核说明。
            allow_statuses: 允许执行该转换的当前状态。

        Returns:
            更新后的完整提案。

        Raises:
            KeyError: 提案不存在。
            ValueError: 当前状态不允许该操作。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            row = conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
            if row is None:
                raise KeyError(f"未知提案：{proposal_id}")
            if row["status"] not in allow_statuses:
                raise ValueError(f"提案当前状态为 {row['status']}，不允许转为 {status}")
            conn.execute(
                """
                UPDATE proposals
                SET status = ?, reviewed_by = ?, review_note = ?, reviewed_at = ?, updated_at = ?
                WHERE proposal_id = ?
                """,
                (status, reviewer, note, stamp, stamp, proposal_id),
            )
            updated = conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        return _proposal_dict(updated)

    def mark_stale(self, proposal_id: str) -> bool:
        """把仍为 pending 的提案标记为 stale。

        Args:
            proposal_id: 提案标识。

        Returns:
            实际发生状态变化时为真，已非 pending 时返回 False。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                "UPDATE proposals SET status = 'stale', updated_at = ? WHERE proposal_id = ? AND status = 'pending'",
                (stamp, proposal_id),
            )
            return cursor.rowcount > 0

    def count_pending(self, kb_id: str | None = None) -> int:
        """统计待审核提案数量，供导航与列表页展示。

        Args:
            kb_id: 可选知识库过滤。

        Returns:
            pending 状态数量。
        """
        with self._connection() as conn:
            if kb_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS count FROM proposals WHERE status = 'pending' AND kb_id = ?",
                    (kb_id,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS count FROM proposals WHERE status = 'pending'").fetchone()
        return int(row["count"])

    def record_audit(
        self,
        actor: str,
        action: str,
        target_type: str,
        target_id: str | None = None,
        kb_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """追加一条审计记录。

        Args:
            actor: 操作者，例如 Web、CLI 或 agent_id。
            action: 动作标识，例如 proposal.approved。
            target_type: 目标类型，例如 proposal 或 knowledge_base。
            target_id: 目标标识。
            kb_id: 关联知识库。
            detail: 可序列化附加信息。

        Returns:
            新写入的审计记录。
        """
        stamp = now_iso()
        with self._connection(write=True) as conn:
            cursor = conn.execute(
                """
                INSERT INTO audit_log (actor, action, kb_id, target_type, target_id, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    actor,
                    action,
                    kb_id,
                    target_type,
                    target_id,
                    json.dumps(detail or {}, ensure_ascii=False),
                    stamp,
                ),
            )
            row = conn.execute("SELECT * FROM audit_log WHERE audit_id = ?", (cursor.lastrowid,)).fetchone()
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json") or "{}")
        return item

    def list_audit(
        self,
        target_type: str | None = None,
        target_id: str | None = None,
        kb_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按目标或知识库列出最近审计记录。

        Args:
            target_type: 可选目标类型过滤。
            target_id: 可选目标标识过滤。
            kb_id: 可选知识库过滤。
            limit: 最大返回数量，限制在 1 到 500。

        Returns:
            按时间倒序的审计记录列表。
        """
        limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type)
        if target_id:
            clauses.append("target_id = ?")
            params.append(target_id)
        if kb_id:
            clauses.append("kb_id = ?")
            params.append(kb_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_log{where} ORDER BY audit_id DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
            items.append(item)
        return items
