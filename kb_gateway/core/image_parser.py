"""从 Markdown 文档中提取图片引用，并解析为仓库相对路径。

只处理可落地到本地文件的图片引用：行内 `![alt](src)` 与 HTML `<img src=...>`。
远程（http/https/data:）图片不入库，避免把外链二进制拖进向量库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

_IMG_INLINE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_IMG_HTML = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]*>", re.IGNORECASE)
_IMG_HTML_ALT = re.compile(r"<img[^>]*?alt=[\"']([^\"']*)[\"']", re.IGNORECASE)


@dataclass
class ImageRef:
    """文档内解析出的一张图片引用。"""

    src: str
    repo_rel: str
    alt: str
    caption: str


def _normalize_repo_rel(repo_rel: str) -> str:
    """把含 ./ .. 的相对路径归一化为仓库根相对路径，越界的 .. 被截断在根。"""
    parts: list[str] = []
    for part in repo_rel.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _resolve(src: str, doc_repo_rel: str) -> str:
    """把图片 src 解析为仓库相对路径。"""
    if src.startswith("/"):
        return _normalize_repo_rel(src.lstrip("/"))
    doc_dir = PurePosixPath(doc_repo_rel).parent.as_posix()
    if doc_dir in ("", "."):
        return _normalize_repo_rel(src)
    return _normalize_repo_rel(f"{doc_dir}/{src}")


def extract_images(text: str, doc_repo_rel: str) -> list[ImageRef]:
    """提取文档中的图片引用，相同 (路径, alt) 去重。

    Args:
        text: Markdown 原文。
        doc_repo_rel: 文档在仓库中的相对路径，用于解析相对图片引用。

    Returns:
        图片引用列表，caption 优先取 alt，否则取文件名。
    """
    refs: list[ImageRef] = []
    seen: set[tuple[str, str]] = set()

    def add(src: str, alt: str) -> None:
        if not src or src.startswith(("http://", "https://", "data:")):
            return
        repo_rel = _resolve(src, doc_repo_rel)
        if not repo_rel:
            return
        alt_text = (alt or "").strip()
        key = (repo_rel, alt_text)
        if key in seen:
            return
        seen.add(key)
        caption = alt_text or PurePosixPath(src).name
        refs.append(ImageRef(src=src, repo_rel=repo_rel, alt=alt_text, caption=caption))

    for match in _IMG_INLINE.finditer(text):
        add(match.group(2), match.group(1))
    for match in _IMG_HTML.finditer(text):
        tag = match.group(0)
        alt_match = _IMG_HTML_ALT.search(tag)
        add(match.group(1), alt_match.group(1) if alt_match else "")
    return refs
