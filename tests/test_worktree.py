"""P4 worktree：创建、幂等、列表与回收测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kb_gateway.orchestrator import worktree


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """在临时仓库执行 Git 命令并在失败时抛出断言错误。"""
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


def test_add_worktree_is_idempotent(repo: Path) -> None:
    """首次创建返回 created=true，重复调用复用已有 worktree。"""
    first = worktree.add(repo, "t1")
    assert first["created"] is True
    assert first["branch"] == "agent/t1"
    assert Path(first["path"]).name == "w-t1"
    assert (Path(first["path"]) / "app.txt").exists()

    second = worktree.add(repo, "t1")
    assert second["created"] is False
    assert second["path"] == first["path"]

    items = worktree.list_worktrees(repo)
    assert items[0]["main"] is True
    assert any(Path(item["path"]).name == "w-t1" for item in items)


def test_add_with_custom_branch_and_base(repo: Path) -> None:
    """允许指定分支名与起点，便于跨产品混编场景。"""
    result = worktree.add(repo, "oms", branch="feature/oms-sync", base="main")
    assert result["branch"] == "feature/oms-sync"
    listed = worktree.list_worktrees(repo)
    assert any(item.get("branch") == "feature/oms-sync" for item in listed)


def test_remove_worktree(repo: Path) -> None:
    """回收后目录消失，可选删除任务分支。"""
    created = worktree.add(repo, "t1")
    removed = worktree.remove(repo, "t1", delete_branch=True)
    assert removed["removed"] is True
    assert not Path(created["path"]).exists()
    assert not any(item.get("branch") == "agent/t1" for item in worktree.list_worktrees(repo))

    with pytest.raises(KeyError):
        worktree.remove(repo, "t1")


def test_invalid_task_id_rejected(repo: Path) -> None:
    """任务 ID 不允许路径分隔符或穿越片段。"""
    with pytest.raises(ValueError):
        worktree.add(repo, "../escape")
    with pytest.raises(ValueError):
        worktree.add(repo, "a/b")


def test_base_falls_back_to_master(tmp_path: Path) -> None:
    """默认 base=main 不存在时自动回退到 master。"""
    path = tmp_path / "repo-master"
    path.mkdir()
    _git(path, "init", "-b", "master")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "user.name", "tester")
    (path / "app.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "init")

    result = worktree.add(path, "t1")
    assert result["base"] == "master"
    assert result["created"] is True
