"""命令行入口：init / kb / reindex / list / jobs / hooks / worktree / artifact / blackboard / serve。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import load_registry, registry_file
from .services.indexing import index_kb
from .services.maintenance import optimize_vectors
from .storage.jobs import AutomationStore
from .tool import install_kb_hooks, kb_list, kb_register

INIT_TEMPLATE = """version: 1
embedding:
  active_profile: builtin-hash
  # vision_profile: clip-zh   # 配置后图片走独立向量表；留空则图片只保留 caption 文本向量
  # ocr_profile: local-ocr    # 配置后提取图片文字并入 caption
  download:
    source: huggingface       # huggingface | modelscope
    # hf_endpoint: https://hf-mirror.com
    # proxy: http://127.0.0.1:7890
  image:
    enabled: true             # 关闭后不解析图片
    max_size_mb: 10
    max_edge: 2048
    min_edge: 224
    formats: [png, jpg, jpeg, webp]
  profiles:
    - profile_id: builtin-hash
      type: builtin          # 仅离线冒烟；生产改成 online 或 local
      dim: 512
      batch_size: 32
    # 线上模型示例：填写后即连即用，不安装任何本地机器学习依赖
    # - profile_id: openai-default
    #   type: online
    #   provider: openai
    #   endpoint: https://api.openai.com/v1
    #   model: text-embedding-3-small
    #   secret_ref: env:OPENAI_API_KEY
    #   dim: 1536
    #   batch_size: 16
    # 本地模型示例：下载时才通过 uv 安装 local-models extra
    # - profile_id: local-bge-m3
    #   type: local
    #   modality: text
    #   model: BAAI/bge-m3
    #   revision: main
    #   dim: 1024
    #   batch_size: 16
    # 视觉模型示例（图片向量专用，与文本 profile 相互独立）
    # - profile_id: clip-zh
    #   type: local
    #   modality: vision
    #   model: OFA-Sys/chinese-clip-vit-base-patch16
    #   revision: main
    #   dim: 512
    #   batch_size: 8
    # OCR 模型示例：不单独建向量表；识别文字并入 caption，随文本模型一起编码
    # - profile_id: local-ocr
    #   type: local
    #   modality: ocr
    #   model: RapidAI/RapidOCR
    #   revision: master
    #   dim: 0
storage:
  # 相对注册表所在目录（config/ 的上一级即程序目录）；要换盘可改写为绝对路径
  lancedb_path: ../.kb-data/lance
  sqlite_path: ../.kb-data/meta.db
  model_cache_path: ../.kb-data/models   # 本地模型只能下载到该目录内
maintenance:
  optimize: true            # 索引收尾只排任务，由后台 worker 合并小文件并清理历史版本
  retention_days: 7         # 历史版本保留天数；0 表示只保留最新版本（不能回滚且要求无并发读写）
