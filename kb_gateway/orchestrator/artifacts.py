"""产物收集：按 worktree 分支提取子代理的 diff、变更文件与未提交状态。

产物写入 ``orchestrator_artifact`` 表，供调度 Agent 审查和后续合并。
项目代码本身留在 Git，不进入知识库提案流程。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..common import new_ulid, now_iso
from .worktree import _git, find_worktree, repo_root, resolve_base


def _artifact_dict(row: sqlite3.Row) -> dict[str, Any]:
    """把产物行转换为 JSON 可序列化字典。

    Args:
        row: 查询 ``orchestrator_artifact`` 得到的行。

    Returns:
        包含 diff、变更文件与合并状态的字典。
    """
    item = dict(row)
    item["changed_files"] = json.loads(item.pop("changed_files_json") or "[]")
    item["untracked_files"] = json.loads(item.pop("untracked_files_json") or "[]")
    item["conflict_files"] = json.loads(item.pop("conflict_files_json") or "[]")
    item["dirty"] = bool(item["dirty"])
    return item


class ArtifactStore:
    """持久化每个任务的产物快照，与索引元数据共用 SQLite 文件。"""

    def __init__(self, path: str | Path):
        """创建产物表并保存数据库路径。

        Args:
            path: 与索引元数据共用的 SQLite 文件路径。
        """
        self.path = str(Path(path))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """提供短生命周期连接，写操作立即加锁。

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
        """创建产物表与按调度会话查询的索引。"""
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orchestrator_artifact (
                    artifact_id         TEXT PRIMARY KEY,
                    run_id              TEXT NOT NULL,
                    task_id             TEXT NOT NULL,
                    repo                TEXT NOT NULL,
                    worktree            TEXT NOT NULL,
                    branch              TEXT NOT NULL,
                    base_ref            TEXT NOT NULL,
                    base_rev            TEXT NOT NULL,
                    head_rev            TEXT NOT NULL,
                    changed_files_json  TEXT NOT NULL DEFAULT '[]',
                    untracked_files_json TEXT NOT NULL DEFAULT '[]',
                    conflict_files_json TEXT NOT NULL DEFAULT '[]',
                    diff                TEXT NOT NULL DEFAULT '',
                    working_diff        TEXT NOT NULL DEFAULT '',
                    stat                TEXT NOT NULL DEFAULT '',
                    dirty               INTEGER NOT NULL DEFAULT 0,
                    status              TEXT NOT NULL DEFAULT 'collected',
                    created_at          TEXT NOT NULL,
                    updated_at          TEXT NOT NULL,
                    UNIQUE (run_id, task_id)
                );
                CREATE INDEX IF NOT EXISTS idx_artifact_run
                    ON orchestrator_artifact(run_id, created_at DESC);
                """
            )

    def save(
        self,
        run_id: str,
        task_id: str,
        repo: str,
        worktree: str,
        branch: str,
        base_ref: str,
        base_rev: str,
        head_rev: str,
        changed_files: list[str],
        diff: str,
        working_diff: str,
        stat: str,
        dirty: bool,
        untracked_files: list[str],
    ) -> dict[str, Any]:
        """写入或覆盖同一任务在本次调度中的产物快照。

        Args:
            run_id: 调度会话标识。
            task_id: 任务标识。
            repo: 主仓库路径。
            worktree: 任务 worktree 路径。
            branch: 任务分支。
            base_ref: 对比基准，例如 ``main``。
            base_rev: 基准提交哈希。
            head_rev: 任务分支当前提交哈希。
            changed_files: 已提交变更文件列表。
            diff: 已提交 diff。
            working_diff: 未提交改动 diff。
            stat: diff 统计文本。
            dirty: worktree 是否存在未提交改动。
            untracked_files: 未跟踪文件列表。

        Returns:
            写入后的产物字典。
        """
        now = now_iso()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT artifact_id, created_at FROM orchestrator_artifact "
                "WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            artifact_id = existing["artifact_id"] if existing else new_ulid()
            created_at = existing["created_at"] if existing else now
            conn.execute(
                "INSERT INTO orchestrator_artifact "
                "(artifact_id, run_id, task_id, repo, worktree, branch, base_ref, base_rev, "
                " head_rev, changed_files_json, untracked_files_json, conflict_files_json, "
                " diff, working_diff, stat, dirty, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, 'collected', ?, ?) "
                "ON CONFLICT(run_id, task_id) DO UPDATE SET "
                "repo=excluded.repo, worktree=excluded.worktree, branch=excluded.branch, "
                "base_ref=excluded.base_ref, base_rev=excluded.base_rev, "
                "head_rev=excluded.head_rev, changed_files_json=excluded.changed_files_json, "
                "untracked_files_json=excluded.untracked_files_json, diff=excluded.diff, "
                "working_diff=excluded.working_diff, stat=excluded.stat, dirty=excluded.dirty, "
                "status='collected', conflict_files_json='[]', updated_at=excluded.updated_at",
                (
                    artifact_id,
                    run_id,
                    task_id,
                    repo,
                    worktree,
                    branch,
                    base_ref,
                    base_rev,
                    head_rev,
                    json.dumps(changed_files, ensure_ascii=False),
                    json.dumps(untracked_files, ensure_ascii=False),
                    diff,
                    working_diff,
                    stat,
                    1 if dirty else 0,
                    created_at,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM orchestrator_artifact WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
        return _artifact_dict(row)

    def update_status(
        self,
        run_id: str,
        task_id: str,
        status: str,
        conflict_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """更新产物的合并状态与冲突文件。

        Args:
            run_id: 调度会话标识。
            task_id: 任务标识。
            status: ``collected``、``merged`` 或 ``conflict``。
            conflict_files: 合并冲突文件列表。

        Returns:
            更新后的产物字典。

        Raises:
            KeyError: 产物不存在。
        """
        now = now_iso()
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE orchestrator_artifact SET status=?, conflict_files_json=?, updated_at=? "
                "WHERE run_id=? AND task_id=?",
                (
                    status,
                    json.dumps(conflict_files or [], ensure_ascii=False),
                    now,
                    run_id,
                    task_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM orchestrator_artifact WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"产物不存在：{run_id}/{task_id}")
        return _artifact_dict(row)

    def list_artifacts(
        self,
        run_id: str | None = None,
        task_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按调度会话或任务列出产物。

        Args:
            run_id: 调度会话标识；为 None 时跨会话查询。
            task_id: 任务标识；为 None 时返回全部。
            limit: 最大返回条数。

        Returns:
            产物字典列表。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(limit, 1))
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM orchestrator_artifact {where} "
                "ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [_artifact_dict(row) for row in rows]


def _split_nul(text: str) -> list[str]:
    """按 NUL 分隔符拆分 Git 输出，兼容含中文或空格的文件名。

    Args:
        text: 使用 ``-z`` 参数得到的输出。

    Returns:
        非空字段列表。
    """
    return [item for item in text.split("\0") if item]


def collect(
    repo: str | Path,
    task_id: str,
    base: str = "main",
    run_id: str = "default",
    root: str | Path | None = None,
    store_path: str | Path | None = None,
) -> dict[str, Any]:
    """收集任务 worktree 相对基准分支的产物。

    Args:
        repo: 主仓库路径。
        task_id: 任务标识。
        base: 对比基准，默认 ``main``。
        run_id: 调度会话标识。
        root: worktree 存放根目录。
        store_path: SQLite 路径；提供时持久化产物快照。

    Returns:
        包含 branch、diff、changed_files、dirty 与 untracked_files 的字典。

    Raises:
        KeyError: 任务的 worktree 不存在。
        RuntimeError: Git 命令失败。
    """
    repo_dir = repo_root(repo)
    info = find_worktree(repo_dir, task_id, root)
    if info is None:
        raise KeyError(f"任务 {task_id} 尚未创建 worktree，先执行 worktree add")
    worktree = Path(info["path"])
    branch = info.get("branch") or _git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    head_rev = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    base_ref = resolve_base(repo_dir, base)
    base_rev = _git(repo_dir, "rev-parse", base_ref).stdout.strip()

    diff = _git(worktree, "diff", f"{base_ref}...HEAD").stdout
    stat = _git(worktree, "diff", "--stat", f"{base_ref}...HEAD").stdout
    changed_files = _split_nul(
        _git(worktree, "diff", "--name-only", "-z", f"{base_ref}...HEAD").stdout
    )
    working_diff = _git(worktree, "diff", "HEAD").stdout
    status_items = _split_nul(_git(worktree, "status", "--porcelain", "-z").stdout)
    untracked_files = [item[3:] for item in status_items if item.startswith("?? ")]
    dirty = bool(status_items)

    result: dict[str, Any] = {
        "run_id": run_id,
        "task_id": task_id,
        "repo": str(repo_dir),
        "worktree": str(worktree),
        "branch": branch,
        "base_ref": base_ref,
        "base_rev": base_rev,
        "head_rev": head_rev,
        "changed_files": changed_files,
        "untracked_files": untracked_files,
        "diff": diff,
        "working_diff": working_diff,
        "stat": stat,
        "dirty": dirty,
    }
    if store_path:
        result = ArtifactStore(store_path).save(**result)
    return result
