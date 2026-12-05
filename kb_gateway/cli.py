"""命令行入口：init / kb add / reindex / list / serve。"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from .automation_store import AutomationStore
from .indexer import index_kb
from .registry import load_raw, load_registry, registry_file, save_raw
from .tools import HOOK_FILES, git_hooks_dir, kb_list, render_hook_script

INIT_TEMPLATE = """version: 1
embedding:
  active_profile: builtin-hash
  profiles:
    - profile_id: builtin-hash
      type: builtin          # 仅离线冒烟；生产改成 online 或 local
      dim: 512
      batch_size: 32
storage:
  lancedb_path: ~/.kb-gateway/data/lance
  sqlite_path: ~/.kb-gateway/data/meta.db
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
    path = Path(args.config).expanduser() if args.config else registry_file()
    if not path.exists():
        _print({"error": f"注册表不存在：{path}"})
        return 1
    data = load_raw(path)
    items = data.setdefault("knowledge_bases", [])
    if any(item.get("kb_id") == args.id for item in items):
        _print({"error": f"kb_id 已存在：{args.id}"})
        return 1
    entry = {
        "kb_id": args.id,
        "display_name": args.display_name or args.id,
        "source_type": args.source_type,
        "repo": args.repo,
        "knowledge_root": args.knowledge_root,
        "index_mode": args.index_mode
        or ("git-object" if args.source_type == "embedded" else "filesystem"),
        "index_ref": args.index_ref,
        "serve_refs": [args.index_ref],
        "default_authority": args.authority,
        "default_write": "proposal_only" if args.source_type == "external" else "no",
        "vector_enabled": not args.no_vector,
        "include": ["**/*.md"],
        "exclude": ["**/.obsidian/**", "**/.trash/**"],
    }
    items.append(entry)
    save_raw(path, data)
    _print({"added": entry, "registry": str(path)})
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


def _cmd_list(args: argparse.Namespace) -> int:
    _print(kb_list(load_registry(args.config), include_prefixes=args.prefixes))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.config:
        os.environ["KB_CONFIG"] = str(Path(args.config).expanduser())
    from .server import serve

    serve(transport=args.transport, host=args.host, port=args.port, watch=args.watch)
    return 0


def _cmd_jobs_list(args: argparse.Namespace) -> int:
    """列出 SQLite 中的持久化任务而不启动后台服务。

    Args:
        args: CLI 参数，支持 kb、status 和 limit 过滤。

    Returns:
        进程退出码。
    """
    ctx = load_registry(args.config)
    ctx.registry.require_storage()
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    _print({"jobs": store.list_jobs(kb_id=args.kb, status=args.status, limit=args.limit)})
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
    kb = ctx.kb(kb_id)
    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("--url 必须是 http:// 或 https:// 地址")
    repo = ctx.repo_path(kb)
    hooks_dir = git_hooks_dir(repo)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    content = render_hook_script(kb.kb_id, url)
    installed = []
    for name in HOOK_FILES:
        target = hooks_dir / name
        target.write_text(content, encoding="utf-8", newline="\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(str(target))
    return {"kb_id": kb.kb_id, "url": url, "installed": installed}


def _cmd_hooks_install(args: argparse.Namespace) -> int:
    """执行 hooks 安装命令并输出结果。

    Args:
        args: 包含 kb、url 和 config 的 CLI 参数。

    Returns:
        进程退出码。
    """
    _print(install_git_hooks(args.config, args.kb, args.url))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kb-gateway", description="MCP 知识库网关（P2）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="注册表路径，默认 KB_CONFIG 或 ~/.kb-gateway/kb_registry.yaml",
    )
    parser.add_argument("--config", help="注册表路径，默认 KB_CONFIG 或 ~/.kb-gateway/kb_registry.yaml")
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

    listing = sub.add_parser("list", help="列出知识库与索引状态", parents=[common])
    listing.add_argument("--prefixes", action="store_true")
    listing.set_defaults(func=_cmd_list)

    jobs = sub.add_parser("jobs", help="查看和重试持久化索引任务", parents=[common])
    jobs_sub = jobs.add_subparsers(dest="action", required=True)
    jobs_list = jobs_sub.add_parser("list", help="列出任务", parents=[common])
    jobs_list.add_argument("--kb")
    jobs_list.add_argument("--status", choices=["queued", "running", "retry_wait", "succeeded", "failed"])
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