knowledge_bases: []
"""


def _print(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def initialize_registry(config: str | None = None, force: bool = False) -> dict[str, object]:
    """生成注册表模板文件。

    Args:
        config: 目标路径；为 None 时使用 ``KB_CONFIG`` 或默认位置。
        force: 目标已存在时是否覆盖。

    Returns:
        包含 ``created`` 路径的字典；目标已存在且未强制覆盖时返回 ``error``。

    Raises:
        OSError: 目录或文件无法写入。
    """
    target = Path(config).expanduser() if config else registry_file()
    if target.exists() and not force:
        return {"error": f"注册表已存在：{target}（加 --force 覆盖）"}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(INIT_TEMPLATE, encoding="utf-8")
    return {"created": str(target)}


def _cmd_init(args: argparse.Namespace) -> int:
    """执行注册表初始化命令并输出结果。

    Args:
        args: 包含 config 与 force 的 CLI 参数。

    Returns:
        进程退出码。
    """
    result = initialize_registry(args.config, force=args.force)
    _print(result)
    return 0 if "created" in result else 1


def _cmd_kb_add(args: argparse.Namespace) -> int:
    """注册新知识库，与 MCP kb_register 共用同一套校验与默认值。

    Args:
        args: CLI 参数，包含 id、repo、source_type 等注册选项。

    Returns:
        进程退出码；kb_id 重复时返回 1。
    """
    ctx = load_registry(args.config)
    if any(kb.kb_id == args.id for kb in ctx.registry.knowledge_bases):
        _print({"error": f"kb_id 已存在：{args.id}"})
        return 1
    result = kb_register(
        ctx,
        args.id,
        repo=args.repo,
        knowledge_root=args.knowledge_root,
        source_type=args.source_type,
        index_mode=args.index_mode,
        index_ref=args.index_ref,
        display_name=args.display_name or args.id,
        vector_enabled=not args.no_vector,
        default_authority=args.authority,
    )
    _print(
        {
            "added": result["knowledge_base"],
            "registry": result["registry"],
            "checks": result["checks"],
            "hooks": result["hooks"],
        }
    )
    return 0


def _cmd_reindex(args: argparse.Namespace) -> int:
    ctx = load_registry(args.config)
    targets = ctx.registry.knowledge_bases if args.all else [ctx.kb(args.kb)]
    if not targets:
        _print({"error": "没有可索引的知识库"})
        return 1
    reports = []
    failed = False
    for kb in targets:
        try:
            reports.append(index_kb(ctx, kb, full=args.full).to_dict())
        except Exception as exc:  # noqa: BLE001 - CLI 需要一次性汇总所有失败
            failed = True
            reports.append({"kb_id": kb.kb_id, "error": str(exc)})
    _print({"reports": reports})
    return 1 if failed else 0


def _cmd_optimize(args: argparse.Namespace) -> int:
    """同步执行向量表维护，直接合并小文件并清理历史版本。

    Args:
        args: CLI 参数，包含 --kb / --all 与可覆盖的 retention_days。

    Returns:
        进程退出码；任一知识库失败时返回 1。
    """
    ctx = load_registry(args.config)
    targets = ctx.registry.knowledge_bases if args.all else [ctx.kb(args.kb)]
    if not targets:
        _print({"error": "没有可维护的知识库"})
        return 1
    reports = []
    failed = False
    for kb in targets:
        try:
            reports.append(optimize_vectors(ctx, kb, args.retention_days))
        except Exception as exc:  # noqa: BLE001 - CLI 需要一次性汇总所有失败
            failed = True
            reports.append({"kb_id": kb.kb_id, "error": str(exc)})
    _print({"reports": reports})
    return 1 if failed else 0


def _cmd_list(args: argparse.Namespace) -> int:
    _print(kb_list(load_registry(args.config), include_prefixes=args.prefixes))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.config:
        os.environ["KB_CONFIG"] = str(Path(args.config).expanduser())
    from .api import serve

    serve(transport=args.transport, host=args.host, port=args.port, watch=args.watch)
    return 0


def _cmd_jobs_list(args: argparse.Namespace) -> int:
    """列出 SQLite 中的持久化任务而不启动后台服务。

    Args:
        args: CLI 参数，支持 kb、status、scope 和 limit 过滤。

    Returns:
        进程退出码。
    """
    ctx = load_registry(args.config)
    ctx.registry.require_storage()
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    _print({"jobs": store.list_jobs(kb_id=args.kb, status=args.status, limit=args.limit, scope=args.scope)})
    return 0


def _cmd_jobs_retry(args: argparse.Namespace) -> int:
    """把指定失败任务重新入队，由常驻 HTTP 服务或后续 worker 执行。

    Args:
        args: 包含 job_id 的 CLI 参数。

    Returns:
        进程退出码。
    """
    ctx = load_registry(args.config)
    ctx.registry.require_storage()
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    _print(store.retry(args.job_id))
    return 0


def install_git_hooks(config: str | None, kb_id: str, url: str) -> dict[str, object]:
    """安装只发 HTTP 通知的 post-commit 与 post-merge 脚本。

    Args:
        config: 注册表路径；为 None 时使用默认位置或 ``KB_CONFIG``。
        kb_id: 目标知识库标识。
        url: 网关地址，例如 ``http://127.0.0.1:8787``。

    Returns:
        包含 kb_id、url 与已安装文件路径的字典。

    Raises:
        ValueError: URL 协议不受支持。
        FileNotFoundError: 找不到 hooks 模板。
        RuntimeError: 仓库不是 Git 仓库。
    """
    ctx = load_registry(config)
    return install_kb_hooks(ctx, kb_id, url)


def _cmd_hooks_install(args: argparse.Namespace) -> int:
    """执行 hooks 安装命令并输出结果。

    Args:
        args: 包含 kb、url 和 config 的 CLI 参数。

    Returns:
        进程退出码。
    """
    _print(install_git_hooks(args.config, args.kb, args.url))
    return 0


def _resolve_repo(args: argparse.Namespace) -> Path:
    """解析 worktree / 产物命令操作的仓库路径。

    Args:
        args: 含 ``repo`` 或 ``kb`` 的 CLI 参数。

    Returns:
        仓库绝对路径；提供 ``kb`` 时从注册表解析。

    Raises:
        ValueError: 同时提供 ``--repo`` 与 ``--kb``。
    """
    kb_id = getattr(args, "kb", None)
    repo = getattr(args, "repo", None)
    if kb_id and repo:
        raise ValueError("--repo 与 --kb 只能二选一")
    if kb_id:
        ctx = load_registry(args.config)
        return ctx.repo_path(ctx.kb(kb_id))
    return Path(repo or ".").expanduser().resolve()


def _sqlite_path(args: argparse.Namespace) -> str:
    """解析产物或黑板操作使用的 SQLite 路径。

    Args:
        args: 含可选 ``db`` 的 CLI 参数。

    Returns:
        ``--db`` 指定路径，或注册表 storage.sqlite_path。

    Raises:
        ValueError: 注册表未配置 storage。
    """
    db = getattr(args, "db", None)
    if db:
        return str(Path(db).expanduser())
    ctx = load_registry(args.config)
    ctx.registry.require_storage()
    return ctx.registry.storage.sqlite_path


def _cmd_worktree_add(args: argparse.Namespace) -> int:
    """为任务创建独立 worktree 并输出路径与分支。

    Args:
        args: 含 task、branch、base、root、repo/kb 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator import worktree

    _print(
        worktree.add(
            _resolve_repo(args),
            args.task,
            branch=args.branch,
            base=args.base,
            root=args.root,
        )
    )
    return 0


