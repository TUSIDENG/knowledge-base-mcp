"""kb_read：按 path 或 doc_id 读取已索引文档原文与 front matter。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from ..config import KnowledgeBase, RegistryContext
from ..core.parser import parse_markdown
from ..services.indexing import read_source
from .status import _maybe_state


def _resolve_kb(ctx: RegistryContext, kb_id: str | None, path: str | None) -> tuple[KnowledgeBase, str]:
    if path and Path(path).is_absolute():
        resolved = Path(path).expanduser().resolve()
        for kb in ctx.registry.knowledge_bases:
            repo = ctx.repo_path(kb)
            try:
                rel = resolved.relative_to(repo).as_posix()
            except ValueError:
                continue
            return kb, rel
        raise ValueError(f"路径不在任何已注册仓库内：{path}")
    if not kb_id:
        raise ValueError("相对路径或 doc_id 读取需要 kb_id")
    kb = ctx.kb(kb_id)
    if not path:
        raise ValueError("需要 path 或 doc_id")
    rel = PurePosixPath(path.strip("/")).as_posix()
    if kb.knowledge_root.strip("./") and not rel.startswith(kb.knowledge_root.strip("./") + "/"):
        rel = f"{kb.knowledge_root.strip('./')}/{rel}"
    return kb, rel


def kb_read(
    ctx: RegistryContext,
    kb_id: str | None = None,
    path: str | None = None,
    doc_id: str | None = None,
    with_frontmatter: bool = True,
) -> dict:
    state = _maybe_state(ctx)
    try:
        if doc_id:
            row = state.find_doc(doc_id) if state else None
            if not row:
                raise ValueError(f"未找到已索引文档：{doc_id}")
            kb = ctx.kb(row["kb_id"])
            rel = row["path"]
            indexed = row
        else:
            kb, rel = _resolve_kb(ctx, kb_id, path)
            indexed = state.get_doc(kb.kb_id, rel) if state else None
            if not indexed and path and Path(path).is_absolute():
                raise ValueError(f"路径未索引，先执行 reindex：{rel}")

        raw, git_ref = read_source(ctx, kb, rel)
        parsed = parse_markdown(raw) if rel.lower().endswith((".md", ".markdown")) else None
        content = raw if with_frontmatter or parsed is None else parsed.body
        return {
            "kb_id": kb.kb_id,
            "path": rel,
            "doc_id": indexed["doc_id"] if indexed else None,
            "git_ref": indexed["git_ref"] if indexed else git_ref,
            "indexed": bool(indexed),
            "front_matter": parsed.front_matter if parsed else {},
            "content": content,
        }
    finally:
        if state:
            state.close()
