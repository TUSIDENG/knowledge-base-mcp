"""kb_search：面向 MCP 的混合检索薄封装。"""

from __future__ import annotations

from ..config import RegistryContext
from ..services.search import search as vector_search


def kb_search(
    ctx: RegistryContext,
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
    ref: str | None = None,
    modalities: list[str] | None = None,
) -> dict:
    """在单个知识库的主索引 ref 上执行混合检索。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        query: 检索文本。
        prefixes: 可选目录前缀过滤。
        filters: 可选 front matter 元数据过滤。
        top_k: 最大返回结果数。
        mode: hybrid、vector 或 bm25。
        ref: 请求的阅读版本；当前只允许配置的 ``index_ref``。
        modalities: text、image 的非空子集，默认仅检索文本。

    Returns:
        检索结果及实际服务的 ``ref``。

    Raises:
        ValueError: 请求了尚未支持的其他 ref。
    """
    selected = ctx.kb(kb_id).resolve_ref(ref)
    result = vector_search(ctx, kb_id, query, prefixes, filters, top_k, mode, modalities=modalities)
    result["ref"] = selected
    return result