def _cmd_worktree_list(args: argparse.Namespace) -> int:
    """列出仓库全部 worktree。

    Args:
        args: 含 repo/kb 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator import worktree

    _print({"worktrees": worktree.list_worktrees(_resolve_repo(args))})
    return 0


def _cmd_worktree_remove(args: argparse.Namespace) -> int:
    """回收任务 worktree，可选删除任务分支。

    Args:
        args: 含 task、force、delete_branch、root、repo/kb 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator import worktree

    _print(
        worktree.remove(
            _resolve_repo(args),
            args.task,
            force=args.force,
            delete_branch=args.delete_branch,
            root=args.root,
        )
    )
    return 0


def _cmd_artifact_collect(args: argparse.Namespace) -> int:
    """收集任务 worktree 相对基准分支的 diff 并写入产物表。

    Args:
        args: 含 task、base、run_id、root、repo/kb、db 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator import artifacts

    _print(
        artifacts.collect(
            _resolve_repo(args),
            args.task,
            base=args.base,
            run_id=args.run_id,
            root=args.root,
            store_path=_sqlite_path(args),
        )
    )
    return 0


def _cmd_artifact_list(args: argparse.Namespace) -> int:
    """列出指定调度会话或任务的产物快照。

    Args:
        args: 含 run_id、task、limit、db 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator.artifacts import ArtifactStore

    store = ArtifactStore(_sqlite_path(args))
    _print({"artifacts": store.list_artifacts(run_id=args.run_id, task_id=args.task, limit=args.limit)})
    return 0


