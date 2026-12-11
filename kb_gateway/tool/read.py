"""kb_read：按 path 或 doc_id 读取已索引文档原文与 front matter。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from ..config import KnowledgeBase, RegistryContext
from ..core.parser import parse_markdown
from ..services.indexing import normalize_kb_path, read_source
from .status import _maybe_state


def _resolve_kb(ctx: RegistryContext, kb_id: str | None, path: str | None) -> tuple[KnowledgeBase, str]:
    """把绝对路径或库内相对路径解析为知识库与安全相对路径。

    Args:
        ctx: 注册表上下文。
        kb_id: 相对路径读取所需的知识库标识。
        path: 绝对路径或知识库内相对路径。

    Returns:
        匹配的知识库与相对仓库根目录的 POSIX 路径。

    Raises:
        ValueError: 路径缺失、越出知识库目录或包含非法跳转。
    """
    if path and (Path(path).is_absolute() or PurePosixPath(path).is_absolute()):
        resolved = Path(path).expanduser().resolve()
        for kb in ctx.registry.knowledge_bases:
            repo = ctx.repo_path(kb).resolve()
            knowledge_root = (repo / kb.knowledge_root).resolve()
            try:
                resolved.relative_to(knowledge_root)
                rel = resolved.relative_to(repo).as_posix()
            except ValueError:
                continue
            return kb, rel
        raise ValueError(f"路径不在任何已注册知识库目录内：{path}")
    if not kb_id:
        raise ValueError("相对路径或 doc_id 读取需要 kb_id")
    kb = ctx.kb(kb_id)
    if not path:
        raise ValueError("需要 path 或 doc_id")
    rel = normalize_kb_path(path)
    knowledge_root = PurePosixPath(kb.knowledge_root).as_posix().strip("/")
    if knowledge_root and knowledge_root != "." and not rel.startswith(knowledge_root + "/"):
        rel = f"{knowledge_root}/{rel}"
    return kb, rel


def kb_read(
    ctx: RegistryContext,
    kb_id: str | None = None,
    path: str | None = None,
    doc_id: str | None = None,
    with_frontmatter: bool = True,
    ref: str | None = None,
) -> dict:
    """按安全路径或 doc_id 读取主索引 ref 上的文档原文。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识；绝对路径或 doc_id 读取时可省略。
        path: 知识库内相对路径，或位于 ``knowledge_root`` 内的绝对路径。
        doc_id: 已索引文档标识。
        with_frontmatter: 是否在正文中保留 front matter。
        ref: 请求的阅读版本；当前只允许配置的 ``index_ref``。

    Returns:
        文档正文、溯源信息与实际服务的 ``ref``。

    Raises:
        ValueError: 路径越界、文档不存在或请求了其他 ref。
    """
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

        selected = kb.resolve_ref(ref)
        raw, git_ref = read_source(ctx, kb, rel)
        parsed = parse_markdown(raw) if rel.lower().endswith((".md", ".markdown")) else None
        content = raw if with_frontmatter or parsed is None else parsed.body
        return {
            "kb_id": kb.kb_id,
            "path": rel,
            "doc_id": indexed["doc_id"] if indexed else None,
            "git_ref": indexed["git_ref"] if indexed else git_ref,
            "ref": selected,
            "indexed": bool(indexed),
            "front_matter": parsed.front_matter if parsed else {},
            "content": content,
        }
    finally:
        if state:
            state.close()
