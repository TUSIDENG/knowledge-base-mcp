"""索引构建：文件 / git 对象采集、解析分块、向量化与增量更新。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..common import TEXT_SUFFIXES, as_str_list, matches_glob, run_git
from ..config import EmbeddingProfile, KnowledgeBase, RegistryContext
from ..core.chunker import Chunk, chunk_markdown, chunk_plain
from ..core.embedder import build_embedder
from ..core.parser import first_heading, parse_markdown
from ..storage.state import StateStore
from ..storage.vector import VectorStore


@dataclass
class IndexReport:
    kb_id: str
    indexed_ref: str
    added: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    chunks: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "kb_id": self.kb_id,
            "indexed_ref": self.indexed_ref,
            "added": self.added,
            "updated": self.updated,
            "skipped": self.skipped,
            "deleted": self.deleted,
            "chunks": self.chunks,
            "errors": self.errors,
        }


@dataclass
class SourceDoc:
    path: str
    abs_path: str
    text: str
    content_hash: str
    git_ref: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _doc_id(kb: KnowledgeBase, path: str) -> str:
    return "sha1:" + hashlib.sha1(f"{kb.kb_id}:{path}".encode("utf-8")).hexdigest()[:16]


def _vector_hash(profile: EmbeddingProfile, content_hash: str) -> str:
    """把文档内容与模型代次绑定，用于发现关闭向量后待补建的文档。"""
    generation = "\0".join(
        [profile.profile_id, profile.type, profile.model or "", profile.revision or "", str(profile.dim), content_hash]
    )
    return _sha256(generation)


def _filesystem_docs(kb: KnowledgeBase, ctx: RegistryContext, report: IndexReport) -> tuple[list[SourceDoc], str]:
    repo = ctx.repo_path(kb)
    scan_root = ctx.scan_root(kb)
    if not scan_root.exists():
        raise FileNotFoundError(f"知识库目录不存在：{scan_root}")
    docs: list[SourceDoc] = []
    for file in sorted(scan_root.rglob("*")):
        if not file.is_file():
            continue
        scan_rel = file.relative_to(scan_root).as_posix()
        repo_rel = file.resolve().relative_to(repo).as_posix()
        if not matches_glob(scan_rel, kb.include) or matches_glob(scan_rel, kb.exclude):
            continue
        if file.suffix.lower() not in TEXT_SUFFIXES:
            report.errors.append(f"跳过不支持的文件类型：{repo_rel}")
            continue
        text = file.read_text(encoding="utf-8", errors="replace")
        docs.append(
            SourceDoc(
                path=repo_rel,
                abs_path=str(file.resolve()),
                text=text,
                content_hash=_sha256(text),
                git_ref="worktree",
            )
        )
    return docs, "worktree"


def _git_docs(kb: KnowledgeBase, ctx: RegistryContext, report: IndexReport) -> tuple[list[SourceDoc], str]:
    repo = ctx.repo_path(kb)
    commit = run_git(repo, "rev-parse", f"{kb.index_ref}^{{commit}}").strip()
    root = kb.knowledge_root.strip("./")
    paths = run_git(
        repo, "-c", "core.quotepath=false", "ls-tree", "-r", "-z", "--name-only", commit, "--", root or "."
    ).split("\0")
    scan_root = ctx.scan_root(kb)
    docs: list[SourceDoc] = []
    for repo_rel in paths:
        file = Path(repo_rel)
        if file.suffix.lower() not in TEXT_SUFFIXES:
            continue
        scan_rel = PurePosixPath(repo_rel).relative_to(root).as_posix() if root else repo_rel
        if not matches_glob(scan_rel, kb.include) or matches_glob(scan_rel, kb.exclude):
            continue
        text = run_git(repo, "show", f"{commit}:{repo_rel}")
        docs.append(
            SourceDoc(
                path=repo_rel,
                abs_path=str((scan_root / scan_rel).resolve()),
                text=text,
                content_hash=_sha256(text),
                git_ref=f"{kb.index_ref}@{commit[:12]}",
            )
        )
    return docs, f"{kb.index_ref}@{commit[:12]}"


def _doc_type(partition: str) -> str:
    return {
        "spec": "spec",
        "adr": "adr",
        "api": "api",
        "guides": "guide",
        "reports": "report",
    }.get(partition, "doc")


def _build_rows(
    kb: KnowledgeBase,
    ctx: RegistryContext,
    doc: SourceDoc,
    chunks: list[Chunk],
    vectors: list[list[float]] | None = None,
) -> list[dict]:
    front, body = {}, doc.text
    if doc.path.lower().endswith((".md", ".markdown")):
        parsed = parse_markdown(doc.text)
        front, body = parsed.front_matter, parsed.body

    partition = ctx.partition_of(kb, doc.path)
    root = kb.knowledge_root.strip("./")
    rel_path = doc.path[len(root) + 1:] if root and doc.path.startswith(root + "/") else doc.path
    rule = ctx.rule_for(kb, doc.path)
    authority = (rule.authority if rule else None) or front.get("authority") or kb.default_authority
    title = str(front.get("title") or first_heading(body) or Path(doc.path).stem)
    doc_id = _doc_id(kb, doc.path)

    rows: list[dict] = []
    vector_rows = vectors if vectors is not None else [[] for _ in chunks]
    for chunk, vector in zip(chunks, vector_rows):
        heading = chunk.heading_path or title
        enriched = "\n".join(
            part
            for part in [
                f"# {heading}" if heading else "",
                " | ".join(chunk.table_header) if chunk.table_header else "",
                chunk.content,
            ]
            if part
        )
        rows.append(
            {
                "kb_id": kb.kb_id,
                "doc_id": doc_id,
                "path": doc.path,
                "rel_path": rel_path,
                "abs_path": doc.abs_path,
                "partition": partition,
                "chunk_index": chunk.index,
                "kind": chunk.kind,
                "heading_path": heading,
                "content": chunk.content,
                "enriched": enriched,
                "doc_type": str(front.get("doc_type") or _doc_type(partition)),
                "status": str(front.get("status") or "active"),
                "domain": ", ".join(as_str_list(front.get("domain"))),
                "systems": ", ".join(as_str_list(front.get("systems"))),
                "version": str(front.get("version") or ""),
                "authority": authority,
                "authoritative": authority == "contract",
                "effective_from": str(front.get("effective_from") or ""),
                "git_ref": doc.git_ref,
                "content_hash": doc.content_hash,
                "vector": vector,
            }
        )
    return rows


def _chunks_for(doc: SourceDoc) -> list[Chunk]:
    if doc.path.lower().endswith((".md", ".markdown")):
        return chunk_markdown(parse_markdown(doc.text).body)
    return chunk_plain(doc.text)


def normalize_kb_path(path: str) -> str:
    """把用户输入规范化为知识库内的 POSIX 相对路径。

    Args:
        path: 调用方提供的相对路径；反斜杠按路径分隔符处理。

    Returns:
        不含 ``.``、``..``、盘符或绝对路径前缀的安全相对路径。

    Raises:
        ValueError: 路径为空、包含父目录跳转、盘符或绝对路径。
    """
    raw = path.strip().replace("\\", "/")
    candidate = PurePosixPath(raw)
    if not raw or candidate.is_absolute() or Path(path).drive:
        raise ValueError("知识库路径必须是非空的相对路径，不能包含盘符")
    if any(part == ".." for part in candidate.parts):
        raise ValueError("知识库路径不能包含 ..")
    parts = [part for part in candidate.parts if part not in {"", "."}]
    if not parts:
        raise ValueError("知识库路径不能为空")
    return PurePosixPath(*parts).as_posix()


def read_source(ctx: RegistryContext, kb: KnowledgeBase, path: str) -> tuple[str, str]:
    """返回 (正文, git_ref)；git-object 模式读取已索引的 ref，保证与索引一致。

    Raises:
        ValueError: 路径越出知识库目录，或符号链接解析后指向库外。
    """
    normalized = normalize_kb_path(path)
    if kb.index_mode == "git-object":
        repo = ctx.repo_path(kb)
        commit = run_git(repo, "rev-parse", f"{kb.index_ref}^{{commit}}").strip()
        return run_git(repo, "show", f"{commit}:{normalized}"), f"{kb.index_ref}@{commit[:12]}"

    repo = ctx.repo_path(kb).resolve()
    knowledge_root = (repo / kb.knowledge_root).resolve()
    file = (repo / PurePosixPath(normalized)).resolve()
    try:
        file.relative_to(knowledge_root)
    except ValueError as exc:
        raise ValueError("读取路径越出知识库目录") from exc
    return file.read_text(encoding="utf-8", errors="replace"), "worktree"


def index_kb(ctx: RegistryContext, kb: KnowledgeBase, full: bool = False) -> IndexReport:
    """解析并索引知识库文档，同步维护 SQLite 分块和可选向量。

    Args:
        ctx: 注册表上下文，提供仓库路径与存储位置。
        kb: 待索引的知识库定义。
        full: 为真时重建全部分块及已启用的向量，用于模型或维度变更后。

    Returns:
        本次索引的统计结果，包含增删改、跳过数量与错误列表。
    """
    ctx.registry.require_storage()
    profile = ctx.registry.embedding.active() if kb.vector_enabled else None
    state = StateStore(ctx.registry.storage.sqlite_path)
    report = IndexReport(kb_id=kb.kb_id, indexed_ref=kb.index_ref)

    try:
        if kb.index_mode == "git-object":
            docs, rev = _git_docs(kb, ctx, report)
        else:
            docs, rev = _filesystem_docs(kb, ctx, report)
        report.indexed_ref = rev

        previous = state.docs(kb.kb_id)
        previous_state = state.kb_state(kb.kb_id)
        current = {doc.path: doc for doc in docs}
        removed = [path for path in previous if path not in current]
        if kb.vector_enabled and previous_state and previous_state["vector_dim"] not in (None, profile.dim):
            if not full:
                raise RuntimeError(
                    f"{kb.kb_id} 向量维度已变化（{previous_state['vector_dim']} → {profile.dim}），请执行 reindex --full"
                )

        pending: list[tuple[SourceDoc, list[Chunk], bool, str | None]] = []
        for doc in docs:
            previous_doc = previous.get(doc.path)
            content_changed = (
                full or previous_doc is None or previous_doc["content_hash"] != doc.content_hash
            )
            chunks_ready = bool(
                previous_doc is not None
                and state.doc_chunks_ready(kb.kb_id, previous_doc["doc_id"], previous_doc["chunk_count"])
            )
            vector_hash = _vector_hash(profile, doc.content_hash) if profile else None
            vector_needed = bool(
                profile
                and (
                    full
                    or previous_doc is None
                    or not previous_doc["vector_ready"]
                    or previous_doc["vector_hash"] != vector_hash
                )
            )
            if content_changed or not chunks_ready or vector_needed:
                pending.append((doc, _chunks_for(doc), vector_needed, vector_hash))

        store: VectorStore | None = None
        if profile and (full or removed or any(item[2] for item in pending)):
            store = VectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, profile.dim)
            if full:
                store.reset()
        elif removed and previous_state and previous_state["vector_dim"]:
            store = VectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, previous_state["vector_dim"])

        vectors_by_path: dict[str, list[list[float]]] = {}
        vector_pending = [item for item in pending if item[2]]
        texts = [chunk.content for doc, chunks, _, _ in vector_pending for chunk in chunks]
        if texts:
            embedder = build_embedder(profile, ctx.registry.storage.model_cache_path)
            embedded = embedder.embed(texts)
            cursor = 0
            for doc, chunks, _, _ in vector_pending:
                vectors_by_path[doc.path] = embedded[cursor:cursor + len(chunks)]
                cursor += len(chunks)

        for doc, chunks, vector_needed, vector_hash in pending:
            previous_doc = previous.get(doc.path)
            doc_id = _doc_id(kb, doc.path)
            rows = _build_rows(kb, ctx, doc, chunks, vectors_by_path.get(doc.path))
            if vector_needed and store:
                if rows:
                    store.upsert_doc(rows)
                else:
                    store.delete_docs([doc_id])
            state.replace_chunks(kb.kb_id, doc_id, rows)

            if profile:
                ready = vector_needed or bool(previous_doc and previous_doc["vector_ready"])
                saved_vector_hash = vector_hash if vector_needed else previous_doc["vector_hash"]
            elif previous_doc and previous_doc["content_hash"] == doc.content_hash:
                ready = bool(previous_doc["vector_ready"])
                saved_vector_hash = previous_doc["vector_hash"]
            else:
                ready = False
                saved_vector_hash = None
            state.put_doc(
                kb.kb_id,
                doc.path,
                doc_id,
                ctx.partition_of(kb, doc.path),
                doc.content_hash,
                doc.git_ref,
                len(rows),
                vector_hash=saved_vector_hash,
                vector_ready=ready,
            )
            report.chunks += len(rows)
            if previous_doc:
                report.updated += 1
            else:
                report.added += 1

        if removed:
            if store:
                store.delete_docs([previous[path]["doc_id"] for path in removed])
            state.drop_docs(kb.kb_id, removed)
            report.deleted = len(removed)
        report.skipped = len(docs) - len(pending)

        rows_now = state.docs(kb.kb_id)
        vector_dim = profile.dim if profile else (previous_state["vector_dim"] if previous_state else None)
        state.set_kb_state(
            kb.kb_id,
            rev,
            len(rows_now),
            sum(row["chunk_count"] for row in rows_now.values()),
            vector_dim,
        )
        state.commit()
        return report
    finally:
        state.close()
