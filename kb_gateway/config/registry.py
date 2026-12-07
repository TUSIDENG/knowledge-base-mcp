"""注册表上下文与 YAML 文件的加载、保存。"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from .models import KnowledgeBase, PrefixRule, Registry

DEFAULT_REGISTRY = Path.home() / ".kb-gateway" / "kb_registry.yaml"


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


def registry_file() -> Path:
    return Path(os.environ.get("KB_CONFIG", DEFAULT_REGISTRY)).expanduser()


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
