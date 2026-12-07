"""MCP 工具实现：kb_init_guide / kb_register / kb_list / kb_search / kb_read。"""

from __future__ import annotations

import shlex
import stat
import sys
from pathlib import Path, PurePosixPath

from .config import (
    KnowledgeBase,
    Registry,
    RegistryContext,
    load_raw,
    load_registry,
    registry_file,
    save_raw,
)
from .core.parser import parse_markdown
from .services.automation import enqueue_reindex
from .services.indexing import read_source
from .services.search import search as vector_search
from .storage.jobs import AutomationStore
from .storage.state import StateStore

_TEMPLATES = {
    "front_matter": """---
title: 订单同步接口契约
doc_type: contract           # contract | spec | adr | api | guide | runbook | report
status: active               # draft | active | frozen | deprecated
domain: [oms, pricing]
systems: [order-service, pricing-service]
owner: david
authority: contract          # contract | frozen | note | draft
effective_from: 2026-11-01
version: 1.0
---""",
    "index_md": """---
title: 知识库索引
owner: david
doc_type: index
status: active
---

# 知识库索引

- [接口契约](api/order-sync.md) — 订单同步字段与幂等约束
- [架构决策](adr/0001-event-driven.md) — 为什么改为事件驱动""",
    "registry": """version: 1
embedding:
  active_profile: openai-default
  profiles:
    - profile_id: openai-default
      type: online
      provider: openai-compatible
      endpoint: https://api.example.com/v1
      model: text-embedding-3-large
      secret_ref: env:KB_EMBEDDING_KEY
      dim: 3072
      batch_size: 32
storage:
  lancedb_path: ~/.kb-gateway/data/lance
  sqlite_path: ~/.kb-gateway/data/meta.db
knowledge_bases:
  - kb_id: order-platform
    source_type: external
    repo: D:/code/kb-order-platform
    knowledge_root: ./
    index_mode: filesystem
    index_ref: main
    serve_refs: [main]
    default_authority: contract
    default_write: proposal_only
    vector_enabled: true
    include: ["**/*.md", "**/*.yaml", "**/*.sql"]
    exclude: ["**/.obsidian/**", "**/.trash/**"]
    prefix_rules:
      - glob: api/**
        authority: contract
        write: proposal_only""",
    "claude_mcp": """claude mcp add kb-gateway \\
  --env KB_CONFIG=$HOME/.kb-gateway/kb_registry.yaml \\
  -- kb-gateway serve --transport stdio""",
    "opencode_mcp": """{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kb-gateway": {
      "type": "local",
      "command": ["kb-gateway", "serve", "--transport", "stdio"],
      "environment": {
        "KB_CONFIG": "~/.kb-gateway/kb_registry.yaml"
      }
    }
  }
}""",
}

_GUIDE = """# 初始化共享知识库

## 1. 先选形态

| 形态 | source_type | 适用 | 索引方式 |
|---|---|---|---|
| 内嵌 | `embedded` | 知识库跟着业务仓库走，随 MR 评审 | `git-object`，只索引已提交内容 |
| 外部 | `external` | 独立知识库仓库，多个项目共享 | `filesystem` 或 `git-object` |

内嵌库放在业务仓库的 `knowledge/` 下，根目录必须有 `index.md`；未提交的改动**不会**进入检索结果。

## 2. 目录与文档

```
<repo>/knowledge/
├── index.md            # 必需：入口索引
├── api/                # 接口契约（prefix 即分区）
├── adr/                # 架构决策
└── spec/               # 规格说明
```

每个文档都要有 front matter：

{front_matter}

`index.md` 模板：

{index_md}

## 3. 注册知识库

写入 `~/.kb-gateway/kb_registry.yaml`（或用 `KB_CONFIG` 指向别处）：

{registry}

## 4. 首次索引

```bash
uv sync
uv run kb-gateway reindex --kb <kb_id> --full
uv run kb-gateway list
```

索引规则：文件内容哈希未变则跳过；文档删除会同步清理向量；向量维度变化必须 `--full`。
向量化默认使用 `type: builtin` 的离线哈希占位模型，仅用于冒烟；生产请配置 `online` 或 `local`。

## 5. 接入 Agent（MCP）

Claude Code：

```bash
{claude_mcp}
```

OpenCode（`opencode.json`）：

```json
{opencode_mcp}
```

## 6. 完成检查

- `kb_list` 能看到该库，`doc_count > 0`
- `kb_search` 能返回带 `path` 与 `git_ref` 的结果
- `kb_read` 能按 `path` 或 `doc_id` 取回原文
- 检索结果里的 `git_ref` 与预期提交一致（内嵌库应为 `main@<sha>`）
"""


