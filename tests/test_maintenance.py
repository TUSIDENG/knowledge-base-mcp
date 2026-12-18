"""向量表维护链路测试：配置校验、索引收尾入队、后台执行与 CLI 手动维护。"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from kb_gateway import cli
from kb_gateway.config import Registry, load_registry
from kb_gateway.services.automation import AutomationService
from kb_gateway.services.indexing import index_kb
from kb_gateway.services.search import search
from kb_gateway.storage.jobs import AutomationStore
from kb_gateway.storage.vector import VectorStore


def _write_config(
    config: Path,
    repo: Path,
    optimize: bool = True,
    retention_days: int = 7,
) -> None:
    """重写测试注册表，便于在用例中途切换维护开关与保留期。

    Args:
        config: 注册表文件路径。
        repo: 知识库仓库路径。
        optimize: 是否启用索引收尾入队。
        retention_days: 历史版本保留天数。
    """
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "embedding": {
                    "active_profile": "hash",
                    "profiles": [{"profile_id": "hash", "type": "builtin", "dim": 16}],
                },
                "storage": {
                    "lancedb_path": "../data/lance",
                    "sqlite_path": "../data/meta.db",
                },
                "maintenance": {"optimize": optimize, "retention_days": retention_days},
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "index_ref": "main",
                        "include": ["**/*.md"],
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )


@pytest.fixture
def context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """创建带向量索引的最小文件系统知识库，并返回注册表上下文与仓库路径。"""
    repo = tmp_path / "repo"
    knowledge = repo / "knowledge"
    knowledge.mkdir(parents=True)
    (knowledge / "index.md").write_text("# 索引\n\n订单同步说明。\n", encoding="utf-8")
    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir()
    _write_config(config, repo)
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(config), repo, config


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """短轮询等待后台任务达到预期状态。

    Args:
        predicate: 达成预期时返回真的检查函数。
        timeout: 最长等待秒数。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "后台维护任务未在测试时限内完成"


def _data_files(ctx) -> list[Path]:
    """返回文本向量表 data 目录下的 fragment 文件列表。"""
    return sorted((Path(ctx.registry.storage.lancedb_path) / "kb_demo.lance" / "data").glob("*.lance"))


def _maintenance_jobs(ctx) -> list[dict]:
    """读取知识库作用域下的维护任务。"""
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    return [job for job in store.list_jobs(scope="knowledge") if job["job_type"] == "maintenance"]


def test_maintenance_config_defaults_and_validation() -> None:
    """维护配置默认开启且保留 7 天，负数保留期必须被拒绝。"""
    registry = Registry()
    assert registry.maintenance.optimize is True
    assert registry.maintenance.retention_days == 7
    with pytest.raises(ValidationError):
        Registry(maintenance={"retention_days": -1})


def test_index_enqueues_maintenance_only_when_writes_and_enabled(context) -> None:
    """索引收尾只入队维护任务：无写入或开关关闭时都不应产生新任务。"""
    ctx, repo, config = context
    report = index_kb(ctx, ctx.kb("demo"), full=True)
    assert report.maintenance_job
    jobs = _maintenance_jobs(ctx)
    assert len(jobs) == 1
    assert jobs[0]["job_id"] == report.maintenance_job
    assert jobs[0]["status"] == "queued" and jobs[0]["scope"] == "knowledge"
    assert jobs[0]["kb_id"] == "demo" and jobs[0]["ref"] == "main"

    skipped = index_kb(ctx, ctx.kb("demo"))
    assert skipped.skipped == 1 and skipped.maintenance_job is None
    assert len(_maintenance_jobs(ctx)) == 1

    _write_config(config, repo, optimize=False)
    disabled = load_registry(config)
    (repo / "knowledge" / "extra.md").write_text("# 新增\n", encoding="utf-8")
    disabled_report = index_kb(disabled, disabled.kb("demo"))
    assert disabled_report.added == 1 and disabled_report.maintenance_job is None
    assert len(_maintenance_jobs(disabled)) == 1


def test_worker_compacts_vectors_without_touching_index_state(context) -> None:
    """后台 worker 执行维护任务后 fragment 收敛，行数、检索与索引状态保持可用。"""
    ctx, repo, config = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    for name in ("b", "c"):
        (repo / "knowledge" / f"{name}.md").write_text(f"# {name}\n\n{name} 内容。\n", encoding="utf-8")
        last = index_kb(ctx, ctx.kb("demo"))
    before_rows = VectorStore(ctx.registry.storage.lancedb_path, "demo", 16).count()
    before_files = len(_data_files(ctx))
    assert before_files >= 3

    _write_config(config, repo, retention_days=0)
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    job_id = last.maintenance_job
    state_before = store.kb_status("demo", "main")["last_success_at"]
    service = AutomationService(watch=False, scan_interval=0.01, retry_base=0.01)
    service.start()
    try:
        _wait_for(lambda: store.get_job(job_id)["status"] == "succeeded")
    finally:
        service.stop()

    job = store.get_job(job_id)
    text_table = job["report"]["tables"]["text"]
    assert text_table["status"] == "optimized" and text_table["files_after"] < before_files
    assert len(_data_files(ctx)) < before_files
    assert VectorStore(ctx.registry.storage.lancedb_path, "demo", 16).count() == before_rows
    assert search(ctx, "demo", "订单同步", mode="vector")["results"]
    assert store.kb_status("demo", "main")["last_success_at"] == state_before


def test_cli_optimize_runs_directly_and_skips_missing_tables(context, capsys) -> None:
    """手动命令同步执行维护，并在向量表不存在时报告 missing 而不建空表。"""
    ctx, _repo, config = context
    index_kb(ctx, ctx.kb("demo"), full=True)
    assert cli.main(["--config", str(config), "optimize", "--kb", "demo", "--retention-days", "0"]) == 0
    report = json.loads(capsys.readouterr().out)["reports"][0]
    assert report["retention_days"] == 0
    assert report["tables"]["text"]["status"] == "optimized"
    assert report["tables"]["image"]["status"] == "missing"

    shutil.rmtree(Path(ctx.registry.storage.lancedb_path))
    assert cli.main(["--config", str(config), "optimize", "--kb", "demo"]) == 0
    empty = json.loads(capsys.readouterr().out)["reports"][0]
    assert empty["tables"]["text"]["status"] == "missing"
    assert not Path(ctx.registry.storage.lancedb_path, "kb_demo.lance").exists()
