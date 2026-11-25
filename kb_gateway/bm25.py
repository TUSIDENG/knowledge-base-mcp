"""基于 SQLite 持久化分块的纯标准库 BM25 Okapi 全文检索。"""

from __future__ import annotations

import math
import re
from collections import Counter

_WORD_RE = re.compile(r"[A-Za-z0-9_./\-]+")
_CJK_RE = re.compile(r"[㐀-鿿]+")


def tokenize(text: str) -> list[str]:
    """将中英混排文本转为保留字段名的检索词元。

    英文、数字及 order_id 等字段名作为完整词元；中文连续文本同时生成单字和
    bigram，使未配置分词词典时也能匹配自然语言与精确术语。

    Args:
        text: 查询或分块的 enriched 文本。

    Returns:
        统一转为小写的词元列表。
    """
    tokens = [token.lower() for token in _WORD_RE.findall(text)]
    for run in _CJK_RE.findall(text):
        tokens.extend(run)
        tokens.extend(run[index:index + 2] for index in range(len(run) - 1))
    return tokens


def bm25_search(
    rows: list[dict], query: str, limit: int, k1: float = 1.5, b: float = 0.75
) -> list[tuple[dict, float]]:
    """对已经前置过滤的 SQLite 分块执行 BM25 Okapi 评分。

    Args:
        rows: 持久化分块，评分文本优先使用 enriched 字段。
        query: 用户查询，使用与文档相同的词元化规则。
        limit: 最多返回的命中数量。
        k1: 词频饱和参数。
        b: 文档长度归一化参数。

    Returns:
        按相关度降序排列的 ``(分块, 得分)`` 列表。
    """
    if limit <= 0:
        return []
    documents = [
        (row, Counter(tokenize(str(row.get("enriched") or row.get("content") or ""))))
        for row in rows
    ]
    lengths = [sum(terms.values()) for _, terms in documents]
    doc_count = len(documents)
    average_length = sum(lengths) / doc_count if doc_count else 0.0
    query_terms = set(tokenize(query))
    if not query_terms or not average_length:
        return []

    document_frequency: Counter[str] = Counter()
    for _, terms in documents:
        document_frequency.update(terms.keys())

    ranked: list[tuple[dict, float]] = []
    for (row, terms), length in zip(documents, lengths):
        score = 0.0
        for term in query_terms:
            frequency = terms.get(term, 0)
            if not frequency:
                continue
            df = document_frequency[term]
            inverse_frequency = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
            denominator = frequency + k1 * (1.0 - b + b * length / average_length)
            score += inverse_frequency * frequency * (k1 + 1.0) / denominator
        if score > 0.0:
            ranked.append((row, score))

    ranked.sort(key=lambda item: (-item[1], item[0]["path"], item[0]["chunk_index"]))
    return ranked[:limit]