def _check_repo(repo: Path, knowledge_root: str, source_type: str) -> list[dict]:
    checks: list[dict] = []

    def add(level: str, code: str, message: str) -> None:
        checks.append({"level": level, "code": code, "message": message})

    if not repo.exists():
        add("error", "repo_missing", f"仓库路径不存在：{repo}")
        return checks
    add("ok", "repo_exists", f"仓库存在：{repo}")

    if not (repo / ".git").exists():
        level = "error" if source_type == "embedded" else "warn"
        add(level, "not_git", "不是 git 仓库；内嵌库必须由 git 提交驱动索引")
    else:
        add("ok", "git_ok", "git 仓库校验通过")

    root = (repo / knowledge_root).resolve()
    if not root.exists():
        add("error", "knowledge_missing", f"知识目录不存在：{root}")
        return checks
    add("ok", "knowledge_exists", f"知识目录存在：{root}")

    docs = [file for file in root.rglob("*.md") if file.is_file()]
    if not docs:
        add("error", "no_docs", "知识目录下没有任何 Markdown 文档")
    else:
        add("ok", "docs_found", f"发现 {len(docs)} 个 Markdown 文档")

    if not (root / "index.md").exists():
        add("warn", "index_missing", "缺少 index.md，Agent 首次进入时没有导航入口")

    missing = 0
    for file in docs:
        if not file.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").startswith("---"):
            missing += 1
    if missing:
        add("warn", "front_matter_missing", f"{missing}/{len(docs)} 个文档缺少 front matter")
    else:
        add("ok", "front_matter_ok", "所有文档均包含 front matter")
    return checks


def build_guide(source_type: str, knowledge_root: str, checks: list[dict] | None) -> str:
    guide = _GUIDE
    for key, value in _TEMPLATES.items():
        guide = guide.replace("{" + key + "}", value)
    guide += f"\n形态：`{source_type}`，知识目录：`{knowledge_root}`\n"
    if checks is not None:
        guide += "\n## 仓库检查结果\n\n"
        for check in checks:
            guide += f"- [{check['level']}] {check['message']}\n"
    return guide


HOOK_FILES = ("post-commit", "post-merge")


def resource_root() -> Path:
    """返回静态资源根目录，兼容源码运行与 PyInstaller 冻结版。

    Returns:
        包含 ``scripts/`` 的目录；冻结版优先取 PyInstaller 的临时解包目录。
    """
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def git_hooks_dir(repo: Path) -> Path:
    """直接解析 .git 目录或 gitdir 文件得到 hooks 目录，不依赖 git 命令。

    兼容普通仓库、submodule 的 ``.git`` 文件，以及 linked worktree 的
    ``commondir`` 指向；worktree 与主仓库共用同一 hooks 目录。

    Args:
        repo: 业务仓库根目录。

    Returns:
        实际的 hooks 目录，可能尚未创建。

    Raises:
        RuntimeError: 路径不是 Git 仓库或 .git 内容无法解析。
    """
    dotgit = repo / ".git"
    if dotgit.is_dir():
        git_dir = dotgit
    elif dotgit.is_file():
        content = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        if not content.lower().startswith("gitdir:"):
            raise RuntimeError(f"无法解析 .git 文件：{dotgit}")
        target = Path(content.split(":", 1)[1].strip())
        git_dir = target if target.is_absolute() else (repo / target)
        git_dir = git_dir.resolve()
    else:
        raise RuntimeError(f"不是 Git 仓库：{repo}")

    commondir = git_dir / "commondir"
    if commondir.is_file():
        common = Path(commondir.read_text(encoding="utf-8", errors="replace").strip())
        git_dir = (common if common.is_absolute() else git_dir / common).resolve()
    return git_dir / "hooks"


