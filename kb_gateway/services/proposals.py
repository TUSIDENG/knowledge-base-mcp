"""共享写：提案创建、base_version 校验、批准归档与审计。

Agent 只能提交提案，不能直接改知识库目录；批准由 Web 人工触发。本模块负责
把提案落到仓库文件、写入审计并把变更送入持久化索引队列。
"""

from __future__ import annotations

import difflib
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import Any

from ..common import TEXT_SUFFIXES
from ..config import KnowledgeBase, RegistryContext
from ..storage.proposals import ProposalStore
from .automation import enqueue_reindex


def _store(ctx: RegistryContext) -> ProposalStore:
    """按注册表存储位置构造提案存储。

    Args:
        ctx: 注册表上下文。

    Returns:
        使用与索引任务相同 SQLite 文件的提案存储。
    """
    ctx.registry.require_storage()
    return ProposalStore(ctx.registry.storage.sqlite_path)


def _split_target(kb: KnowledgeBase, target_path: str) -> tuple[str, str]:
    """校验目标路径并拆分为知识目录相对路径与仓库相对路径。

    调用方按 ``kb_read`` 的习惯传知识目录内路径（如 ``decisions/adr.md``）；
    为兼容直接传仓库相对路径的调用，若已带 ``knowledge_root`` 前缀则先剥离。

    Args:
        kb: 目标知识库配置。
        target_path: 调用方提供的路径。

    Returns:
        ``(知识目录相对路径, 仓库相对路径)``。

    Raises:
        ValueError: 路径为空、越界、指向目录或不是文本文档。
    """
    raw = str(target_path or "").replace("\\", "/").strip()
    if not raw:
        raise ValueError("target_path 不能为空")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise ValueError("target_path 必须是仓库内相对路径")
    raw = raw.rstrip("/")
    path = PurePosixPath(raw)
    if any(part in {"..", ""} for part in path.parts):
        raise ValueError("target_path 必须是仓库内不含 .. 的相对路径")
    root = kb.knowledge_root.strip("./")
    kb_rel = raw
    if root and (raw == root or raw.startswith(root + "/")):
        kb_rel = "" if raw == root else raw[len(root) + 1 :]
    if not kb_rel:
        raise ValueError("target_path 必须指向知识目录内的文件")
    if PurePosixPath(kb_rel).suffix.lower() not in TEXT_SUFFIXES:
        raise ValueError("提案只支持文本知识文档")
    repo_rel = f"{root}/{kb_rel}" if root else kb_rel
    return kb_rel, repo_rel


def _repo_rel_for(kb: KnowledgeBase, stored_path: str) -> str:
    """把已存储的知识目录相对路径转换为仓库相对路径。

    Args:
        kb: 知识库配置。
        stored_path: 提案中保存的 target_path。

    Returns:
        仓库相对路径，用于定位文件和匹配前缀规则。
    """
    root = kb.knowledge_root.strip("./")
    raw = stored_path.replace("\\", "/").strip("/")
    if root and raw.startswith(root + "/"):
        return raw
    return f"{root}/{raw}" if root else raw


def _write_policy(ctx: RegistryContext, kb: KnowledgeBase, repo_rel: str) -> str:
    """按前缀规则或默认值解析目录写入策略。

    Args:
        ctx: 注册表上下文。
        kb: 知识库配置。
        repo_rel: 仓库相对路径。

    Returns:
        ``no``、``proposal_only`` 或 ``allow``。
    """
    rule = ctx.rule_for(kb, repo_rel)
    return rule.write if rule and rule.write else kb.default_write


def _ensure_can_propose(ctx: RegistryContext, kb: KnowledgeBase, repo_rel: str) -> None:
    """拒绝写入策略为 no 的目录，防止提案污染契约目录。

    Args:
        ctx: 注册表上下文。
        kb: 知识库配置。
        repo_rel: 仓库相对路径。

    Raises:
        ValueError: 该目录不允许写提案。
    """
    if _write_policy(ctx, kb, repo_rel) == "no":
        raise ValueError(f"{repo_rel} 所在目录不允许写入提案；契约类文件需人工修改")


