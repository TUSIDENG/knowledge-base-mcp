"""产物合并：按依赖顺序把 worktree 分支合回目标分支。

合并前默认只做 dry-run（``git merge-tree``，不触碰工作区）；显式 apply 时
才在主工作区执行 ``git merge --no-ff``。发生冲突会中止合并并把冲突文件
返回给调度 Agent，由它决定回退给哪个子代理重做。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .artifacts import ArtifactStore
from .worktree import _git, find_worktree, repo_root, resolve_base

_STAGE_LINE = re.compile(r"^\d{6} [0-9a-f]+ \d\t(.+)$")
_CONFLICT_LINE = re.compile(r"Merge conflict in (.+)$")
_TREE_LINE = re.compile(r"^[0-9a-f]{40,64}$")


def _parse_conflict_files(output: str) -> list[str]:
    """从 ``git merge-tree`` 输出中提取冲突文件。

    Args:
        output: merge-tree 的标准输出。

    Returns:
        去重并排序后的冲突文件列表。
    """
    files: set[str] = set()
    for line in output.splitlines():
        stage = _STAGE_LINE.match(line)
        if stage:
            files.add(stage.group(1).strip())
            continue
        conflict = _CONFLICT_LINE.search(line)
        if conflict:
            files.add(conflict.group(1).strip())
    return sorted(files)


def dry_run_merge(repo: str | Path, target: str, branch: str) -> dict[str, Any]:
    """用 ``git merge-tree`` 预演合并，不修改任何工作区。

    Args:
        repo: 主仓库路径。
        target: 目标分支，例如 ``main``。
        branch: 待合并的任务分支。

    Returns:
        包含 ``status``（clean 或 conflict）与 ``conflict_files`` 的字典。

    Raises:
        RuntimeError: Git 版本不支持 merge-tree 或参数错误。
    """
    repo_dir = repo_root(repo)
    completed = subprocess.run(
        ["git", "-C", str(repo_dir), "merge-tree", "--write-tree", target, branch],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode == 0:
        tree = ""
        for line in completed.stdout.splitlines():
            if _TREE_LINE.match(line.strip()):
                tree = line.strip()
                break
        return {"status": "clean", "conflict_files": [], "tree": tree}
    if completed.returncode == 1 and "CONFLICT" in completed.stdout:
        return {
            "status": "conflict",
            "conflict_files": _parse_conflict_files(completed.stdout),
        }
    detail = (completed.stderr or completed.stdout).strip()
    raise RuntimeError(f"git merge-tree 失败：{detail[:300]}")


def _dry_run_commit(repo: Path, tree: str, parent: str, message: str) -> str:
    """把 dry-run 得到的 tree 包装成临时提交，供下一个任务继续预演合并。

    该提交不挂任何分支，属于不可达对象，Git 会在后续 gc 时自动清理。

    Args:
        repo: 主仓库路径。
        tree: ``git merge-tree`` 输出的树对象。
        parent: 上一个预演结果的提交。
        message: 临时提交信息。

    Returns:
        临时提交哈希。

    Raises:
        RuntimeError: ``git commit-tree`` 执行失败。
    """
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "kb-gateway")
    env.setdefault("GIT_AUTHOR_EMAIL", "kb-gateway@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "kb-gateway")
    env.setdefault("GIT_COMMITTER_EMAIL", "kb-gateway@localhost")
    completed = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", tree, "-p", parent, "-m", message],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git commit-tree 失败：{(completed.stderr or completed.stdout).strip()[:300]}")
    return completed.stdout.strip()


def apply_merge(
    repo: str | Path,
    target: str,
    branch: str,
    message: str | None = None,
) -> dict[str, Any]:
    """在主工作区执行三方合并；冲突时自动 abort 并返回冲突文件。

    Args:
        repo: 主仓库路径，且必须已签出 ``target`` 分支。
        target: 目标分支。
        branch: 待合并的任务分支。
        message: 合并提交信息；为 None 时自动生成。

    Returns:
        包含 ``status``（merged 或 conflict）、``conflict_files`` 与 ``head`` 的字典。

    Raises:
        RuntimeError: 主工作区不在目标分支、存在未提交改动或 Git 执行失败。
    """
    repo_dir = repo_root(repo)
    current = _git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current != target:
        raise RuntimeError(f"主工作区当前在 {current}，请先切到 {target} 再合并")
    if _git(repo_dir, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise RuntimeError("主工作区存在未提交改动，先提交或清理后再合并")

    commit_message = message or f"merge {branch} into {target}"
    completed = subprocess.run(
        ["git", "-C", str(repo_dir), "merge", "--no-ff", branch, "-m", commit_message],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        conflict_files = [
            line for line in _git(
                repo_dir, "diff", "--name-only", "--diff-filter=U"
            ).stdout.splitlines() if line
        ]
        _git(repo_dir, "merge", "--abort", check=False)
        return {
            "status": "conflict",
            "conflict_files": conflict_files,
            "detail": (completed.stderr or completed.stdout).strip()[:500],
        }

    head = _git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    return {"status": "merged", "conflict_files": [], "head": head}


def merge_tasks(
    repo: str | Path,
    task_ids: list[str],
    target: str = "main",
    run_id: str = "default",
    apply: bool = False,
    root: str | Path | None = None,
    store_path: str | Path | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """按给定顺序合并多个任务分支；遇到冲突立即停止。

    Args:
        repo: 主仓库路径。
        task_ids: 任务标识列表，顺序即合并顺序（应满足依赖关系）。
        target: 目标分支，默认 ``main``。
        run_id: 调度会话标识。
        apply: 为假时只做 dry-run；为真时实际执行合并。
        root: worktree 存放根目录。
        store_path: SQLite 路径；提供时更新产物合并状态。
        message: 合并提交信息。

    Returns:
        包含整体 ``status`` 与每个任务结果的字典。

    Raises:
        KeyError: 某个任务尚未创建 worktree。
        RuntimeError: Git 命令失败。
    """
    repo_dir = repo_root(repo)
    store = ArtifactStore(store_path) if store_path else None
    results: list[dict[str, Any]] = []
    target_ref = resolve_base(repo_dir, target)
    dry_base = target_ref

    for task_id in task_ids:
        info = find_worktree(repo_dir, task_id, root)
        if info is None:
            raise KeyError(f"任务 {task_id} 尚未创建 worktree，先执行 worktree add")
        branch = info.get("branch") or _git(
            Path(info["path"]), "rev-parse", "--abbrev-ref", "HEAD"
        ).stdout.strip()
        if apply:
            outcome = apply_merge(repo_dir, target_ref, branch, message=message)
        else:
            outcome = dry_run_merge(repo_dir, dry_base, branch)
            if outcome["status"] == "clean" and outcome.get("tree"):
                dry_base = _dry_run_commit(
                    repo_dir,
                    outcome["tree"],
                    dry_base,
                    f"dry-run merge {task_id}",
                )
        outcome["task_id"] = task_id
        outcome["branch"] = branch
        results.append(outcome)

        if store is not None:
            try:
                store.update_status(run_id, task_id, outcome["status"], outcome.get("conflict_files"))
            except KeyError:
                pass

        if outcome["status"] == "conflict":
            break

    conflicted = any(item["status"] == "conflict" for item in results)
    if conflicted:
        status = "conflict"
    else:
        status = "merged" if apply else "clean"
    return {
        "run_id": run_id,
        "target": target_ref,
        "applied": apply,
        "status": status,
        "results": results,
    }
