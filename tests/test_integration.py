import json

import yaml
import pytest

from kb_gateway import cli, tool
from kb_gateway.config import load_registry
from kb_gateway.services.indexing import index_kb

DOC = """---
title: 订单同步契约
doc_type: contract
status: active
domain: [oms]
systems: [order-service]
authority: contract
---

# 订单同步契约

订单同步接口要求幂等，重复请求必须返回同一结果。

## 字段

| 字段 | 说明 |
| --- | --- |
| order_id | 订单号 |
"""

DEPRECATED = """---
title: 旧版订单同步
status: deprecated
---

# 旧版订单同步

旧版订单同步已下线。
"""


@pytest.fixture
def context(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    api = repo / "knowledge" / "api"
    api.mkdir(parents=True)
    (repo / "knowledge" / "index.md").write_text("# 索引\n\n- 订单同步\n", encoding="utf-8")
    (api / "order-sync.md").write_text(DOC, encoding="utf-8")
    (api / "legacy.md").write_text(DEPRECATED, encoding="utf-8")

    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "embedding": {
                    "active_profile": "hash",
                    "profiles": [{"profile_id": "hash", "type": "builtin", "dim": 64}],
                },
                "storage": {
                    "lancedb_path": "../data/lance",
                    "sqlite_path": "../data/meta.db",
                },
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "vector_enabled": True,
                        "default_authority": "note",
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(), repo, api


def test_index_list_and_search(context) -> None:
    ctx, _repo, _api = context
    report = index_kb(ctx, ctx.kb("demo"), full=True)
    assert report.added == 3 and report.chunks > 0

    listing = tool.kb_list(ctx, include_prefixes=True)
    item = listing["knowledge_bases"][0]
    assert item["doc_count"] == 3
    assert item["status"] == "ready"
    assert item["prefixes"] == ["api"]

    result = tool.kb_search(ctx, "demo", "订单同步 幂等", prefixes=["api"], top_k=3, mode="hybrid")
    assert result["effective_mode"] == "hybrid"
    assert result["results"], "应检索到订单同步文档"
    top = result["results"][0]
    assert top["path"] == "knowledge/api/order-sync.md"
    assert top["authority"] == "contract"
    assert 0.0 <= top["score"] <= 1.0
    assert all(item["status"] != "deprecated" for item in result["results"])


def test_read_by_path_and_doc_id(context) -> None:
    ctx, _repo, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)

    doc = tool.kb_read(ctx, kb_id="demo", path="api/order-sync.md", with_frontmatter=False)
    assert doc["indexed"] is True
    assert doc["front_matter"]["doc_type"] == "contract"
    assert "# 订单同步契约" in doc["content"]
    assert not doc["content"].lstrip().startswith("---")
    assert doc["ref"] == "main"

    by_id = tool.kb_read(ctx, doc_id=doc["doc_id"], with_frontmatter=True)
    assert by_id["path"] == doc["path"]
    assert by_id["content"].startswith("---")


def test_read_rejects_paths_outside_knowledge_root(context) -> None:
    """相对路径、反斜杠和绝对路径都不能逃出 knowledge_root。"""
    ctx, repo, api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    (repo / "outside.md").write_text("# 库外文件\n", encoding="utf-8")

    absolute_inside = tool.kb_read(ctx, path=str(api / "order-sync.md"))
    assert absolute_inside["path"] == "knowledge/api/order-sync.md"

    for unsafe in ("../outside.md", "knowledge/../outside.md", "..\\outside.md"):
        with pytest.raises(ValueError, match="不能包含"):
            tool.kb_read(ctx, kb_id="demo", path=unsafe)
    with pytest.raises(ValueError, match="知识库目录"):
        tool.kb_read(ctx, path=str(repo / "outside.md"))


def test_only_primary_index_ref_is_served(context) -> None:
    """serve_refs 不能启用多 ref；working/feature ref 会明确拒绝。"""
    ctx, _repo, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    ctx.kb("demo").serve_refs.append("feature/other")

    assert tool.kb_search(ctx, "demo", "订单", ref="main")["ref"] == "main"
    assert tool.kb_read(ctx, kb_id="demo", path="api/order-sync.md", ref="main")["ref"] == "main"
    for unsupported in ("working:t1", "feature/other"):
        with pytest.raises(ValueError, match="仅支持知识库主索引"):
            tool.kb_search(ctx, "demo", "订单", ref=unsupported)
        with pytest.raises(ValueError, match="仅支持知识库主索引"):
            tool.kb_read(ctx, kb_id="demo", path="api/order-sync.md", ref=unsupported)
        with pytest.raises(ValueError, match="仅支持知识库主索引"):
            tool.kb_reindex(ctx, "demo", ref=unsupported)


def test_incremental_and_delete(context) -> None:
    ctx, _repo, api = context
    index_kb(ctx, ctx.kb("demo"), full=True)

    (api / "legacy.md").unlink()
    (api / "order-sync.md").write_text(DOC + "\n补充：失败重试三次。\n", encoding="utf-8")
    report = index_kb(ctx, ctx.kb("demo"))
    assert report.updated == 1
    assert report.deleted == 1
    assert tool.kb_list(ctx)["knowledge_bases"][0]["doc_count"] == 2


def test_prefix_outside_partitions_rejected(context) -> None:
    ctx, _repo, _api = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    with pytest.raises(ValueError):
        tool.kb_search(ctx, "demo", "订单", prefixes=["adr"])


