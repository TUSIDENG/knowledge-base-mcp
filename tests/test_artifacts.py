"""P4 产物：diff 收集、dry-run 合并、apply 合并与冲突回退测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kb_gateway.orchestrator import artifacts, merger, worktree


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在指定仓库执行 Git 命令，失败时抛出断言错误。"""
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    return completed


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """创建带初始提交的临时 Git 仓库。"""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "user.name", "tester")
    (path / "app.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")
    return path


def _commit_change(worktree_path: Path, content: str) -> None:
    """在任务 worktree 内修改并提交 app.txt。"""
    (worktree_path / "app.txt").write_text(content, encoding="utf-8")
    _git(worktree_path, "commit", "-am", f"change {content.strip()}")


def test_collect_and_merge_clean(repo: Path, tmp_path: Path) -> None:
    """收集任务 diff，dry-run 无冲突，apply 后主分支拿到改动。"""
    created = worktree.add(repo, "t1")
    _commit_change(Path(created["path"]), "t1\n")

    collected = artifacts.collect(
        repo,
        "t1",
        base="main",
        run_id="run-1",
        store_path=tmp_path / "meta.db",
    )
    assert collected["changed_files"] == ["app.txt"]
    assert "+t1" in collected["diff"]
    assert collected["dirty"] is False

    dry = merger.merge_tasks(repo, ["t1"], run_id="run-1", store_path=tmp_path / "meta.db")
    assert dry["status"] == "clean"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "base\n"

    applied = merger.merge_tasks(
        repo,
        ["t1"],
        run_id="run-1",
        apply=True,
        store_path=tmp_path / "meta.db",
    )
    assert applied["status"] == "merged"
    assert (repo / "app.txt").read_text(encoding="utf-8") == "t1\n"
    assert artifacts.ArtifactStore(tmp_path / "meta.db").list_artifacts("run-1")[0]["status"] == "merged"


def test_conflict_aborts_and_keeps_main_clean(repo: Path, tmp_path: Path) -> None:
    """两个任务改同一文件时，第二个合并返回冲突并回退，主工作区保持干净。"""
    first = worktree.add(repo, "t1")
    second = worktree.add(repo, "t2")
    _commit_change(Path(first["path"]), "t1\n")
    _commit_change(Path(second["path"]), "t2\n")

    for task in ("t1", "t2"):
        artifacts.collect(repo, task, run_id="run-1", store_path=tmp_path / "meta.db")

    preview = merger.merge_tasks(repo, ["t1", "t2"], run_id="run-1")
    assert preview["status"] == "conflict"
    assert preview["results"][-1]["task_id"] == "t2"
    assert preview["results"][-1]["conflict_files"] == ["app.txt"]
    assert (repo / "app.txt").read_text(encoding="utf-8") == "base\n"

    ok = merger.merge_tasks(
        repo, ["t1"], run_id="run-1", apply=True, store_path=tmp_path / "meta.db"
    )
    assert ok["status"] == "merged"

    conflicted = merger.merge_tasks(
        repo, ["t2"], run_id="run-1", apply=True, store_path=tmp_path / "meta.db"
    )
    assert conflicted["status"] == "conflict"
    assert conflicted["results"][0]["conflict_files"] == ["app.txt"]
    assert _git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
    assert (repo / "app.txt").read_text(encoding="utf-8") == "t1\n"

    stored = {item["task_id"]: item for item in artifacts.ArtifactStore(tmp_path / "meta.db").list_artifacts("run-1")}
    assert stored["t1"]["status"] == "merged"
    assert stored["t2"]["status"] == "conflict"
