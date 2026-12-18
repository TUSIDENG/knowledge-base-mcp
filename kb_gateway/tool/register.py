"""kb_register：注册或部分更新知识库，写回注册表并可选安装 hooks。"""

from __future__ import annotations

from pathlib import Path

from ..config import (
    KnowledgeBase,
    Registry,
    RegistryContext,
    load_raw,
    load_registry,
    registry_file,
    save_raw,
)
from .guides import _check_repo
from .hooks import install_kb_hooks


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
    install_hooks: bool | None = None,
    gateway_url: str = "http://127.0.0.1:8787",
) -> dict:
    """注册新知识库或部分更新已有配置，并写回注册表。

    未提供的参数保持原值；新增知识库时使用与 CLI 一致的默认值。写入前会
    先做单库与整体注册表校验，校验失败不会改动文件。新增成功后默认在同一
    台机器为该仓库安装 post-commit/post-merge 通知脚本。

    Args:
        ctx: 注册表上下文，提供文件路径与相对路径基准目录。
        kb_id: 知识库标识，已存在时按更新处理。
        repo: 业务仓库或知识仓库目录；新增时必填，相对路径按注册表目录解析。
        knowledge_root: 仓库内的知识目录，默认 ``.``。
        source_type: ``embedded`` 或 ``external``；``embedded`` 只索引已提交内容。
        index_mode: ``git-object`` 或 ``filesystem``；不传时按 source_type 推导。
        index_ref: 索引使用的分支或引用，默认 ``main``。
        serve_refs: 预留的多 ref 配置；当前检索仍只服务 ``index_ref``。
        display_name: 展示名称，默认与 kb_id 相同。
        vector_enabled: 是否启用向量检索；关闭后仅走 BM25。
        include: 文件包含规则，默认 ``["**/*.md"]``。
        exclude: 文件排除规则，新增时默认忽略 ``.obsidian`` 与 ``.trash``。
        default_authority: 默认权威级别。
        default_write: 默认写入策略；新增 external 时默认 ``proposal_only``。
        allow_working_ref: 预留配置；当前不索引或提供 working ref 草稿。
        prefix_rules: 目录前缀规则列表，每项包含 glob 与可选 authority/write。
        install_hooks: 是否写入 post-commit/post-merge；不传时新增知识库自动安装，
            更新已有知识库不改动 hooks，显式传 ``True`` 才重装。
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

    # 默认在新增时安装 hook；更新已有知识库只有在显式传 True 时才重装。
    should_install_hooks = existing_index is None if install_hooks is None else install_hooks
    hooks: dict | None = None
    if should_install_hooks:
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
            "新增知识库时已在服务所在机器安装 hook；若仓库在客户端机器（HTTP 远程调用），请改用 kb_hooks_template 在本地写入",
            "注册表按 YAML 重写，原有注释不会保留；建议提交版本库前先 review 变更",
        ],
    }