def test_init_guide_check(context) -> None:
    ctx, repo, _api = context
    guide = tool.kb_init_guide(ctx, source_type="embedded", repo=str(repo), check=True)
    assert "front matter" in guide["guide"].lower()
    assert guide["checks"]
    levels = {check["code"]: check["level"] for check in guide["checks"]}
    assert levels["knowledge_exists"] == "ok"
    assert levels["not_git"] == "error"


def test_register_new_knowledge_base(context) -> None:
    """注册新库时写入注册表，并补全与 CLI 一致的默认值。"""
    ctx, repo, _api = context
    result = tool.kb_register(ctx, "docs2", repo=str(repo), knowledge_root="knowledge")

    assert result["action"] == "created"
    entry = result["knowledge_base"]
    assert entry["repo"] == str(repo.resolve())
    assert entry["index_mode"] == "filesystem"
    assert entry["serve_refs"] == ["main"]
    assert entry["default_write"] == "proposal_only"

    reloaded = load_registry(ctx.file)
    assert reloaded.kb("docs2").knowledge_root == "knowledge"
    assert {item["kb_id"] for item in tool.kb_list(reloaded)["knowledge_bases"]} == {"demo", "docs2"}


def test_register_updates_only_given_fields(context) -> None:
    """更新已有库时只覆盖显式传入的字段。"""
    ctx, repo, _api = context
    tool.kb_register(ctx, "docs2", repo=str(repo), knowledge_root="knowledge")

    result = tool.kb_register(ctx, "docs2", vector_enabled=False, display_name="文档二")

    assert result["action"] == "updated"
    entry = result["knowledge_base"]
    assert entry["vector_enabled"] is False
    assert entry["display_name"] == "文档二"
    assert entry["repo"] == str(repo.resolve())
    assert entry["knowledge_root"] == "knowledge"


def test_register_rejects_missing_repo_and_invalid_id(context) -> None:
    """新增时必须提供存在的仓库目录，非法 kb_id 不落盘。"""
    ctx, _repo, _api = context
    with pytest.raises(FileNotFoundError):
        tool.kb_register(ctx, "missing", repo=str(ctx.base_dir / "nope"))
    with pytest.raises(ValueError):
        tool.kb_register(ctx, "bad id!", repo=".")
    assert "bad id!" not in ctx.file.read_text(encoding="utf-8")


def test_cli_kb_add_shares_register_validation(context, capsys) -> None:
    """CLI kb add 与 MCP kb_register 共用同一入口，校验与默认值完全一致。"""
    ctx, repo, _api = context

    # 非法 kb_id 与 MCP 一样被拒绝，且不落盘
    assert cli.main(["--config", str(ctx.file), "kb", "add", "--id", "bad id!", "--repo", str(repo)]) == 1
    assert "bad id!" in capsys.readouterr().out
    assert "bad id!" not in ctx.file.read_text(encoding="utf-8")

    # 正常新增：写回绝对路径与统一默认值，并附仓库检查结果
    assert cli.main(
        ["--config", str(ctx.file), "kb", "add", "--id", "docs2", "--repo", str(repo), "--knowledge-root", "knowledge"]
    ) == 0
    output = json.loads(capsys.readouterr().out)
    added = output["added"]
    assert added["repo"] == str(repo.resolve())
    assert added["index_mode"] == "filesystem"
    assert added["default_write"] == "proposal_only"
    assert added["display_name"] == "docs2"
    assert "checks" in output
    assert load_registry(ctx.file).kb("docs2").knowledge_root == "knowledge"

    # 重复注册保持 CLI 的 add 语义，直接报错而不是转为更新
    assert cli.main(["--config", str(ctx.file), "kb", "add", "--id", "docs2", "--repo", str(repo)]) == 1
    assert "已存在" in capsys.readouterr().out


def test_register_can_install_hooks_without_git(context) -> None:
    """install_hooks=true 直接写 .git/hooks，全过程不需要 git 命令。"""
    ctx, repo, _api = context
    (repo / ".git" / "hooks").mkdir(parents=True)

    result = tool.kb_register(
        ctx,
        "docs2",
        repo=str(repo),
        knowledge_root="knowledge",
        install_hooks=True,
        gateway_url="http://127.0.0.1:8787/",
    )

    hooks = result["hooks"]
    assert hooks["url"] == "http://127.0.0.1:8787"
    assert len(hooks["installed"]) == 2
    for name in ("post-commit", "post-merge"):
        raw = (repo / ".git" / "hooks" / name).read_bytes()
        assert b"KB_ID=docs2" in raw
        assert b"\r\n" not in raw


def test_register_hooks_error_does_not_rollback_registry(context) -> None:
    """非 Git 仓库装 hook 失败只返回错误，注册结果仍然保留。"""
    ctx, repo, _api = context
    result = tool.kb_register(ctx, "docs2", repo=str(repo), knowledge_root="knowledge", install_hooks=True)

    assert result["action"] == "created"
    assert result["hooks"]["installed"] == []
    assert "error" in result["hooks"]
    assert load_registry(ctx.file).kb("docs2").kb_id == "docs2"


def test_hooks_dir_resolves_gitdir_and_commondir(tmp_path) -> None:
    """纯文件解析支持 worktree 的 gitdir 与 commondir，非仓库直接报错。"""
    main_git = tmp_path / "main" / ".git"
    worktree_git = main_git / "worktrees" / "wt"
    worktree_git.mkdir(parents=True)
    (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")

    assert tool.git_hooks_dir(worktree) == (main_git / "hooks").resolve()

    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(RuntimeError):
        tool.git_hooks_dir(plain)
