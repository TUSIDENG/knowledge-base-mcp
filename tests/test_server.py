"""MCP 工具注册与调用兼容性测试。"""

import asyncio

from starlette.testclient import TestClient

from kb_gateway.api import mcp


def test_mcp_tools_registered() -> None:
    """P0 工具保持注册，P2/P3/P4 新增工具同时可用。"""
    tools = asyncio.run(mcp.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert {
        "kb_init_guide",
        "kb_hooks_template",
        "kb_register",
        "kb_list",
        "kb_search",
        "kb_read",
        "kb_stat",
        "kb_reindex",
        "kb_write_candidate",
        "kb_blackboard_write",
        "kb_blackboard_read",
        "kb_blackboard_lease",
        "kb_blackboard_inspect",
    } <= by_name.keys()
    assert all(tool.description for tool in tools)
    assert by_name["kb_search"].input_schema["properties"]["mode"]["default"] == "hybrid"
    assert set(by_name["kb_reindex"].input_schema["properties"]) == {"kb_id", "ref", "full"}
    assert set(by_name["kb_hooks_template"].input_schema["properties"]) == {"kb_id", "url"}
    assert "repo" in by_name["kb_register"].input_schema["properties"]


def test_call_kb_register_creates_registry(monkeypatch, tmp_path) -> None:
    """注册表不存在时，kb_register 先自动生成模板再写入知识库。"""
    registry = tmp_path / "nested" / "kb_registry.yaml"
    monkeypatch.setenv("KB_CONFIG", str(registry))
    repo = tmp_path / "repo" / "knowledge"
    repo.mkdir(parents=True)
    (repo / "index.md").write_text("# 索引\n", encoding="utf-8")

    result = asyncio.run(
        mcp.call_tool(
            "kb_register",
            {"kb_id": "demo", "repo": str(repo.parent), "knowledge_root": "knowledge"},
        )
    )

    assert not result.is_error
    assert registry.exists()
    assert "demo" in registry.read_text(encoding="utf-8")


def test_call_kb_list_tool(monkeypatch, tmp_path) -> None:
    """空注册表仍可通过 MCP 调用 kb_list，保持 P0 客户端兼容。"""
    registry = tmp_path / "kb_registry.yaml"
    registry.write_text("version: 1\nknowledge_bases: []\n", encoding="utf-8")
    monkeypatch.setenv("KB_CONFIG", str(registry))
    result = asyncio.run(mcp.call_tool("kb_list", {"include_prefixes": False}))
    assert not result.is_error


def test_web_page_uses_templates_and_static(monkeypatch, tmp_path) -> None:
    """管理页面由 Jinja2 渲染，HTMX/diff2html 走静态路由，目录穿越与缺失资源返回 404。"""
    registry = tmp_path / "kb_registry.yaml"
    registry.write_text("version: 1\nknowledge_bases: []\n", encoding="utf-8")
    monkeypatch.setenv("KB_CONFIG", str(registry))

    client = TestClient(mcp.streamable_http_app())
    try:
        page = client.get("/")
        assert page.status_code == 200
        assert 'href="/static/index.css"' in page.text
        assert 'src="/static/vendor/htmx.min.js"' in page.text
        assert 'src="/static/vendor/diff2html.min.js"' in page.text
        assert 'src="/static/app.js"' in page.text
        assert 'hx-get="/partials/status"' in page.text

        assert client.get("/static/index.css").status_code == 200
        js = client.get("/static/app.js")
        assert js.status_code == 200 and "Diff2Html" in js.text
        assert client.get("/static/vendor/htmx.min.js").status_code == 200
        assert client.get("/static/vendor/diff2html.min.js").status_code == 200
        assert client.get("/static/../templates/index.html").status_code == 404
        assert client.get("/static/missing.js").status_code == 404

        assert client.get("/kbs").status_code == 200
        assert client.get("/proposals").status_code == 200
        fragment = client.get("/partials/status")
        assert fragment.status_code == 200 and "<table>" in fragment.text
    finally:
        client.close()