def _cmd_artifact_merge(args: argparse.Namespace) -> int:
    """按顺序合并任务分支；默认 dry-run，显式 --apply 才写入主工作区。

    Args:
        args: 含 task 列表、target、run_id、apply、root、repo/kb、db 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .orchestrator import merger

    result = merger.merge_tasks(
        _resolve_repo(args),
        args.task,
        target=args.target,
        run_id=args.run_id,
        apply=args.apply,
        root=args.root,
        store_path=_sqlite_path(args),
    )
    _print(result)
    return 0 if result["status"] != "conflict" else 1


def _cmd_blackboard_list(args: argparse.Namespace) -> int:
    """查看黑板条目与待仲裁冲突。

    Args:
        args: 含 run_id、key、limit、db 的 CLI 参数。

    Returns:
        进程退出码。
    """
    from .storage.blackboard import BlackboardStore

    store = BlackboardStore(_sqlite_path(args))
    _print(
        {
            "entries": store.list_entries(run_id=args.run_id, key=args.key, limit=args.limit),
            "conflicts": store.list_conflicts(run_id=args.run_id, limit=args.limit),
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kb-gateway", description="MCP 知识库网关")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="注册表路径，默认 KB_CONFIG 或程序目录下的 config/kb_registry.yaml",
    )
    parser.add_argument("--config", help="注册表路径，默认 KB_CONFIG 或程序目录下的 config/kb_registry.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="生成注册表模板", parents=[common])
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=_cmd_init)

    kb = sub.add_parser("kb", help="知识库管理", parents=[common])
    kb_sub = kb.add_subparsers(dest="action", required=True)
    add = kb_sub.add_parser("add", help="注册知识库", parents=[common])
    add.add_argument("--id", required=True)
    add.add_argument("--repo", required=True)
    add.add_argument("--display-name")
    add.add_argument("--source-type", choices=["embedded", "external"], default="external")
    add.add_argument("--knowledge-root", default="knowledge")
    add.add_argument("--index-mode", choices=["git-object", "filesystem"])
    add.add_argument("--index-ref", default="main")
    add.add_argument("--authority", choices=["contract", "frozen", "note", "draft"], default="note")
    add.add_argument("--no-vector", action="store_true")
    add.set_defaults(func=_cmd_kb_add)

    reindex = sub.add_parser("reindex", help="构建索引", parents=[common])
    target = reindex.add_mutually_exclusive_group(required=True)
    target.add_argument("--kb")
    target.add_argument("--all", action="store_true")
    reindex.add_argument("--full", action="store_true", help="忽略内容哈希，全量重建")
    reindex.set_defaults(func=_cmd_reindex)

    optimize = sub.add_parser("optimize", help="合并向量表小文件并清理历史版本", parents=[common])
    optimize_target = optimize.add_mutually_exclusive_group(required=True)
    optimize_target.add_argument("--kb")
    optimize_target.add_argument("--all", action="store_true")
    optimize.add_argument(
        "--retention-days",
        type=int,
        help="历史版本保留天数，覆盖注册表配置；0 表示只保留最新版本",
    )
    optimize.set_defaults(func=_cmd_optimize)

    listing = sub.add_parser("list", help="列出知识库与索引状态", parents=[common])
    listing.add_argument("--prefixes", action="store_true")
    listing.set_defaults(func=_cmd_list)

    jobs = sub.add_parser("jobs", help="查看和重试持久化索引任务", parents=[common])
    jobs_sub = jobs.add_subparsers(dest="action", required=True)
    jobs_list = jobs_sub.add_parser("list", help="列出任务", parents=[common])
    jobs_list.add_argument("--kb")
    jobs_list.add_argument("--status", choices=["queued", "running", "retry_wait", "succeeded", "failed"])
    jobs_list.add_argument("--scope", choices=["knowledge", "model"], help="只看索引任务或模型任务，缺省为全部")
    jobs_list.add_argument("--limit", type=int, default=100)
    jobs_list.set_defaults(func=_cmd_jobs_list)
    jobs_retry = jobs_sub.add_parser("retry", help="重试失败任务", parents=[common])
    jobs_retry.add_argument("job_id")
    jobs_retry.set_defaults(func=_cmd_jobs_retry)

    hooks = sub.add_parser("hooks", help="安装 Git 异步通知脚本", parents=[common])
    hooks_sub = hooks.add_subparsers(dest="action", required=True)
    hooks_install = hooks_sub.add_parser("install", help="安装 post-commit 和 post-merge", parents=[common])
    hooks_install.add_argument("--kb", required=True)
    hooks_install.add_argument("--url", default="http://127.0.0.1:8787")
    hooks_install.set_defaults(func=_cmd_hooks_install)

    worktree = sub.add_parser("worktree", help="管理 Worker 的独立 git worktree", parents=[common])
    wt_sub = worktree.add_subparsers(dest="action", required=True)

    wt_add = wt_sub.add_parser("add", help="为任务创建 worktree", parents=[common])
    wt_add.add_argument("--task", required=True, help="任务 ID，例如 w-t1")
    wt_add.add_argument("--repo", help="仓库路径，默认为当前目录")
    wt_add.add_argument("--kb", help="从注册表解析仓库路径，与 --repo 二选一")
    wt_add.add_argument("--branch", help="分支名，默认 agent/<task>")
    wt_add.add_argument("--base", default="main", help="新分支起点，默认 main（不存在时回退 master）")
    wt_add.add_argument("--root", help="worktree 存放根目录，默认 <repo>/.worktrees")
    wt_add.set_defaults(func=_cmd_worktree_add)

    wt_list = wt_sub.add_parser("list", help="列出全部 worktree", parents=[common])
    wt_list.add_argument("--repo")
    wt_list.add_argument("--kb")
    wt_list.set_defaults(func=_cmd_worktree_list)

    wt_remove = wt_sub.add_parser("remove", help="回收任务 worktree", parents=[common])
    wt_remove.add_argument("--task", required=True)
    wt_remove.add_argument("--repo")
    wt_remove.add_argument("--kb")
    wt_remove.add_argument("--force", action="store_true", help="丢弃未提交改动")
    wt_remove.add_argument("--delete-branch", action="store_true", help="同时删除任务分支")
    wt_remove.add_argument("--root")
    wt_remove.set_defaults(func=_cmd_worktree_remove)

    artifact = sub.add_parser("artifact", help="收集与合并子代理产物", parents=[common])
    art_sub = artifact.add_subparsers(dest="action", required=True)

    art_collect = art_sub.add_parser("collect", help="收集任务 diff 并写入产物表", parents=[common])
    art_collect.add_argument("--task", required=True)
    art_collect.add_argument("--repo")
    art_collect.add_argument("--kb")
    art_collect.add_argument("--base", default="main")
    art_collect.add_argument("--run-id", default="default")
    art_collect.add_argument("--root")
    art_collect.add_argument("--db", help="SQLite 路径，默认取注册表 storage.sqlite_path")
    art_collect.set_defaults(func=_cmd_artifact_collect)

    art_list = art_sub.add_parser("list", help="列出产物快照", parents=[common])
    art_list.add_argument("--run-id")
    art_list.add_argument("--task")
    art_list.add_argument("--limit", type=int, default=50)
    art_list.add_argument("--db")
    art_list.set_defaults(func=_cmd_artifact_list)

    art_merge = art_sub.add_parser("merge", help="按依赖顺序合并任务分支", parents=[common])
    art_merge.add_argument("--task", action="append", required=True, help="可重复，按依赖顺序传入")
    art_merge.add_argument("--repo")
    art_merge.add_argument("--kb")
    art_merge.add_argument("--target", default="main", help="目标分支，默认 main（不存在时回退 master）")
    art_merge.add_argument("--run-id", default="default")
    art_merge.add_argument("--root")
    art_merge.add_argument("--db")
    art_merge.add_argument("--apply", action="store_true", help="实际执行合并；缺省只做 dry-run")
    art_merge.set_defaults(func=_cmd_artifact_merge)

    blackboard = sub.add_parser("blackboard", help="查看黑板条目与冲突", parents=[common])
    bb_sub = blackboard.add_subparsers(dest="action", required=True)
    bb_list = bb_sub.add_parser("list", help="列出黑板条目与待仲裁冲突", parents=[common])
    bb_list.add_argument("--run-id")
    bb_list.add_argument("--key")
    bb_list.add_argument("--limit", type=int, default=50)
    bb_list.add_argument("--db")
    bb_list.set_defaults(func=_cmd_blackboard_list)

    serve = sub.add_parser("serve", help="启动 MCP 服务", parents=[common])
    serve.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
        help="stdio 由客户端拉起；streamable-http / sse 为独立 HTTP 服务",
    )
    serve.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址，默认 127.0.0.1")
    serve.add_argument("--port", type=int, default=8787, help="HTTP 监听端口，默认 8787")
    serve.add_argument("--watch", action="store_true", help="stdio 模式也启动 watcher 与后台索引")
    serve.set_defaults(func=_cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "config", None):
        os.environ["KB_CONFIG"] = str(Path(args.config).expanduser())
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