def install_kb_hooks(ctx: RegistryContext, kb_id: str, url: str = "http://127.0.0.1:8787") -> dict:
    """把 post-commit 与 post-merge 通知脚本写入仓库 hooks 目录。

    脚本只发 HTTP 通知，不做 embedding；重复执行会覆盖同名脚本，幂等。

    Args:
        ctx: 注册表上下文，用于解析仓库路径。
        kb_id: 已注册的知识库标识。
        url: 常驻网关地址，仅接受 http:// 或 https://。

    Returns:
        包含 kb_id、url、hooks_dir 与已安装文件路径的字典。

    Raises:
        ValueError: URL 协议不受支持。
        KeyError: kb_id 未注册。
        FileNotFoundError: 找不到 hooks 模板。
        RuntimeError: 仓库不是 Git 仓库。
    """
    kb = ctx.kb(kb_id)
    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url 必须是 http:// 或 https:// 地址")
    hooks_dir = git_hooks_dir(ctx.repo_path(kb))
    hooks_dir.mkdir(parents=True, exist_ok=True)
    content = render_hook_script(kb.kb_id, url)
    installed = []
    for name in HOOK_FILES:
        target = hooks_dir / name
        target.write_text(content, encoding="utf-8", newline="\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(str(target))
    return {"kb_id": kb.kb_id, "url": url, "hooks_dir": str(hooks_dir), "installed": installed}


def render_hook_script(kb_id: str, url: str) -> str:
    """渲染 post-commit 与 post-merge 共用的通知脚本。

    Args:
        kb_id: 目标知识库标识。
        url: 网关地址，调用方需先去除结尾斜杠。

    Returns:
        带 LF 换行、可直接写入 hooks 目录的脚本内容。

    Raises:
        FileNotFoundError: 找不到 hooks 模板。
    """
    template_path = resource_root() / "scripts" / "git_hooks" / "post-commit"
    if not template_path.exists():
        raise FileNotFoundError(f"找不到 hooks 模板：{template_path}")
    template = template_path.read_text(encoding="utf-8")
    return template.replace("__KB_ID__", shlex.quote(kb_id)).replace("__GATEWAY_URL__", shlex.quote(url))


def kb_hooks_template(ctx: RegistryContext, kb_id: str, url: str = "http://127.0.0.1:8787") -> dict:
    """返回 Git 通知脚本内容与目标路径，由客户端 Agent 在本地写入。

    工具本身不写文件：stdio 模式下客户端与服务同机，HTTP 模式下服务端路径
    对客户端无意义，因此只返回脚本与位置，让 Agent 写到自己的仓库。
    同机场景也可以直接调用 ``kb_register(install_hooks=true)`` 一步完成。

    Args:
        ctx: 注册表上下文，用于解析仓库路径。
        kb_id: 已注册的知识库标识。
        url: 常驻网关地址，仅接受 http:// 或 https://。

    Returns:
        包含仓库、hooks 目录、两份脚本内容、写入步骤与注意事项的字典。

    Raises:
        ValueError: URL 协议不受支持。
        KeyError: kb_id 未注册。
        FileNotFoundError: 找不到 hooks 模板。
        RuntimeError: 仓库不是 Git 仓库。
    """
    kb = ctx.kb(kb_id)
    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url 必须是 http:// 或 https:// 地址")
    repo = ctx.repo_path(kb)
    hooks_dir = git_hooks_dir(repo)
    content = render_hook_script(kb.kb_id, url)
    return {
        "kb_id": kb.kb_id,
        "url": url,
        "repo": str(repo),
        "hooks_dir": str(hooks_dir),
        "files": [
            {
                "name": name,
                "path": str(hooks_dir / name),
                "content": content,
                "newline": "LF",
            }
            for name in HOOK_FILES
        ],
        "steps": [
            "把 files[].content 以 UTF-8 无 BOM、LF 换行写入 files[].path；不要写入 CRLF，否则 #!/bin/sh 会失效",
            "Linux/macOS 执行 chmod +x post-commit post-merge；Windows 无需执行位，Git for Windows 直接解释 #!/bin/sh",
            f"也可在本机直接执行 CLI：kb-gateway hooks install --kb {kb.kb_id} --url {url}",
            "验证：git commit 后终端出现 [kb] 已异步入队 <sha>，通知失败不会阻塞提交",
        ],
        "notes": [
            "hook 只发 5 秒超时的 HTTP 通知，embedding 与 indexed_rev 由服务负责，通知失败由 15 分钟定时对账兜底",
            "worktree 与主仓库共享 hooks 目录，安装一次即可被所有 worktree 触发",
            "若 MCP 服务运行在另一台机器（HTTP 模式），hooks_dir 只是服务端视角；请在客户端仓库执行 git rev-parse --git-path hooks 得到本地路径",
        ],
    }


def kb_register(
    ctx: RegistryContext,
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
    install_hooks: bool = False,
    gateway_url: str = "http://127.0.0.1:8787",
) -> dict:
    """注册新知识库或部分更新已有配置，并写回注册表。

    未提供的参数保持原值；新增知识库时使用与 CLI 一致的默认值。写入前会
    先做单库与整体注册表校验，校验失败不会改动文件。

    Args:
        ctx: 注册表上下文，提供文件路径与相对路径基准目录。
        kb_id: 知识库标识，已存在时按更新处理。
        repo: 业务仓库或知识仓库目录；新增时必填，相对路径按注册表目录解析。
        knowledge_root: 仓库内的知识目录，默认 ``.``。
        source_type: ``embedded`` 或 ``external``；``embedded`` 只索引已提交内容。
        index_mode: ``git-object`` 或 ``filesystem``；不传时按 source_type 推导。
        index_ref: 索引使用的分支或引用，默认 ``main``。
        serve_refs: 允许检索的引用列表，新增时默认等于 ``[index_ref]``。
        display_name: 展示名称，默认与 kb_id 相同。
        vector_enabled: 是否启用向量检索；关闭后仅走 BM25。
        include: 文件包含规则，默认 ``["**/*.md"]``。
        exclude: 文件排除规则，新增时默认忽略 ``.obsidian`` 与 ``.trash``。
        default_authority: 默认权威级别。
        default_write: 默认写入策略；新增 external 时默认 ``proposal_only``。
        allow_working_ref: 是否允许索引未提交的工作区内容。
        prefix_rules: 目录前缀规则列表，每项包含 glob 与可选 authority/write。
        install_hooks: 为真时在本服务所在机器写入 post-commit/post-merge。
        gateway_url: hook 回调的常驻网关地址。

    Returns:
        包含 action、registry、knowledge_base、checks、hooks 与后续建议的字典。

    Raises:
        FileNotFoundError: 注册表或新增仓库目录不存在。
        ValueError: 参数或校验不通过。
    """
    if source_type is not None and source_type not in {"embedded", "external"}:
        raise ValueError("source_type 只能是 embedded 或 external")
    path = ctx.file or registry_file()
    if not path.exists():
        raise FileNotFoundError(f"注册表不存在：{path}（先运行 kb-gateway init 或设置 KB_CONFIG）")

    data = load_raw(path)
    items: list[dict] = data.setdefault("knowledge_bases", [])
    existing_index = next((i for i, item in enumerate(items) if item.get("kb_id") == kb_id), None)
    if existing_index is None:
        if not repo:
            raise ValueError("新增知识库必须提供 repo 目录")
        entry: dict = {"kb_id": kb_id, "repo": repo, "source_type": source_type or "external"}
    else:
        entry = dict(items[existing_index])

    overrides = {
        "repo": repo,
        "knowledge_root": knowledge_root,
        "source_type": source_type,
        "index_mode": index_mode,
        "index_ref": index_ref,
        "serve_refs": serve_refs,
        "display_name": display_name,
        "vector_enabled": vector_enabled,
        "include": include,
        "exclude": exclude,
        "default_authority": default_authority,
        "default_write": default_write,
        "allow_working_ref": allow_working_ref,
        "prefix_rules": prefix_rules,
    }
    for key, value in overrides.items():
        if value is not None:
            entry[key] = value

    repo_path = Path(str(entry["repo"])).expanduser()
    if not repo_path.is_absolute():
        repo_path = ctx.base_dir / repo_path
    repo_path = repo_path.resolve()
    if existing_index is None and not repo_path.exists():
        raise FileNotFoundError(f"仓库目录不存在：{repo_path}")
    entry["repo"] = str(repo_path)

    entry.setdefault("knowledge_root", ".")
    entry.setdefault("index_mode", "git-object" if entry.get("source_type") == "embedded" else "filesystem")
    entry.setdefault("index_ref", "main")
    entry.setdefault("serve_refs", [entry["index_ref"]])
    entry.setdefault("vector_enabled", True)
    entry.setdefault("include", ["**/*.md"])
    entry.setdefault("exclude", ["**/.obsidian/**", "**/.trash/**"])
    entry.setdefault("default_authority", "note")
    entry.setdefault("default_write", "proposal_only" if entry.get("source_type") == "external" else "no")

    normalized = KnowledgeBase.model_validate(entry).model_dump(mode="python", exclude_none=True)
    if existing_index is None:
        items.append(normalized)
    else:
        items[existing_index] = {**items[existing_index], **normalized}
    data["knowledge_bases"] = items
    Registry.model_validate(data)
    save_raw(path, data)

    hooks: dict | None = None
    if install_hooks:
        try:
            # 重新加载，确保刚创建的知识库也能被 hooks 安装逻辑解析。
            hooks = install_kb_hooks(load_registry(path), kb_id, gateway_url)
        except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
            hooks = {"installed": [], "error": str(exc).strip("'\"")}

    checks = _check_repo(Path(normalized["repo"]), normalized.get("knowledge_root", "."), normalized["source_type"])
    return {
        "kb_id": kb_id,
        "action": "created" if existing_index is None else "updated",
        "registry": str(path),
        "knowledge_base": normalized,
        "checks": checks,
        "hooks": hooks,
        "notes": [
            "checks 中的 error 不阻塞注册，但首次索引前需要修复（例如缺少 index.md 或没有 Markdown 文档）",
            f"修改后调用 kb_reindex(kb_id='{kb_id}', full=true) 可立即重建索引",
            "install_hooks 写的是本服务所在机器的仓库；HTTP 远程客户端请改用 kb_hooks_template 自行写入",
            "注册表按 YAML 重写，原有注释不会保留；建议提交版本库前先 review 变更",
        ],
    }


def kb_init_guide(
    ctx: RegistryContext,
    source_type: str = "embedded",
    repo: str | None = None,
    knowledge_root: str = "knowledge",
    check: bool = False,
) -> dict:
    if source_type not in {"embedded", "external"}:
        raise ValueError("source_type 只能是 embedded 或 external")
    checks = None
    if check and repo:
        checks = _check_repo(Path(repo).expanduser().resolve(), knowledge_root, source_type)
    return {
        "guide": build_guide(source_type, knowledge_root, checks),
        "templates": {
            "front_matter": _TEMPLATES["front_matter"],
            "index_md": _TEMPLATES["index_md"],
            "registry": _TEMPLATES["registry"],
            "claude_mcp": _TEMPLATES["claude_mcp"],
            "opencode_mcp": _TEMPLATES["opencode_mcp"],
        },
        "checks": checks,
        "next_steps": [
            "按模板创建 knowledge/index.md 与文档 front matter",
            "在 kb_registry.yaml 注册知识库",
            "uv run kb-gateway reindex --kb <kb_id> --full",
            "在 MCP 客户端里添加 kb-gateway serve --transport stdio",
        ],
    }


def _maybe_state(ctx: RegistryContext) -> StateStore | None:
    path = Path(ctx.registry.storage.sqlite_path)
    if not ctx.registry.storage.sqlite_path or not path.exists():
        return None
    return StateStore(str(path))


def _maybe_automation(ctx: RegistryContext) -> AutomationStore | None:
    """仅在 SQLite 已存在时读取自动化状态，避免只读工具初始化新库。

    Args:
        ctx: 注册表上下文。

    Returns:
        自动化存储门面；没有索引数据库时返回 None。
    """
    path = Path(ctx.registry.storage.sqlite_path)
    if not ctx.registry.storage.sqlite_path or not path.exists():
        return None
    return AutomationStore(path)


def _automation_fields(store: AutomationStore | None, kb: KnowledgeBase, fallback_rev: str | None) -> dict:
    """合并自动化状态与 P0 索引状态，兼容尚未运行 watcher 的知识库。

    Args:
        store: 可选自动化存储。
        kb: 知识库配置。
        fallback_rev: P0 `kb_state` 中已有的 indexed_rev。

    Returns:
        版本、dirty、队列计数与最后错误的统一字段。
    """
    empty_queue = {status: 0 for status in ("queued", "running", "retry_wait", "succeeded", "failed")}
    status = store.kb_status(kb.kb_id, kb.index_ref) if store else None
    return {
        "observed_rev": status["observed_rev"] if status else None,
        "indexed_rev": (status["indexed_rev"] or fallback_rev) if status else fallback_rev,
        "dirty": status["dirty"] if status else False,
        "waiting_commit": status["waiting_commit"] if status else False,
        "dirty_paths": status["dirty_paths"] if status else [],
        "queue": status["queue"] if status else empty_queue,
        "active_jobs": status["active_jobs"] if status else 0,
        "last_error": status["last_error"] if status else None,
        "last_reconciled_at": status["last_reconciled_at"] if status else None,
    }


def _status_value(row, automation: dict) -> str:
    """根据持久化索引、队列和 dirty 状态生成可读阶段。

    Args:
        row: P0 的 kb_state 行或 None。
        automation: `_automation_fields` 返回的状态。

    Returns:
        ready、not_indexed、indexing、failed 或 waiting_commit。
    """
    if automation["active_jobs"]:
        return "indexing"
    if automation["last_error"] and automation["queue"]["failed"]:
        return "failed"
    if automation["dirty"]:
        return "waiting_commit"
    return "ready" if row else "not_indexed"


def kb_list(ctx: RegistryContext, include_prefixes: bool = False) -> dict:
    """列出知识库并合并索引版本、dirty 和持久化队列状态。

    Args:
        ctx: 注册表上下文。
        include_prefixes: 是否附带已索引分区列表。

    Returns:
        知识库列表与 embedding 配置状态。
    """
    state = _maybe_state(ctx)
    automation = _maybe_automation(ctx)
    items: list[dict] = []
    try:
        for kb in ctx.registry.knowledge_bases:
            row = state.kb_state(kb.kb_id) if state else None
            automated = _automation_fields(automation, kb, row["indexed_rev"] if row else None)
            item = {
                "kb_id": kb.kb_id,
                "display_name": kb.display_name or kb.kb_id,
                "source_type": kb.source_type,
                "repo": str(ctx.repo_path(kb)),
                "knowledge_root": kb.knowledge_root,
                "index_mode": kb.index_mode,
                "index_ref": kb.index_ref,
                "serve_refs": kb.serve_refs,
                "vector_enabled": kb.vector_enabled,
                "effective_mode": "hybrid" if kb.vector_enabled else "bm25",
                "default_authority": kb.default_authority,
                "default_write": kb.default_write,
                "doc_count": row["doc_count"] if row else 0,
                "chunk_count": row["chunk_count"] if row else 0,
                "vector_dim": row["vector_dim"] if row else None,
                "last_indexed": row["last_indexed"] if row else None,
                **automated,
                "status": _status_value(row, automated),
            }
            if include_prefixes:
                item["prefixes"] = state.partitions(kb.kb_id) if state else []
            if not kb.vector_enabled:
                item["degraded_reason"] = "vector_disabled"
            items.append(item)
    finally:
        if state:
            state.close()
    return {
        "knowledge_bases": items,
        "active_embedding_profile": ctx.registry.embedding.active_profile
        or (ctx.registry.embedding.profiles[0].profile_id if ctx.registry.embedding.profiles else None),
        "embedding_ready": bool(ctx.registry.embedding.profiles),
    }


def _within_prefixes(path: str, kb: KnowledgeBase, prefixes: list[str]) -> bool:
    """判断索引文档路径是否位于 kb_stat 请求的前缀内。

    Args:
        path: 仓库相对文档路径。
        kb: 知识库配置。
        prefixes: 知识目录内前缀。

    Returns:
        空前缀或任一前缀命中时为真。
    """
    root = kb.knowledge_root.strip("./")
    rel = path[len(root) + 1:] if root and path.startswith(root + "/") else path
    for prefix in prefixes:
        cleaned = prefix.strip().strip("/")
        if root and cleaned.startswith(root + "/"):
            cleaned = cleaned[len(root) + 1:]
        if cleaned in {"", ".", root} or rel == cleaned or rel.startswith(cleaned + "/"):
            return True
    return False


def kb_stat(ctx: RegistryContext, kb_id: str, prefixes: list[str] | None = None) -> dict:
    """返回单库文档统计、版本、dirty、队列计数和最后错误。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        prefixes: 可选目录前缀；提供时文档和分块计数只统计这些范围。

    Returns:
        单个知识库的可读索引状态。
    """
    kb = ctx.kb(kb_id)
    state = _maybe_state(ctx)
    automation_store = _maybe_automation(ctx)
    try:
        row = state.kb_state(kb_id) if state else None
        doc_count = row["doc_count"] if row else 0
        chunk_count = row["chunk_count"] if row else 0
        if prefixes is not None and state:
            docs = [doc for path, doc in state.docs(kb_id).items() if _within_prefixes(path, kb, prefixes)]
            doc_count = len(docs)
            chunk_count = sum(doc["chunk_count"] for doc in docs)
        automated = _automation_fields(automation_store, kb, row["indexed_rev"] if row else None)
        return {
            "kb_id": kb_id,
            "index_mode": kb.index_mode,
            "index_ref": kb.index_ref,
            "vector_enabled": kb.vector_enabled,
            "effective_mode": "hybrid" if kb.vector_enabled else "bm25",
            "doc_count": doc_count,
            "chunk_count": chunk_count,
            "vector_dim": row["vector_dim"] if row else None,
            "last_indexed": row["last_indexed"] if row else None,
            **automated,
            "status": _status_value(row, automated),
            "prefixes": prefixes,
        }
    finally:
        if state:
            state.close()


def kb_reindex(
    ctx: RegistryContext,
    kb_id: str,
    ref: str | None = None,
    full: bool = False,
) -> dict:
    """把 MCP 手动重建请求写入持久化队列而不阻塞调用方。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        ref: index_ref 或 serve_refs 中的目标 ref。
        full: 是否全量重建。

    Returns:
        包含 job_id、status 与去重信息的任务。
    """
    return enqueue_reindex(ctx, kb_id, ref=ref, full=full, source="mcp")


def _resolve_kb(ctx: RegistryContext, kb_id: str | None, path: str | None) -> tuple[KnowledgeBase, str]:
    if path and Path(path).is_absolute():
        resolved = Path(path).expanduser().resolve()
        for kb in ctx.registry.knowledge_bases:
            repo = ctx.repo_path(kb)
            try:
                rel = resolved.relative_to(repo).as_posix()
            except ValueError:
                continue
            return kb, rel
        raise ValueError(f"路径不在任何已注册仓库内：{path}")
    if not kb_id:
        raise ValueError("相对路径或 doc_id 读取需要 kb_id")
    kb = ctx.kb(kb_id)
    if not path:
        raise ValueError("需要 path 或 doc_id")
    rel = PurePosixPath(path.strip("/")).as_posix()
    if kb.knowledge_root.strip("./") and not rel.startswith(kb.knowledge_root.strip("./") + "/"):
        rel = f"{kb.knowledge_root.strip('./')}/{rel}"
    return kb, rel


def kb_read(
    ctx: RegistryContext,
    kb_id: str | None = None,
    path: str | None = None,
    doc_id: str | None = None,
    with_frontmatter: bool = True,
) -> dict:
    state = _maybe_state(ctx)
    try:
        if doc_id:
            row = state.find_doc(doc_id) if state else None
            if not row:
                raise ValueError(f"未找到已索引文档：{doc_id}")
            kb = ctx.kb(row["kb_id"])
            rel = row["path"]
            indexed = row
        else:
            kb, rel = _resolve_kb(ctx, kb_id, path)
            indexed = state.get_doc(kb.kb_id, rel) if state else None
            if not indexed and path and Path(path).is_absolute():
                raise ValueError(f"路径未索引，先执行 reindex：{rel}")

        raw, git_ref = read_source(ctx, kb, rel)
        parsed = parse_markdown(raw) if rel.lower().endswith((".md", ".markdown")) else None
        content = raw if with_frontmatter or parsed is None else parsed.body
        return {
            "kb_id": kb.kb_id,
            "path": rel,
            "doc_id": indexed["doc_id"] if indexed else None,
            "git_ref": indexed["git_ref"] if indexed else git_ref,
            "indexed": bool(indexed),
            "front_matter": parsed.front_matter if parsed else {},
            "content": content,
        }
    finally:
        if state:
            state.close()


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
