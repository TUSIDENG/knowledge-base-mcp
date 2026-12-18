"""P3 共享写：提案创建、stale 校验、批准归档与 Web 审查页测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from kb_gateway import tool
from kb_gateway.api import mcp
from kb_gateway.config import load_registry
from kb_gateway.services import proposals as proposal_service
from kb_gateway.storage.jobs import AutomationStore


@pytest.fixture
def context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """创建带存储配置的隔离注册表，并把契约目录设为禁止提案。"""
    repo = tmp_path / "repo"
    knowledge = repo / "knowledge"
    (knowledge / "decisions").mkdir(parents=True)
    (knowledge / "api").mkdir(parents=True)
    (knowledge / "index.md").write_text("# 索引\n", encoding="utf-8")
    (knowledge / "api" / "order-sync.md").write_text("# 订单同步契约\n", encoding="utf-8")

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
                "storage": {"lancedb_path": "../data/lance", "sqlite_path": "../data/meta.db"},
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "vector_enabled": False,
                        "default_write": "proposal_only",
                        "prefix_rules": [{"glob": "knowledge/api/**", "write": "no"}],
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(), repo


def test_create_proposal_is_pending_and_writes_audit(context) -> None:
    """提案只入队，不直接落盘；diff 与审计记录可查。"""
    ctx, repo = context
    proposal = tool.kb_write_candidate(
        ctx,
        "demo",
        "knowledge/decisions/adr-001.md",
        "# ADR-001\n\n采用共享读 + 提案写。\n",
        "记录并发写入决策",
        task_id="task-1",
    )

    assert proposal["status"] == "pending"
    assert proposal["base_version"] is None
    assert proposal["target_path"] == "decisions/adr-001.md"
    assert "采用共享读" in proposal["diff"]
    assert not (repo / "knowledge" / "decisions" / "adr-001.md").exists()

    detail = proposal_service.get_proposal(ctx, proposal["proposal_id"])
    actions = {item["action"] for item in detail["audit"]}
    assert "proposal.created" in actions


def test_contract_directory_cannot_be_proposed(context) -> None:
    """契约目录写入策略为 no 时直接拒绝提案。"""
    ctx, _repo = context
    with pytest.raises(ValueError):
        tool.kb_write_candidate(ctx, "demo", "knowledge/api/order-sync.md", "改契约", "越权修改")


def test_concurrent_change_marks_proposal_stale(context) -> None:
    """提案生成后目标文件被他人修改，列表自动标 stale 且禁止批准。"""
    ctx, repo = context
    proposal = tool.kb_write_candidate(
        ctx, "demo", "knowledge/decisions/adr-002.md", "# ADR-002\n\nA 版本\n", "并发提案"
    )
    (repo / "knowledge" / "decisions" / "adr-002.md").write_text("# ADR-002\n\nB 版本\n", encoding="utf-8")

    items = proposal_service.list_proposals(ctx)
    assert items[0]["status"] == "stale"
    with pytest.raises(ValueError):
        proposal_service.approve_proposal(ctx, proposal["proposal_id"])


def test_approve_writes_file_and_enqueues_index(context) -> None:
    """批准后写入 LF 文件、记录审计并进入持久化索引队列。"""
    ctx, repo = context
    proposal = tool.kb_write_candidate(
        ctx, "demo", "knowledge/decisions/adr-003.md", "# ADR-003\n\n结论\n", "归档决策"
    )

    result = proposal_service.approve_proposal(ctx, proposal["proposal_id"], reviewer="tester")
    target = repo / "knowledge" / "decisions" / "adr-003.md"

    assert result["proposal"]["status"] == "approved"
    assert target.read_text(encoding="utf-8") == "# ADR-003\n\n结论\n"
    assert b"\r\n" not in target.read_bytes()
    jobs = AutomationStore(ctx.registry.storage.sqlite_path).list_jobs(kb_id="demo")
    assert jobs and jobs[0]["source"] == "proposal"

    detail = proposal_service.get_proposal(ctx, proposal["proposal_id"])
    assert "proposal.approved" in {item["action"] for item in detail["audit"]}


def test_stale_proposal_can_only_be_rejected(context) -> None:
    """stale 提案不能批准，但允许拒绝。"""
    ctx, repo = context
    proposal = tool.kb_write_candidate(
        ctx, "demo", "knowledge/decisions/adr-004.md", "# ADR-004\n\n提案\n", "过期提案"
    )
    (repo / "knowledge" / "decisions" / "adr-004.md").write_text("# ADR-004\n\n现状\n", encoding="utf-8")

    proposal_service.list_proposals(ctx)
    result = proposal_service.reject_proposal(ctx, proposal["proposal_id"], reviewer="tester", note="内容已变")

    assert result["proposal"]["status"] == "rejected"
    assert result["proposal"]["review_note"] == "内容已变"


def test_web_pages_and_proposal_api(context) -> None:
    """Web 页面、HTMX 片段与提案 API 均可访问。"""
    ctx, _repo = context
    proposal = tool.kb_write_candidate(
        ctx, "demo", "knowledge/decisions/adr-005.md", "# ADR-005\n\nWeb 审查\n", "页面测试"
    )

    client = TestClient(mcp.streamable_http_app())
    try:
        assert client.get("/").status_code == 200
        kbs_page = client.get("/kbs")
        assert kbs_page.status_code == 200
        assert 'id="kb-dialog"' in kbs_page.text and "新增知识库" in kbs_page.text
        assert client.get("/proposals").status_code == 200
        detail_page = client.get(f"/proposals/{proposal['proposal_id']}")
        assert detail_page.status_code == 200

        status_fragment = client.get("/partials/status")
        assert status_fragment.status_code == 200 and "<table>" in status_fragment.text
        assert client.get("/partials/jobs").status_code == 200
        assert client.get("/partials/kbs").status_code == 200
        form = client.get("/partials/kb-form")
        assert form.status_code == 200 and 'name="kb_id"' in form.text
        proposal_fragment = client.get(f"/partials/proposal/{proposal['proposal_id']}")
        assert proposal_fragment.status_code == 200 and 'id="diff-source"' in proposal_fragment.text
        assert "approve" in proposal_fragment.text

        listing = client.get("/api/proposals?status=pending").json()
        assert listing["proposals"][0]["proposal_id"] == proposal["proposal_id"]
        detail = client.get(f"/api/proposals/{proposal['proposal_id']}").json()
        assert detail["proposal"]["status"] == "pending"
    finally:
        client.close()


def test_api_cannot_approve_stale_proposal(context) -> None:
    """REST 批准接口同样拒绝 stale 提案。"""
    ctx, repo = context
    proposal = tool.kb_write_candidate(
        ctx, "demo", "knowledge/decisions/adr-006.md", "# ADR-006\n\n提案\n", "API 过期测试"
    )
    (repo / "knowledge" / "decisions" / "adr-006.md").write_text("# ADR-006\n\n现状\n", encoding="utf-8")

    client = TestClient(mcp.streamable_http_app())
    try:
        response = client.post(f"/api/proposals/{proposal['proposal_id']}/approve", json={})
        assert response.status_code == 400
        assert "stale" in response.json()["error"]

        fragment = client.get(f"/partials/proposal/{proposal['proposal_id']}")
        assert "禁止批准" in fragment.text
        assert "批准并写入" not in fragment.text
    finally:
        client.close()


def test_second_concurrent_proposal_becomes_stale_after_first_approved(context) -> None:
    """同一目标的两条并发提案，先批准一条后另一条自动 stale。"""
    ctx, _repo = context
    first = tool.kb_write_candidate(ctx, "demo", "decisions/adr-007.md", "# ADR-007\n\n方案 A\n", "方案 A")
    second = tool.kb_write_candidate(ctx, "demo", "decisions/adr-007.md", "# ADR-007\n\n方案 B\n", "方案 B")

    proposal_service.approve_proposal(ctx, first["proposal_id"], reviewer="tester")

    items = proposal_service.list_proposals(ctx, status="stale")
    assert [item["proposal_id"] for item in items] == [second["proposal_id"]]
    with pytest.raises(ValueError):
        proposal_service.approve_proposal(ctx, second["proposal_id"])


def test_web_form_can_create_knowledge_base(context, tmp_path: Path) -> None:
    """Web 表单可新增知识库，并写入审计记录。"""
    ctx, _repo = context
    new_repo = tmp_path / "newrepo"
    (new_repo / "knowledge").mkdir(parents=True)
    (new_repo / "knowledge" / "index.md").write_text("# 索引\n", encoding="utf-8")

    client = TestClient(mcp.streamable_http_app())
    try:
        response = client.post(
            "/partials/kbs",
            data={
                "mode": "create",
                "kb_id": "docs2",
                "display_name": "文档二",
                "repo": str(new_repo),
                "knowledge_root": "knowledge",
                "source_type": "external",
                "index_mode": "filesystem",
                "index_ref": "main",
                "vector_enabled": "on",
                "default_authority": "note",
                "default_write": "proposal_only",
                "include": "**/*.md",
                "exclude": "**/.obsidian/**",
            },
        )
        assert response.status_code == 200
        assert "已保存" in response.text
        trigger = response.headers.get("HX-Trigger") or ""
        assert '"toast"' in trigger and '"level": "success"' in trigger
        assert '"closeKbDialog": true' in trigger and '"refresh": true' in trigger

        reloaded = load_registry(ctx.file)
        assert reloaded.kb("docs2").display_name == "文档二"
        actions = [item["action"] for item in proposal_service.list_kb_audit(reloaded, "docs2")]
        assert "kb.created" in actions
    finally:
        client.close()
