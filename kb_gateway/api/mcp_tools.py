"""MCP 工具声明层：参数透传到 tool 包，并持有服务级单例。"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from .. import __version__, tool
from ..config import load_registry
from ..services.automation import AutomationService

INSTRUCTIONS = (
    "本服务提供共享知识库的检索能力。step1 先调用 kb_list 确认 kb_id 与可检索分区；"
    "step2 用 kb_search 带 kb_id + prefixes 做窄范围检索；step3 用 kb_read 按 path 或 doc_id 取原文。"
    "当前只服务各库配置的 index_ref；working/feature 等其他 ref 会明确拒绝，serve_refs 不改变该边界。"
    "结果中的 git_ref 是溯源依据，回答时请引用 path 与 heading。"
    "首次接入或新增知识目录时，调用 kb_register 写回注册表，再用 kb_reindex 触发索引。"
    "需要沉淀结论时调用 kb_write_candidate 提交提案，target_path 只能落在允许写入的目录，"
    "契约类目录会直接拒绝；提案需在 Web 审核，不能绕过。"
    "新增知识库时默认已在同机安装 post-commit/post-merge（install_hooks=false 可跳过）；"
    "仓库在客户端机器、无法写服务端 .git/hooks 时改用 kb_hooks_template 获取脚本内容与目标路径，"
    "再由 Agent 以 LF 换行写入本地仓库的 .git/hooks。"
    "并行开发能力仅作实验性保留、暂缓且未经完整测试；知识共享场景不要依赖 worktree、黑板或产物合并。"
    "如确需实验，调度方可用 CLI `kb-gateway worktree add` 准备独立目录，"
    "子代理通过 kb_blackboard_lease / write / read / inspect 交换数据，产物用 artifact collect/merge 处理。"
)

mcp = MCPServer("kb-gateway", version=__version__, instructions=INSTRUCTIONS)
automation = AutomationService()


def _run(handler) -> dict[str, Any]:
    """在每次 MCP 调用中加载独立注册表，并把可读错误返回客户端。"""
    try:
        return handler(load_registry())
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return {"error": str(exc).strip("'\"")}


@mcp.tool()
def kb_init_guide(
    source_type: str = "embedded",
    repo: str | None = None,
    knowledge_root: str = "knowledge",
    check: bool = False,
) -> dict[str, Any]:
    """返回创建知识库的完整指引与模板（不写文件）；check=true 时只读校验指定仓库。"""
    return _run(lambda ctx: tool.kb_init_guide(ctx, source_type, repo, knowledge_root, check))


@mcp.tool()
def kb_hooks_template(kb_id: str, url: str = "http://127.0.0.1:8787") -> dict[str, Any]:
    """返回 post-commit / post-merge 脚本内容与目标路径（不写文件），由 Agent 写入本地仓库。"""
    return _run(lambda ctx: tool.kb_hooks_template(ctx, kb_id, url))


@mcp.tool()
def kb_register(
    kb_id: str,
    repo: str | None = None,
    knowledge_root: str | None = None,
    source_type: str | None = None,
    index_mode: str | None = None,
    index_ref: str | None = None,
    serve_refs: list[str] | None = None,
    display_name: str | None = None,
    vector_enabled: bool | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    default_authority: str | None = None,
    default_write: str | None = None,
    allow_working_ref: bool | None = None,
    prefix_rules: list[dict] | None = None,
    install_hooks: bool | None = None,
    gateway_url: str = "http://127.0.0.1:8787",
) -> dict[str, Any]:
    """注册或更新知识库；新增时默认同机安装 hooks，install_hooks=false 可跳过。serve_refs/allow_working_ref 仅为预留，当前只服务 index_ref。"""
    try:
        ctx = load_registry()
    except FileNotFoundError:
        from ..cli import initialize_registry

        initialize_registry()
        ctx = load_registry()
    try:
        return tool.kb_register(
            ctx,
            kb_id,
            repo=repo,
            knowledge_root=knowledge_root,
            source_type=source_type,
            index_mode=index_mode,
            index_ref=index_ref,
            serve_refs=serve_refs,
            display_name=display_name,
            vector_enabled=vector_enabled,
            include=include,
            exclude=exclude,
            default_authority=default_authority,
            default_write=default_write,
            allow_working_ref=allow_working_ref,
            prefix_rules=prefix_rules,
            install_hooks=install_hooks,
            gateway_url=gateway_url,
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return {"error": str(exc).strip("'\"")}


@mcp.tool()
def kb_list(include_prefixes: bool = False) -> dict[str, Any]:
    """列出已注册知识库、向量开关、索引状态、dirty 与队列数量。"""
    return _run(lambda ctx: tool.kb_list(ctx, include_prefixes))


@mcp.tool()
def kb_search(
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
    ref: str | None = None,
    modalities: list[str] | None = None,
) -> dict[str, Any]:
    """在单个知识库内混合检索；modalities 可加入 image 检索架构图等图片。"""
    return _run(
        lambda ctx: tool.kb_search(ctx, kb_id, query, prefixes, filters, top_k, mode, ref, modalities)
    )


@mcp.tool()
def kb_read(
    kb_id: str | None = None,
    path: str | None = None,
    doc_id: str | None = None,
    with_frontmatter: bool = True,
    ref: str | None = None,
) -> dict[str, Any]:
    """按安全路径或 doc_id 读取主 index_ref 文档；拒绝路径穿越与其他 ref。"""
    return _run(lambda ctx: tool.kb_read(ctx, kb_id, path, doc_id, with_frontmatter, ref))


@mcp.tool()
def kb_stat(kb_id: str, prefixes: list[str] | None = None) -> dict[str, Any]:
    """返回单库文档统计、observed/indexed 版本、dirty、队列计数与最后错误。"""
    return _run(lambda ctx: tool.kb_stat(ctx, kb_id, prefixes))


@mcp.tool()
def kb_reindex(kb_id: str, ref: str | None = None, full: bool = False) -> dict[str, Any]:
    """异步创建持久化索引任务并立即返回 job_id，不在 MCP 请求中执行 embedding。"""
    if automation.running:
        try:
            return automation.enqueue(kb_id, ref=ref, full=full, source="mcp")
        except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
            return {"error": str(exc).strip("'\"")}
    return _run(lambda ctx: tool.kb_reindex(ctx, kb_id, ref, full))


@mcp.tool()
def kb_write_candidate(
    kb_id: str,
    target_path: str,
    content: str,
    reason: str,
    task_id: str | None = None,
) -> dict[str, Any]:
    """提交知识写回提案；只入提案队列并返回 proposal_id，不直接修改知识库正文。"""
    return _run(lambda ctx: tool.kb_write_candidate(ctx, kb_id, target_path, content, reason, task_id))


@mcp.tool()
def kb_blackboard_write(
    run_id: str,
    key: str,
    content: str,
    content_type: str = "markdown",
    read_scope: str = "run",
    expected_version: int | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """写入黑板数据契约的新版本；expected_version 与最新版不一致时自动登记冲突。"""
    return _run(
        lambda ctx: tool.kb_blackboard_write(
            ctx,
            run_id,
            key,
            content,
            content_type=content_type,
            read_scope=read_scope,
            expected_version=expected_version,
            agent_id=agent_id,
            task_id=task_id,
        )
    )


@mcp.tool()
def kb_blackboard_read(
    run_id: str,
    key: str,
    version: int | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """读取黑板条目并记录 read_version；outdated=true 表示读到的是旧版本。"""
    return _run(
        lambda ctx: tool.kb_blackboard_read(
            ctx,
            run_id,
            key,
            version=version,
            agent_id=agent_id,
            task_id=task_id,
        )
    )


@mcp.tool()
def kb_blackboard_lease(
    run_id: str,
    key: str,
    ttl_seconds: int = 300,
    release: bool = False,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """获取或释放黑板 key 的写入租约；租约到期后其他 Agent 可自动接管。"""
    return _run(
        lambda ctx: tool.kb_blackboard_lease(
            ctx,
            run_id,
            key,
            ttl_seconds=ttl_seconds,
            release=release,
            agent_id=agent_id,
        )
    )


@mcp.tool()
def kb_blackboard_inspect(
    run_id: str | None = None,
    key: str | None = None,
    limit: int = 50,
    resolve_conflict_id: int | None = None,
    resolution: str | None = None,
    decided_by: str | None = None,
    chosen_version: int | None = None,
) -> dict[str, Any]:
    """查看黑板条目与冲突；传入 resolve_conflict_id 时登记仲裁结果。"""
    return _run(
        lambda ctx: tool.kb_blackboard_inspect(
            ctx,
            run_id=run_id,
            key=key,
            limit=limit,
            resolve_conflict_id=resolve_conflict_id,
            resolution=resolution,
            decided_by=decided_by,
            chosen_version=chosen_version,
        )
    )
