"""注册表上下文与 YAML 文件的加载、保存。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import yaml

from .models import KnowledgeBase, PrefixRule, Registry, is_writable


def app_dir() -> Path:
    """返回当前应用程序所在目录，作为注册表与本地数据的默认根目录。

    打包运行（PyInstaller）取可执行文件所在目录；源码运行取仓库根目录（含
    ``pyproject.toml``）；以 wheel 安装到 site-packages 时退化为当前工作目录，
    避免把配置写进依赖目录。默认落在程序目录而非用户目录，可避免系统盘被
    索引数据与本地模型占满。

    Returns:
        应用程序目录的绝对路径。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file():
        return root
    return Path.cwd()


DEFAULT_REGISTRY = app_dir() / "config" / "kb_registry.yaml"


def default_registry() -> Path:
    """返回默认注册表路径：优先程序目录，不可写时退回用户目录。

    程序目录（打包为可执行文件同级，源码为仓库根）通常与数据盘同盘，可避免
    系统盘被索引数据占满；但装到 Program Files 等受保护目录且未提权时普通用户
    没有写权限，此时退回用户目录，避免启动即报权限错误。

    Returns:
        可写位置的注册表文件路径；程序目录可写时即 ``DEFAULT_REGISTRY``。
    """
    if DEFAULT_REGISTRY.exists() or is_writable(DEFAULT_REGISTRY.parent):
        return DEFAULT_REGISTRY
    home = Path.home() / ".kb-gateway"
    legacy = home / "kb_registry.yaml"
    return legacy if legacy.exists() else home / "config" / "kb_registry.yaml"


def registry_file() -> Path:
    """返回生效的注册表路径：``KB_CONFIG`` 优先，否则用可写的默认位置。

    Returns:
        注册表文件路径（不保证文件已存在）。
    """
    env = os.environ.get("KB_CONFIG")
    return Path(env).expanduser() if env else default_registry()


class RegistryContext:
    """注册表 + 所在目录，用于解析相对路径。"""

    def __init__(self, registry: Registry, base_dir: Path, file: Path | None = None):
        self.registry = registry
        self.base_dir = base_dir
        self.file = file

    def kb(self, kb_id: str) -> KnowledgeBase:
        return self.registry.kb(kb_id)

    def repo_path(self, kb: KnowledgeBase) -> Path:
        path = Path(os.path.expandvars(kb.repo)).expanduser()
        if not path.is_absolute():
            path = self.base_dir / path
        return path.resolve()

    def scan_root(self, kb: KnowledgeBase) -> Path:
        return (self.repo_path(kb) / kb.knowledge_root).resolve()

    def partition_of(self, kb: KnowledgeBase, repo_rel: str) -> str:
        root = Path(kb.knowledge_root).as_posix().strip("./")
        prefix = f"{root}/" if root else ""
        rel = repo_rel[len(prefix):] if prefix and repo_rel.startswith(prefix) else repo_rel
        return rel.split("/", 1)[0] if "/" in rel else ""

    def rule_for(self, kb: KnowledgeBase, repo_rel: str) -> PrefixRule | None:
        matched: PrefixRule | None = None
        for rule in kb.prefix_rules:
            if Path(repo_rel).match(rule.glob):
                matched = rule
        return matched


def load_registry(path: Path | str | None = None) -> RegistryContext:
    file = Path(path).expanduser() if path else registry_file()
    if not file.exists():
        raise FileNotFoundError(f"注册表不存在：{file}（先运行 kb-gateway init 或设置 KB_CONFIG）")
    raw = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    registry = Registry.model_validate(raw)
    registry.storage = registry.storage.resolve(file.parent)
    return RegistryContext(registry, file.parent.resolve(), file)


def load_raw(path: Path | str) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def save_raw(path: Path | str, data: dict) -> None:
    Path(path).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
