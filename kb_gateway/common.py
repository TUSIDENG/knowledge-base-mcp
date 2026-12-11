"""跨模块共享的通用小工具，仅包含与业务无关的纯函数与常量。

集中放置此前在 indexer / automation / search / store / automation_store 中
重复实现的 Git 调用、glob 匹配、列表归一化与时间戳函数，避免多份拷贝漂移。
"""

from __future__ import annotations

import secrets
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

TEXT_SUFFIXES = {".md", ".markdown", ".yaml", ".yml", ".sql", ".txt", ".json"}
_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def resource_root() -> Path:
    """返回静态资源根目录，兼容源码运行与 PyInstaller 冻结版。

    Returns:
        包含 ``scripts/`` 与 ``kb_gateway/`` 的目录；冻结版优先取 PyInstaller 的临时解包目录。
    """
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def run_git(repo: Path, *args: str) -> str:
    """在指定仓库执行只读 Git 命令并返回标准输出。

    Args:
        repo: 仓库路径。
        args: Git 子命令参数。

    Returns:
        UTF-8 标准输出。

    Raises:
        RuntimeError: Git 命令执行失败。
    """
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{completed.stderr.strip()[:300]}")
    return completed.stdout


def matches_glob(path: str, patterns: list[str]) -> bool:
    """按索引器的 glob 语义匹配知识库相对路径。

    ``**/`` 前缀的规则同时匹配根目录下的文件，弥补 PurePosixPath.match
    默认不覆盖根目录命中的行为。

    Args:
        path: 使用 POSIX 分隔符的相对路径。
        patterns: 注册表中的 include 或 exclude 规则。

    Returns:
        任一规则命中时为真。
    """
    probe = PurePosixPath(path)
    return any(
        probe.match(pattern) or (pattern.startswith("**/") and probe.match(pattern[3:]))
        for pattern in patterns
    )


def as_str_list(value: object) -> list[str]:
    """把标量或列表归一化为字符串列表。

    Args:
        value: 任意 YAML 解析结果或过滤参数。

    Returns:
        列表时逐项转字符串；非空字符串时包装为单元素列表；其余返回空列表。
    """
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str) and value:
        return [value]
    return []


def now_iso() -> str:
    """返回带时区的 UTC 时间，供人工排查和 API 展示。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def iso_after(seconds: int) -> str:
    """返回当前时间推迟指定秒数后的 UTC 时间字符串。

    Args:
        seconds: 推迟的秒数；负数表示过去时间，用于构造已过期租约。

    Returns:
        与 :func:`now_iso` 同格式的 ISO 时间字符串。
    """
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def new_ulid() -> str:
    """生成按时间排序的 ULID，用作黑板条目与产物主键。

    Returns:
        26 位 Crockford Base32 字符串，前 10 位为毫秒时间戳，后 16 位为随机数。
    """
    timestamp = int(time.time() * 1000) & ((1 << 48) - 1)
    randomness = secrets.randbits(80)
    chars = [_ULID_ALPHABET[(timestamp >> shift) & 31] for shift in range(45, -1, -5)]
    chars.extend(_ULID_ALPHABET[(randomness >> shift) & 31] for shift in range(75, -1, -5))
    return "".join(chars)
