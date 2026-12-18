"""索引构建：文件 / git 对象采集、解析分块、向量化与增量更新。"""

from __future__ import annotations

import hashlib
import mimetypes
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..common import TEXT_SUFFIXES, as_str_list, matches_glob, run_git
from ..config import EmbeddingProfile, KnowledgeBase, RegistryContext
from ..core.chunker import Chunk, chunk_markdown, chunk_plain
from ..core.embedder import build_embedder, build_vision_embedder
from ..core.image_parser import extract_images
from ..core.ocr import build_ocr_reader, ocr_signature
from ..core.parser import first_heading, parse_markdown
from ..models.generation import text_generation, vision_generation
from ..storage.state import StateStore
from ..storage.vector import ImageVectorStore, VectorStore
from .maintenance import schedule_maintenance


@dataclass
class IndexReport:
    kb_id: str
    indexed_ref: str
    added: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    chunks: int = 0
    images: int = 0
    image_vectors: int = 0
    maintenance_job: str | None = None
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
            "images": self.images,
            "image_vectors": self.image_vectors,
            "maintenance_job": self.maintenance_job,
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
        [
            profile.profile_id,
            profile.type,
            profile.modality,
            profile.model or "",
            profile.revision or "",
            str(profile.dim),
            content_hash,
        ]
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
            image_suffix = file.suffix.lower().lstrip(".")
            if ctx.registry.embedding.image.enabled and image_suffix in ctx.registry.embedding.image.formats:
                continue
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


def _chunks_for(doc: SourceDoc, include_images: bool = False, ocr: dict[str, str] | None = None) -> list[Chunk]:
    if doc.path.lower().endswith((".md", ".markdown")):
        body = parse_markdown(doc.text).body
        chunks = chunk_markdown(body)
        if include_images:
            # caption 始终进入文本分块：未配置视觉模型时仍可通过 BM25 / 文本向量找到图片。
            for ref in extract_images(body, doc.path):
                heading = chunks[-1].heading_path if chunks else ""
                ocr_text = (ocr or {}).get(ref.repo_rel, "")
                content = f"[图片] {ref.caption}\n路径：{ref.repo_rel}"
                if ocr_text:
                    content = f"[图片] {ref.caption}\nOCR：{ocr_text}\n路径：{ref.repo_rel}"
                chunks.append(
                    Chunk(
                        index=len(chunks),
                        content=content,
                        heading_path=heading,
                        kind="image",
                    )
                )
        return chunks
    return chunk_plain(doc.text)


def _caption_with_ocr(caption: str, ocr_text: str | None) -> str:
    """把 OCR 文本并入图片 caption，使其参与图片侧文本召回。"""
    text = (ocr_text or "").strip()
    return f"{caption} {text}".strip() if text else caption


def _apply_ocr(
    ctx: RegistryContext,
    kb: KnowledgeBase,
    docs: list[SourceDoc],
    image_config,
    ocr_profile: EmbeddingProfile | None,
    report: IndexReport,
) -> dict[str, dict[str, str]]:
    """对文档中的图片做 OCR，返回 文档路径 → {图片路径: 识别文本}。

    识别器只构造一次；依赖缺失或模型不可用时记录一次错误并整体降级，
    不影响文本与视觉向量链路。

    Args:
        ctx: 注册表上下文。
        kb: 知识库定义。
        docs: 本次索引涉及的文档。
        image_config: 图片入库策略，关闭时跳过 OCR。
        ocr_profile: 已配置的 OCR profile；为空表示未启用。
        report: 索引报告，用于记录降级原因。

    Returns:
        仅包含有识别结果文档的映射。
    """
    if ocr_profile is None or not image_config.enabled:
        return {}
    try:
        reader = build_ocr_reader(ocr_profile, ctx.registry.storage.cache_dir())
    except Exception as exc:  # noqa: BLE001 - OCR 不可用只降级，不中断索引
        report.errors.append(f"OCR 不可用，图片仅保留 caption：{exc}")
        return {}

    result: dict[str, dict[str, str]] = {}
    for doc in docs:
        if not doc.path.lower().endswith((".md", ".markdown")):
            continue
        texts: dict[str, str] = {}
        for ref in extract_images(parse_markdown(doc.text).body, doc.path):
            try:
                data, _abs = _read_image_bytes(ctx, kb, doc, ref.repo_rel)
            except (OSError, RuntimeError, ValueError):
                continue
            try:
                text = reader(data)
            except Exception as exc:  # noqa: BLE001 - 单张图片失败不影响其他图片
                report.errors.append(f"OCR 识别失败 {ref.repo_rel}：{exc}")
                continue
            if text:
                texts[ref.repo_rel] = text
        if texts:
            result[doc.path] = texts
    return result


