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
) -> dict:
    return vector_search(ctx, kb_id, query, prefixes, filters, top_k, mode)