def _content_version(content: str) -> str:
    """计算文本内容的 SHA-256，作为 base_version。

    Args:
        content: 文本内容。

    Returns:
        十六进制摘要。
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _file_version(path: Path) -> str | None:
    """计算磁盘文件当前版本；文件不存在时返回 None。

    Args:
        path: 目标文件路径。

    Returns:
        文件字节 SHA-256，或 None。
    """
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unified_diff(repo_rel: str, before: str, after: str) -> str:
    """生成可直接交给 diff2html 渲染的 unified diff。

    Args:
        repo_rel: 仓库相对路径，用于 diff 文件头。
        before: 当前文件内容。
        after: 提案内容。

    Returns:
        unified diff 文本。
    """
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{repo_rel}",
        tofile=f"b/{repo_rel}",
        lineterm="\n",
    )
    return "".join(lines)


def _audit(
    store: ProposalStore,
    actor: str,
    action: str,
    proposal: dict[str, Any],
    detail: dict[str, Any] | None = None,
) -> None:
    """为提案动作写审计，统一目标类型与 kb_id。

    Args:
        store: 提案存储。
        actor: 操作者。
        action: 动作标识。
        proposal: 提案字典。
        detail: 附加信息。
    """
    store.record_audit(
        actor,
        action,
        "proposal",
        proposal["proposal_id"],
        proposal["kb_id"],
        detail or {"target_path": proposal["target_path"], "status": proposal["status"]},
    )


def _refresh_stale(ctx: RegistryContext, store: ProposalStore, proposal: dict[str, Any]) -> dict[str, Any]:
    """在文件已被其他写入改变时把 pending 提案置为 stale。

    Args:
        ctx: 注册表上下文。
        store: 提案存储。
        proposal: 提案字典。

    Returns:
        刷新后的提案；未变化或非 pending 时原样返回。
    """
    if proposal["status"] != "pending":
        return proposal
    kb = ctx.kb(proposal["kb_id"])
    current = _file_version(ctx.repo_path(kb) / _repo_rel_for(kb, proposal["target_path"]))
    if current == proposal["base_version"]:
        return proposal
    if store.mark_stale(proposal["proposal_id"]):
        store.record_audit(
            "system",
            "proposal.stale",
            "proposal",
            proposal["proposal_id"],
            proposal["kb_id"],
            {"base_version": proposal["base_version"], "current_version": current},
        )
    return store.get(proposal["proposal_id"])


def create_proposal(
    ctx: RegistryContext,
    kb_id: str,
    target_path: str,
    content: str,
    reason: str,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """创建提案而不写知识库正文。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        target_path: 知识目录相对路径（也兼容带 knowledge_root 前缀的仓库相对路径）。
        content: 提案内容。
        reason: 提交理由。
        task_id: 可选任务标识。
        agent_id: 提交者标识，默认取 ``KB_AGENT_ID``。

    Returns:
        新建的完整提案。

    Raises:
        ValueError: 参数非法、目录不允许写入或内容与现状一致。
    """
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("reason 不能为空")
    if not isinstance(content, str):
        raise ValueError("content 必须是字符串")
    kb = ctx.kb(kb_id)
    kb_rel, repo_rel = _split_target(kb, target_path)
    _ensure_can_propose(ctx, kb, repo_rel)
    path = ctx.repo_path(kb) / repo_rel
    before = path.read_text(encoding="utf-8") if path.is_file() else ""
    if before == content:
        raise ValueError("提案内容与当前文件一致，无需提交")
    store = _store(ctx)
    proposal = store.create(
        kb_id=kb_id,
        target_path=kb_rel,
        content=content,
        content_hash=_content_version(content),
        base_version=_file_version(path),
        base_content=before,
        diff=_unified_diff(repo_rel, before, content),
        reason=reason,
        agent_id=agent_id or os.environ.get("KB_AGENT_ID") or "unknown",
        task_id=task_id,
    )
    _audit(store, proposal["agent_id"], "proposal.created", proposal)
    return proposal


def list_proposals(
    ctx: RegistryContext,
    status: str | None = None,
    kb_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """列出提案摘要，并先刷新已过期的 pending 项。

    Args:
        ctx: 注册表上下文。
        status: 可选状态过滤。
        kb_id: 可选知识库过滤。
        limit: 最大返回数量。

    Returns:
        按创建时间倒序的提案摘要。
    """
    store = _store(ctx)
    # 无论按什么状态过滤，都先刷新 pending，避免 stale 项无法被筛选出来。
    for proposal in store.list(status="pending", kb_id=kb_id, limit=limit):
        _refresh_stale(ctx, store, proposal)
    return store.list(status=status, kb_id=kb_id, limit=limit)


def get_proposal(ctx: RegistryContext, proposal_id: str) -> dict[str, Any]:
    """读取单条提案并附带审计记录。

    Args:
        ctx: 注册表上下文。
        proposal_id: 提案标识。

    Returns:
        包含 ``proposal`` 与 ``audit`` 的字典。
    """
    store = _store(ctx)
    proposal = _refresh_stale(ctx, store, store.get(proposal_id))
    return {
        "proposal": proposal,
        "audit": store.list_audit(target_type="proposal", target_id=proposal_id),
    }


def approve_proposal(
    ctx: RegistryContext,
    proposal_id: str,
    reviewer: str = "web",
    note: str | None = None,
) -> dict[str, Any]:
    """批准提案、写入文件、记录审计并触发索引。

    Args:
        ctx: 注册表上下文。
        proposal_id: 提案标识。
        reviewer: 审核人标识。
        note: 审核说明。

    Returns:
        包含已批准提案、索引任务或索引错误的字典。

    Raises:
        ValueError: 提案非 pending 或 base_version 已过期。
        KeyError: 提案不存在。
    """
    store = _store(ctx)
    proposal = _refresh_stale(ctx, store, store.get(proposal_id))
    if proposal["status"] != "pending":
        raise ValueError(f"提案当前状态为 {proposal['status']}，不能批准")
    kb = ctx.kb(proposal["kb_id"])
    repo_rel = _repo_rel_for(kb, proposal["target_path"])
    _ensure_can_propose(ctx, kb, repo_rel)
    path = ctx.repo_path(kb) / repo_rel
    if _file_version(path) != proposal["base_version"]:
        store.mark_stale(proposal_id)
        _audit(store, "system", "proposal.stale", proposal)
        raise ValueError("提案已过期（stale），请重新生成后再批准")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(proposal["content"], encoding="utf-8", newline="\n")
    approved = store.review(proposal_id, "approved", reviewer, note)
    _audit(store, reviewer, "proposal.approved", approved, {"target_path": proposal["target_path"]})
    index_job: dict[str, Any] | None = None
    index_error: str | None = None
    try:
        index_job = enqueue_reindex(ctx, approved["kb_id"], source="proposal")
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        index_error = str(exc).strip("'\"")
        store.record_audit(
            "system",
            "proposal.index_failed",
            "proposal",
            proposal_id,
            approved["kb_id"],
            {"error": index_error},
        )
    return {
        "proposal": approved,
        "index_job": index_job,
        "index_error": index_error,
        # git-object 库只索引已提交内容，批准写入工作区后仍需人工提交。
        "pending_commit": kb.index_mode == "git-object",
    }


def reject_proposal(
    ctx: RegistryContext,
    proposal_id: str,
    reviewer: str = "web",
    note: str | None = None,
) -> dict[str, Any]:
    """拒绝 pending 或 stale 提案。

    Args:
        ctx: 注册表上下文。
        proposal_id: 提案标识。
        reviewer: 审核人标识。
        note: 审核说明。

    Returns:
        包含已拒绝提案的字典。
    """
    store = _store(ctx)
    rejected = store.review(proposal_id, "rejected", reviewer, note, allow_statuses=("pending", "stale"))
    _audit(store, reviewer, "proposal.rejected", rejected)
    return {"proposal": rejected}


def record_kb_audit(
    ctx: RegistryContext,
    actor: str,
    action: str,
    kb_id: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """记录 Web 或 API 对注册表的增改操作。

    Args:
        ctx: 注册表上下文。
        actor: 操作者。
        action: ``kb.created`` 或 ``kb.updated``。
        kb_id: 知识库标识。
        detail: 变更摘要。
    """
    _store(ctx).record_audit(actor, action, "knowledge_base", kb_id, kb_id, detail or {})


def pending_count(ctx: RegistryContext, kb_id: str | None = None) -> int:
    """返回待审核提案数量。

    Args:
        ctx: 注册表上下文。
        kb_id: 可选知识库过滤。

    Returns:
        pending 数量。
    """
    return _store(ctx).count_pending(kb_id)


def list_kb_audit(ctx: RegistryContext, kb_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """列出知识库配置变更审计。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        limit: 最大返回数量。

    Returns:
        按时间倒序的审计记录。
    """
    return _store(ctx).list_audit(kb_id=kb_id, limit=limit)
