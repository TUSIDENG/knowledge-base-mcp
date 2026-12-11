"""P4 黑板：版本并存、访问记录、写入租约与冲突仲裁测试。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
import yaml

from kb_gateway.api import mcp
from kb_gateway.storage.blackboard import BlackboardStore


@pytest.fixture
def store(tmp_path: Path) -> BlackboardStore:
    """创建使用临时 SQLite 文件的黑板存储。"""
    return BlackboardStore(tmp_path / "meta.db")


def test_write_read_versioning_and_access(store: BlackboardStore) -> None:
    """新写入递增版本，旧版本标记 superseded，读取记录 read_version。"""
    first = store.write("run-1", "schema.oms_order", "# v1", "agent-a", "T1")
    assert first["entry"]["version"] == 1
    assert first["entry"]["status"] == "ready"

    latest = store.read("run-1", "schema.oms_order", agent_id="agent-b", task_id="T2")
    assert latest["content"] == "# v1"
    assert latest["outdated"] is False

    second = store.write("run-1", "schema.oms_order", "# v2", "agent-a", "T1")
    assert second["entry"]["version"] == 2

    old = store.read("run-1", "schema.oms_order", version=1, agent_id="agent-b", task_id="T2")
    assert old["content"] == "# v1"
    assert old["outdated"] is True
    assert old["latest_version"] == 2

    with sqlite3.connect(store.path) as conn:
        rows = conn.execute(
            "SELECT access_type, read_version FROM blackboard_access ORDER BY access_id"
        ).fetchall()
    assert ("write", None) in rows
    assert ("read", 1) in rows


def test_lease_blocks_other_agent_and_expires(store: BlackboardStore) -> None:
    """租约未过期时拒绝他人写入，释放或过期后可以接管。"""
    store.acquire_lease("run-1", "schema.oms_order", "agent-a", ttl_seconds=300)
    with pytest.raises(ValueError):
        store.acquire_lease("run-1", "schema.oms_order", "agent-b", ttl_seconds=300)
    with pytest.raises(ValueError):
        store.write("run-1", "schema.oms_order", "# b", "agent-b", "T2")

    released = store.release_lease("run-1", "schema.oms_order", "agent-a")
    assert released["released"] is True
    assert store.acquire_lease("run-1", "schema.oms_order", "agent-b")["holder_agent"] == "agent-b"

    store.acquire_lease("run-1", "schema.contract", "agent-a", ttl_seconds=0)
    assert store.acquire_lease("run-1", "schema.contract", "agent-b")["holder_agent"] == "agent-b"


def test_expected_version_mismatch_creates_conflict(store: BlackboardStore) -> None:
    """基于过期版本写入时登记冲突，仲裁后只保留选定版本为 ready。"""
    store.write("run-1", "schema.oms_order", "# v1", "agent-a", "T1")
    conflicted = store.write(
        "run-1",
        "schema.oms_order",
        "# v2 from stale base",
        "agent-b",
        "T2",
        expected_version=0,
    )
    assert conflicted["conflict_id"] is not None
    assert conflicted["entry"]["status"] == "conflict"

    conflicts = store.list_conflicts("run-1")
    assert len(conflicts) == 1
    assert conflicts[0]["versions"] == [1, 2]

    resolved = store.resolve_conflict(
        conflicted["conflict_id"],
        "human_decided",
        "scheduler",
        chosen_version=1,
    )
    assert resolved["resolution"] == "human_decided"
    assert store.read("run-1", "schema.oms_order")["content"] == "# v1"


def test_mcp_blackboard_roundtrip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """MCP 工具可完成写入与读取，并复用注册表 storage.sqlite_path。"""
    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir()
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "storage": {"sqlite_path": str(tmp_path / "meta.db")},
                "knowledge_bases": [],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))

    written = asyncio.run(
        mcp.call_tool(
            "kb_blackboard_write",
            {"run_id": "run-1", "key": "schema.oms_order", "content": "# v1", "task_id": "T1"},
        )
    )
    assert not written.is_error
    read = asyncio.run(
        mcp.call_tool(
            "kb_blackboard_read",
            {"run_id": "run-1", "key": "schema.oms_order", "task_id": "T2"},
        )
    )
    assert not read.is_error