def _read_image_bytes(
    ctx: RegistryContext, kb: KnowledgeBase, doc: SourceDoc, repo_rel: str
) -> tuple[bytes, str]:
    """按文档相同的版本读取图片，Git 模式不依赖可能漂移的工作区文件。"""
    repo = ctx.repo_path(kb)
    abs_path = (repo / PurePosixPath(repo_rel)).resolve()
    try:
        abs_path.relative_to(repo)
    except ValueError as exc:
        raise ValueError(f"图片路径越出仓库：{repo_rel}") from exc
    if kb.index_mode == "git-object":
        commit = doc.git_ref.split("@", 1)[-1]
        completed = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{repo_rel}"],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.decode("utf-8", errors="replace").strip()[:200])
        return completed.stdout, str(abs_path)
    return abs_path.read_bytes(), str(abs_path)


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
    vision_profile = ctx.registry.embedding.vision()
    current_text_gen = text_generation(profile)
    current_vision_gen = vision_generation(vision_profile)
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
        # 模型或维度变化必须全量重建，避免不同代次向量混入同一索引。
        if (
            kb.vector_enabled
            and previous_state
            and previous_state["model_generation"]
            and previous_state["model_generation"] != current_text_gen
        ):
            if not full:
                raise RuntimeError(
                    f"{kb.kb_id} 文本向量模型代次已变化（{previous_state['model_generation']}"
                    f" → {current_text_gen}），请执行 reindex --full 重建索引"
                )
        if kb.vector_enabled and previous_state and previous_state["vector_dim"] not in (None, profile.dim):
            if not full:
                raise RuntimeError(
                    f"{kb.kb_id} 向量维度已变化（{previous_state['vector_dim']} → {profile.dim}），请执行 reindex --full"
                )

        image_config = ctx.registry.embedding.image
        vision_rebuild = bool(
            previous_state and previous_state["vision_generation"] != current_vision_gen
        )
        image_reset = full or vision_rebuild or bool(
            not image_config.enabled and previous_state and previous_state["image_count"]
        )
        if image_reset:
            # 视觉代次切换只清图片元数据与图片向量，文本索引仍按自身代次处理。
            state.drop_images(kb.kb_id)

        ocr_profile = ctx.registry.embedding.ocr()
        ocr_texts = _apply_ocr(ctx, kb, docs, image_config, ocr_profile, report)
        if ocr_texts:
            # OCR 结果属于文档派生理化文本，把它并入内容哈希，配置或识别结果变化才会重建分块。
            signature = ocr_signature(ocr_profile)
            for doc in docs:
                texts = ocr_texts.get(doc.path)
                if not texts:
                    continue
                joined = "\n".join(f"{path}\0{text}" for path, text in sorted(texts.items()))
                doc.content_hash = _sha256(f"{doc.text}\0ocr:{signature}\0{joined}")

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
                pending.append(
                    (
                        doc,
                        _chunks_for(doc, image_config.enabled, ocr_texts.get(doc.path)),
                        vector_needed,
                        vector_hash,
                    )
                )

        store: VectorStore | None = None
        if profile and (full or removed or any(item[2] for item in pending)):
            store = VectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, profile.dim)
            if full:
                store.reset()
        elif removed and previous_state and previous_state["vector_dim"]:
            store = VectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, previous_state["vector_dim"])

        vectors_by_path: dict[str, list[list[float]]] = {}
        wrote_text = False
        wrote_images = False
        vector_pending = [item for item in pending if item[2]]
        texts = [chunk.content for doc, chunks, _, _ in vector_pending for chunk in chunks]
        if texts:
            embedder = build_embedder(profile, str(ctx.registry.storage.cache_dir()))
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
                    wrote_text = True
                else:
                    store.delete_docs([doc_id])
                    wrote_text = True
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

        image_dim = vision_profile.dim if vision_profile else (
            previous_state["image_dim"] if previous_state else None
        )
        image_store: ImageVectorStore | None = None
        if image_dim and (image_reset or removed):
            image_store = ImageVectorStore(ctx.registry.storage.lancedb_path, kb.kb_id, image_dim)
            if image_reset:
                image_store.reset()

        vision_embedder = None
        vision_attempted = False
        vision_failed = False
        image_vector_cache: dict[str, list[float]] = {}
        for doc in docs:
            previous_doc = previous.get(doc.path)
            doc_id = _doc_id(kb, doc.path)
            previous_images = state.images_for_doc(kb.kb_id, doc_id)
            content_changed = (
                full or previous_doc is None or previous_doc["content_hash"] != doc.content_hash
            )
            images_needed = image_reset or content_changed or bool(
                current_vision_gen and any(not row["vector_ready"] for row in previous_images)
            )

            refs = []
            if image_config.enabled and doc.path.lower().endswith((".md", ".markdown")):
                refs = extract_images(parse_markdown(doc.text).body, doc.path)
            images_by_hash: dict[str, dict] = {}
            for ref in refs:
                try:
                    suffix = PurePosixPath(ref.repo_rel).suffix.lower().lstrip(".")
                    if suffix not in image_config.formats:
                        continue
                    data, abs_path = _read_image_bytes(ctx, kb, doc, ref.repo_rel)
                    if len(data) > image_config.max_size_mb * 1024 * 1024:
                        report.errors.append(f"图片超过大小限制：{ref.repo_rel}")
                        continue
                    image_hash = hashlib.sha256(data).hexdigest()
                    if image_hash in images_by_hash:
                        continue
                    images_by_hash[image_hash] = {
                        "kb_id": kb.kb_id,
                        "image_hash": image_hash,
                        "rel_path": ref.repo_rel,
                        "abs_path": abs_path,
                        "mime": mimetypes.guess_type(ref.repo_rel)[0] or "application/octet-stream",
                        "width": None,
                        "height": None,
                        "caption": _caption_with_ocr(ref.caption, ocr_texts.get(doc.path, {}).get(ref.repo_rel)),
                        "doc_id": doc_id,
                        "path": doc.path,
                        "partition": ctx.partition_of(kb, doc.path),
                        "git_ref": doc.git_ref,
                        "content_hash": doc.content_hash,
                        "vector_ready": False,
                        "vision_generation": current_vision_gen,
                        "_bytes": data,
                    }
                except (OSError, RuntimeError, ValueError) as exc:
                    report.errors.append(f"图片读取失败 {ref.repo_rel}：{exc}")

            image_rows = list(images_by_hash.values())
            previous_signature = {
                (row["image_hash"], row["rel_path"], row["caption"]) for row in previous_images
            }
            current_signature = {
                (row["image_hash"], row["rel_path"], row["caption"]) for row in image_rows
            }
            if not images_needed and current_signature == previous_signature:
                continue

            if image_rows and current_vision_gen and not vision_attempted:
                vision_attempted = True
                try:
                    vision_embedder = build_vision_embedder(
                        vision_profile, ctx.registry.storage.cache_dir()
                    )
                except Exception as exc:  # noqa: BLE001 - 视觉运行时失败只降级图片向量
                    vision_failed = True
                    report.errors.append(f"视觉模型不可用，图片仅保留 caption：{exc}")

            encoded_ok = bool(image_rows and vision_embedder and not vision_failed)
            if encoded_ok:
                missing = [row for row in image_rows if row["image_hash"] not in image_vector_cache]
                if missing:
                    try:
                        encoded = vision_embedder.encode_images([row["_bytes"] for row in missing])
                        image_vector_cache.update(
                            {row["image_hash"]: vector for row, vector in zip(missing, encoded)}
                        )
                    except Exception as exc:  # noqa: BLE001 - 编码失败保留文本可检索性
                        vision_failed = True
                        report.errors.append(f"图片向量编码失败，已降级为 caption：{exc}")
                        encoded_ok = False

            if encoded_ok and all(row["image_hash"] in image_vector_cache for row in image_rows):
                if image_store is None:
                    image_store = ImageVectorStore(
                        ctx.registry.storage.lancedb_path, kb.kb_id, vision_profile.dim
                    )
                vector_rows = []
                for row in image_rows:
                    vector_rows.append(
                        {
                            key: value
                            for key, value in row.items()
                            if key not in {"width", "height", "content_hash", "vector_ready", "_bytes"}
                        }
                        | {"vector": image_vector_cache[row["image_hash"]]}
                    )
                image_store.upsert_doc(vector_rows)
                wrote_images = True
                for row in image_rows:
                    row["vector_ready"] = True
                report.image_vectors += len(vector_rows)
            else:
                if image_store is None and image_dim and any(
                    row["vector_ready"] for row in previous_images
                ):
                    image_store = ImageVectorStore(
                        ctx.registry.storage.lancedb_path, kb.kb_id, image_dim
                    )
                if image_store:
                    image_store.delete_docs([doc_id])
                    wrote_images = True

            for row in image_rows:
                row.pop("_bytes", None)
            state.replace_doc_images(kb.kb_id, doc_id, image_rows)
            report.images += len(image_rows)

        if removed:
            removed_ids = [previous[path]["doc_id"] for path in removed]
            if store:
                store.delete_docs(removed_ids)
                wrote_text = True
            if image_store:
                image_store.delete_docs(removed_ids)
                wrote_images = True
            state.delete_doc_images(kb.kb_id, removed_ids)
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
            model_generation=current_text_gen,
            vision_generation=current_vision_gen,
            image_dim=vision_profile.dim if vision_profile else None,
            image_count=state.count_images(kb.kb_id),
        )
        state.commit()
        if wrote_text or wrote_images:
            try:
                job = schedule_maintenance(ctx, kb)
            except Exception as exc:  # noqa: BLE001 - 维护入队失败不能回滚已完成的索引
                report.errors.append(f"向量维护任务入队失败：{exc}")
            else:
                if job:
                    report.maintenance_job = job["job_id"]
        return report
    finally:
        state.close()
