"""kb_write_candidate：把 Agent 产出写入提案队列，不直接修改知识库正文。"""

from __future__ import annotations

from typing import Any

from ..config import RegistryContext
from ..services.proposals import create_proposal


def kb_write_candidate(
    ctx: RegistryContext,
    kb_id: str,
    target_path: str,
    content: str,
    reason: str,
    task_id: str | None = None,
) -> dict[str, Any]:
    """创建共享写提案，等待人工或 Web 审核。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        target_path: 知识目录相对目标路径（如 ``decisions/adr.md``），必须在允许写入的目录内。
        content: 提案内容。
        reason: 提交理由。
        task_id: 可选任务标识，便于把提案与 Worker 任务关联。

    Returns:
        新建提案，包含 proposal_id、status 和 base_version。
    """
    return create_proposal(ctx, kb_id, target_path, content, reason, task_id=task_id)
