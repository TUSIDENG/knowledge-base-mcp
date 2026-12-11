"""worktree 生命周期薄层：为每个并行子代理准备独立工作目录。

调度 Agent 原生负责拆任务与派发，本模块只做三件事：创建 worktree、
列出已有 worktree、按策略回收。所有文件系统隔离都依赖 Git worktree，
不使用同目录加锁。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_WORKTREE_DIR = ".worktrees"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """在指定仓库执行 Git 命令。

    Args:
        repo: 仓库路径。
        args: Git 子命令与参数。
        check: 为真时非零退出码抛出 RuntimeError。

    Returns:
        包含 stdout 与 stderr 的完成结果。

    Raises:
        RuntimeError: ``check`` 为真且命令执行失败。
    """
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} 失败：{detail[:300]}")
    return completed


def _git_ok(repo: Path, *args: str) -> bool:
    """判断只读 Git 命令是否成功，用于探测分支或路径是否存在。

    Args:
        repo: 仓库路径。
        args: Git 子命令与参数。

    Returns:
        退出码为 0 时为真。
    """
    return _git(repo, *args, check=False).returncode == 0


def sanitize_task_id(task_id: str) -> str:
    """校验任务标识，避免路径穿越或非法分支名。

    Args:
        task_id: 调度 Agent 分配的任务 ID，例如 ``w-t1``。

    Returns:
        校验通过的原始任务 ID。

    Raises:
        ValueError: 为空、含路径分隔符或包含非法字符。
    """
    if not task_id or not TASK_ID_PATTERN.match(task_id):
        raise ValueError("task_id 只能包含字母、数字、点、下划线和连字符，且以字母或数字开头")
    return task_id


def resolve_base(repo: str | Path, ref: str) -> str:
    """确认基准分支存在；``main`` 与 ``master`` 之间自动回退。

    Args:
        repo: Git 仓库路径。
        ref: 基准分支或提交。

    Returns:
        实际可用的引用名。

    Raises:
        RuntimeError: 引用不存在且无法回退。
    """
    root = repo_root(repo)
    if _git_ok(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"):
        return ref
    fallback = {"main": "master", "master": "main"}.get(ref)
    if fallback and _git_ok(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{fallback}"):
        return fallback
    raise RuntimeError(f"基准引用不存在：{ref}（请用 --base 指定实际分支）")


def repo_root(repo: str | Path) -> Path:
    """解析 Git 仓库根目录。

    Args:
        repo: 仓库内任意路径。

    Returns:
        仓库根目录的绝对路径。

    Raises:
        RuntimeError: 路径不是 Git 仓库。
    """
    path = Path(repo).expanduser().resolve()
    output = _git(path, "rev-parse", "--show-toplevel").stdout.strip()
    return Path(output).resolve()


def _parse_porcelain(text: str) -> list[dict[str, Any]]:
    """解析 ``git worktree list --porcelain`` 输出。

    Args:
        text: 命令标准输出。

    Returns:
        每个 worktree 一个字典，包含 path、head、branch 与状态标记。
    """
    items: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        name, _, value = line.partition(" ")
        if name == "worktree":
            current["path"] = value
        elif name == "HEAD":
            current["head"] = value
        elif name == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif name in {"bare", "detached", "locked", "prunable"}:
            current[name] = True
    if current:
        items.append(current)
    for index, item in enumerate(items):
        item["main"] = index == 0
    return items


def list_worktrees(repo: str | Path) -> list[dict[str, Any]]:
    """列出仓库的全部 worktree，第一个为主工作区。

    Args:
        repo: Git 仓库路径。

    Returns:
        worktree 信息列表，包含绝对路径、HEAD、分支与主工作区标记。
    """
    root = repo_root(repo)
    return _parse_porcelain(_git(root, "worktree", "list", "--porcelain").stdout)


def worktree_path(
    repo: str | Path,
    task_id: str,
    root: str | Path | None = None,
) -> Path:
    """计算任务对应的 worktree 路径。

    Args:
        repo: Git 仓库路径。
        task_id: 任务标识。
        root: worktree 存放根目录；为 None 时使用仓库内 ``.worktrees``。

    Returns:
        ``<root>/w-<task_id>`` 的绝对路径。
    """
    task = sanitize_task_id(task_id)
    base = Path(root).expanduser().resolve() if root else repo_root(repo) / DEFAULT_WORKTREE_DIR
    return base / f"w-{task}"


def find_worktree(
    repo: str | Path,
    task_id: str,
    root: str | Path | None = None,
) -> dict[str, Any] | None:
    """按任务 ID 查找已创建的 worktree。

    Args:
        repo: Git 仓库路径。
        task_id: 任务标识。
        root: worktree 存放根目录。

    Returns:
        找到时返回 worktree 信息，否则返回 None。
    """
    target = worktree_path(repo, task_id, root)
    for item in list_worktrees(repo):
        if Path(item["path"]).resolve() == target:
            return item
    return None


def add(
    repo: str | Path,
    task_id: str,
    branch: str | None = None,
    base: str = "main",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """为任务创建独立 worktree；重复调用返回已有目录而不是报错。

    Args:
        repo: Git 仓库路径。
        task_id: 任务标识，例如 ``w-t1``。
        branch: 分支名；为 None 时使用 ``agent/<task_id>``。
        base: 新分支的起点，默认 ``main``。
        root: worktree 存放根目录；为 None 时使用仓库内 ``.worktrees``。

    Returns:
        包含 task_id、path、branch、base 与 created 的字典。

    Raises:
        ValueError: 任务 ID 非法。
        RuntimeError: 路径被占用、分支已签出到其他 worktree 或 Git 命令失败。
    """
    task = sanitize_task_id(task_id)
    target = worktree_path(repo, task, root)
    branch_name = branch or f"agent/{task}"

    existing = find_worktree(repo, task, root)
    if existing is not None:
        return {
            "task_id": task,
            "path": str(Path(existing["path"]).resolve()),
            "branch": existing.get("branch", branch_name),
            "base": base,
            "created": False,
        }
    if target.exists():
        raise RuntimeError(f"worktree 目录已存在但未在 Git 中登记：{target}")

    repo_dir = repo_root(repo)
    base_ref = resolve_base(repo_dir, base)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _git_ok(repo_dir, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"):
        _git(repo_dir, "worktree", "add", str(target), branch_name)
    else:
        _git(repo_dir, "worktree", "add", "-b", branch_name, str(target), base_ref)

    return {
        "task_id": task,
        "path": str(target),
        "branch": branch_name,
        "base": base_ref,
        "created": True,
    }


def remove(
    repo: str | Path,
    task_id: str,
    force: bool = False,
    delete_branch: bool = False,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """回收任务 worktree，可选同时删除对应分支。

    Args:
        repo: Git 仓库路径。
        task_id: 任务标识。
        force: 为真时丢弃 worktree 内未提交改动。
        delete_branch: 回收成功后是否删除任务分支。
        root: worktree 存放根目录。

    Returns:
        包含 task_id、path、branch 与 removed 的字典。

    Raises:
        KeyError: 指定任务的 worktree 不存在。
        RuntimeError: Git 拒绝回收，例如存在未提交改动且未加 ``force``。
    """
    task = sanitize_task_id(task_id)
    item = find_worktree(repo, task, root)
    if item is None:
        target = worktree_path(repo, task, root)
        raise KeyError(f"未找到任务 {task} 的 worktree：{target}")

    repo_dir = repo_root(repo)
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(item["path"])
    _git(repo_dir, *args)

    branch = item.get("branch")
    if delete_branch and branch:
        _git(repo_dir, "branch", "-D", branch)

    return {
        "task_id": task,
        "path": str(Path(item["path"]).resolve()),
        "branch": branch,
        "removed": True,
    }
