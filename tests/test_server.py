"""MCP 工具注册与调用兼容性测试。"""

import asyncio

from kb_gateway.server import mcp


def test_mcp_tools_registered() -> None:
    """P0 工具保持注册，P2 统计与异步重建工具同时可用。"""
    tools = asyncio.run(mcp.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert {
        "kb_init_guide",
        "kb_hooks_template",
        "kb_list",
        "kb_search",
        "kb_read",
        "kb_stat",
        "kb_reindex",
    } <= by_name.keys()
    assert all(tool.description for tool in tools)
    assert by_name["kb_search"].input_schema["properties"]["mode"]["default"] == "hybrid"
    assert set(by_name["kb_reindex"].input_schema["properties"]) == {"kb_id", "ref", "full"}
    assert set(by_name["kb_hooks_template"].input_schema["properties"]) == {"kb_id", "url"}


def test_call_kb_list_tool(monkeypatch, tmp_path) -> None:
    """空注册表仍可通过 MCP 调用 kb_list，保持 P0 客户端兼容。"""
    registry = tmp_path / "kb_registry.yaml"
    registry.write_text("version: 1\nknowledge_bases: []\n", encoding="utf-8")
    monkeypatch.setenv("KB_CONFIG", str(registry))
    result = asyncio.run(mcp.call_tool("kb_list", {"include_prefixes": False}))
    assert not result.is_error
