"""P2 持久化队列、自动化 watcher、hook 与管理 API 测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from kb_gateway import cli, tool
from kb_gateway.config import load_registry
from kb_gateway.api import mcp
from kb_gateway.services.automation import AutomationService, _filesystem_snapshot
from kb_gateway.services.indexing import IndexReport
from kb_gateway.services.search import search
from kb_gateway.storage.jobs import AutomationStore


def _git(repo: Path, *args: str) -> str:
    """在临时仓库执行 Git 命令，失败时让测试立即暴露原因。

    Args:
        repo: 临时仓库路径。
        args: Git 子命令参数。

    Returns:
        标准输出。
    """
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _wait_for(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    """以短轮询等待后台状态，避免固定长睡眠造成缓慢测试。

    Args:
        predicate: 达成预期状态时返回真的检查函数。
        timeout: 最长等待秒数。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "后台任务未在测试时限内达到预期状态"


@pytest.fixture
def context_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """创建隔离注册表与主仓库，支持文件系统和 Git 对象两种模式。"""

    def create(mode: str = "filesystem", name: str = "repo"):
        """生成一个最小知识库并切换 KB_CONFIG。

        Args:
            mode: filesystem 或 git-object。
            name: 临时目录中的仓库名称。

        Returns:
            注册表上下文、主仓库路径和注册表文件路径。
        """
        repo = tmp_path / name
        knowledge = repo / "knowledge"
        knowledge.mkdir(parents=True)
        (knowledge / "index.md").write_text("# 索引\n", encoding="utf-8")
        if mode == "git-object":
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "p2@example.invalid")
            _git(repo, "config", "user.name", "P2 Test")
            _git(repo, "add", "knowledge")
            _git(repo, "commit", "-m", "initial")
        config_dir = tmp_path / f"{name}-cfg"
        config_dir.mkdir()
        config = config_dir / "kb_registry.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "embedding": {
                        "active_profile": "hash",
                        "profiles": [{"profile_id": "hash", "type": "builtin", "dim": 16}],
                    },
                    "storage": {
                        "lancedb_path": f"../{name}-data/lance",
                        "sqlite_path": f"../{name}-data/meta.db",
                    },
                    "knowledge_bases": [
                        {
                            "kb_id": "demo",
                            "source_type": "embedded" if mode == "git-object" else "external",
                            "repo": f"../{name}",
                            "knowledge_root": "knowledge",
                            "index_mode": mode,
                            "index_ref": "main",
                            "serve_refs": ["main"],
                            "include": ["**/*.md"],
                        }
                    ],
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("KB_CONFIG", str(config))
        return load_registry(config), repo, config

    return create


def test_filesystem_snapshot_tracks_image_changes(context_factory) -> None:
    """图片不在 Markdown include 中，但其二进制变化仍应触发对账入队。"""
    ctx, repo, _ = context_factory()
    before, _ = _filesystem_snapshot(ctx, ctx.kb("demo"))
    assets = repo / "knowledge" / "assets"
    assets.mkdir()
    (assets / "arch.png").write_bytes(b"first")
    after, hashes = _filesystem_snapshot(ctx, ctx.kb("demo"))
    assert after != before and "knowledge/assets/arch.png" in hashes


def test_queue_dedupes_and_updates_unstarted_job(tmp_path: Path) -> None:
    """重复通知复用未完成任务，新 rev 更新排队任务并为运行中新 rev 留后续任务。"""
    store = AutomationStore(tmp_path / "meta.db")
    first = store.enqueue("demo", "main", observed_rev="rev-1", source="watcher")
    duplicate = store.enqueue("demo", "main", observed_rev="rev-1", source="git-object")
    updated = store.enqueue("demo", "main", observed_rev="rev-2", source="manual", full=True)
    assert duplicate["job_id"] == first["job_id"] and duplicate["deduplicated"]
    assert updated["job_id"] == first["job_id"]
    assert updated["observed_rev"] == "rev-2" and updated["full"] is True
    assert len(store.list_jobs()) == 1

    running = store.claim_next("worker", lease_seconds=60)
    assert running and running["status"] == "running"
    same_running = store.enqueue("demo", "main", observed_rev="rev-2")
    follow_up = store.enqueue("demo", "main", observed_rev="rev-3", source="watcher")
    assert same_running["job_id"] == running["job_id"]
    assert follow_up["job_id"] != running["job_id"]
    stale_duplicate = store.enqueue("demo", "main", observed_rev="rev-2", source="git-object")
    assert stale_duplicate["job_id"] == running["job_id"]
    assert store.get_job(follow_up["job_id"])["observed_rev"] == "rev-3"
    assert len(store.list_jobs()) == 2


def test_retry_backoff_and_expired_lease_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """失败按指数退避进入死信，手工重试和服务重启租约回收均可恢复执行。"""
    clock = [1000.0]
    monkeypatch.setattr("kb_gateway.storage.jobs.time.time", lambda: clock[0])
    store = AutomationStore(tmp_path / "meta.db")
    job = store.enqueue("demo", "main", observed_rev="rev", max_attempts=2)
    running = store.claim_next("worker-a", lease_seconds=5)
    retrying = store.mark_failed(job["job_id"], "worker-a", "temporary", retry_base=1)
    assert running["attempt"] == 1
    assert retrying["status"] == "retry_wait" and retrying["next_retry_at"] == 1001
    assert store.claim_next("worker-a") is None

    clock[0] = 1001
    second = store.claim_next("worker-a", lease_seconds=5)
    assert second and second["attempt"] == 2
    failed = store.mark_failed(job["job_id"], "worker-a", "permanent", retry_base=1)
    assert failed["status"] == "failed" and failed["error"] == "permanent"
    retried = store.retry(job["job_id"])
    assert retried["status"] == "queued" and retried["attempt"] == 0

    leased = store.claim_next("worker-a", lease_seconds=5)
    assert leased and leased["lease_expires_at"] == 1006
    restarted = AutomationStore(tmp_path / "meta.db")
    assert restarted.recover_expired(now=1005) == 0
    assert restarted.recover_expired(now=1006) == 1
    assert restarted.get_job(job["job_id"])["status"] == "queued"


def test_background_service_success_and_failure_state(context_factory, monkeypatch: pytest.MonkeyPatch) -> None:
    """后台重试成功才推进 indexed_rev，后续永久失败保留旧版本并公开错误。"""
    ctx, repo, _ = context_factory()
    calls = {"count": 0}

    def fake_index(ctx, kb, full: bool = False):
        """模拟首次暂时失败、第二次成功及后续永久失败的索引器。"""
        calls["count"] += 1
        if calls["count"] != 2:
            raise RuntimeError("embedding unavailable")
        return IndexReport(kb_id=kb.kb_id, indexed_ref="worktree")

    monkeypatch.setattr("kb_gateway.services.automation.index_kb", fake_index)
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    service = AutomationService(watch=False, scan_interval=0.01, retry_base=0.01, max_attempts=2)
    service.start()
    try:
        first = service.enqueue("demo")
        _wait_for(lambda: store.get_job(first["job_id"])["status"] == "succeeded")
        succeeded = store.get_job(first["job_id"])
        assert succeeded["attempt"] == 2
        indexed_rev = store.kb_status("demo", "main")["indexed_rev"]
        assert indexed_rev == first["observed_rev"]

        (repo / "knowledge" / "index.md").write_text("# 新内容\n", encoding="utf-8")
        second = service.enqueue("demo")
        _wait_for(lambda: store.get_job(second["job_id"])["status"] == "failed")
        status = store.kb_status("demo", "main")
        assert status["indexed_rev"] == indexed_rev
        assert status["last_error"] == "embedding unavailable"
    finally:
        service.stop()
    assert not service.running


def test_filesystem_watcher_fingerprint_and_debounce(context_factory) -> None:
    """纯 mtime 不入队，新增修改删除只在内容指纹稳定去抖后合并任务。"""
    ctx, repo, _ = context_factory()
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    service = AutomationService(watch=False, debounce=5)
    service.scan_once(now=0)
    service.scan_once(now=4)
    assert store.list_jobs() == []
    service.scan_once(now=5)
    initial = store.list_jobs()[0]
    running = store.claim_next("test")
    store.mark_succeeded(initial["job_id"], "test", initial["observed_rev"], {})
    assert running

    document = repo / "knowledge" / "index.md"
    os.utime(document, (time.time() + 100, time.time() + 100))
    service.scan_once(now=6)
    service.scan_once(now=30)
    assert len(store.list_jobs()) == 1

    document.write_text("# 修改\n", encoding="utf-8")
    service.scan_once(now=31)
    service.scan_once(now=35)
    assert len(store.list_jobs()) == 1
    service.scan_once(now=36)
    assert len(store.list_jobs()) == 2
    pending = next(job for job in store.list_jobs() if job["status"] == "queued")
    previous_rev = pending["observed_rev"]

    document.write_text("# 再次修改\n", encoding="utf-8")
    service.scan_once(now=37)
    service.scan_once(now=42)
    assert len(store.list_jobs()) == 2
    assert store.get_job(pending["job_id"])["observed_rev"] != previous_rev
    previous_rev = store.get_job(pending["job_id"])["observed_rev"]

    document.unlink()
    service.scan_once(now=43)
    service.scan_once(now=48)
    assert len(store.list_jobs()) == 2
    assert store.get_job(pending["job_id"])["observed_rev"] != previous_rev


def test_git_dirty_waits_for_commit_and_reconcile_converges(context_factory) -> None:
    """Git 未提交内容仅标 waiting_commit，新提交由定时对账幂等补入队。"""
    ctx, repo, _ = context_factory(mode="git-object", name="git-repo")
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    revision = _git(repo, "rev-parse", "HEAD")
    seeded = store.enqueue("demo", "main", observed_rev=revision)
    claimed = store.claim_next("seed")
    assert claimed
    store.mark_succeeded(seeded["job_id"], "seed", revision, {})
    service = AutomationService(watch=False, debounce=5)
    service.scan_once(now=0)
    service.scan_once(now=5)

    document = repo / "knowledge" / "index.md"
    document.write_text("# 未提交草稿\n", encoding="utf-8")
    service.scan_once(now=6)
    service.scan_once(now=10)
    assert len(store.list_jobs()) == 1
    service.scan_once(now=11)
    status = store.kb_status("demo", "main")
    assert status["dirty"] and status["waiting_commit"]
    assert status["dirty_paths"] == ["knowledge/index.md"]
    assert status["indexed_rev"] == revision
    assert len(store.list_jobs()) == 1

    _git(repo, "add", "knowledge/index.md")
    _git(repo, "commit", "-m", "publish")
    new_revision = _git(repo, "rev-parse", "HEAD")
    service.reconcile_once()
    jobs = store.list_jobs()
    assert len(jobs) == 2
    queued = next(job for job in jobs if job["status"] == "queued")
    assert queued["observed_rev"] == new_revision and queued["source"] == "reconcile"
    service.reconcile_once()
    assert len(store.list_jobs()) == 2
    assert store.kb_status("demo", "main")["indexed_rev"] == revision


def test_hook_install_and_offline_exit(context_factory, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """hook 安装兼容 worktree，脚本只通知且服务不可用时仍以零退出。"""
    ctx, repo, config = context_factory(mode="git-object", name="hook-repo")
    exit_code = cli.main(
        ["--config", str(config), "hooks", "install", "--kb", "demo", "--url", "http://127.0.0.1:1"]
    )
    assert exit_code == 0
    capsys.readouterr()
    hooks_dir = tool.git_hooks_dir(repo)
    for name in ("post-commit", "post-merge"):
        content = (hooks_dir / name).read_text(encoding="utf-8")
        assert "KB_ID=demo" in content
        assert "git-object" in content and "full" in content
        assert "kb-gateway reindex" not in content

    plan = tool.kb_hooks_template(ctx, "demo", "http://127.0.0.1:1/")
    assert plan["hooks_dir"] == str(hooks_dir)
    assert plan["url"] == "http://127.0.0.1:1"
    assert {item["name"] for item in plan["files"]} == {"post-commit", "post-merge"}
    for item in plan["files"]:
        assert item["content"] == (hooks_dir / item["name"]).read_text(encoding="utf-8")

    worktree = tmp_path / "linked-worktree"
    _git(repo, "worktree", "add", "-b", "feature", str(worktree))
    assert (worktree / ".git").is_file()
    assert tool.git_hooks_dir(worktree) == hooks_dir

    (repo / "knowledge" / "index.md").write_text("# 触发离线 hook\n", encoding="utf-8")
    _git(repo, "add", "knowledge/index.md")
    output = _git(repo, "commit", "-m", "trigger offline hook")
    assert "trigger offline hook" in output

    git_executable = shutil.which("git")
    assert git_executable
    shell = Path(git_executable).resolve().parent.parent / "bin" / "sh.exe"
    if not shell.exists():
        pytest.skip("当前 Git 未附带 POSIX shell，已通过真实提交验证 hook 不阻塞")
    completed = subprocess.run(
        [str(shell), (hooks_dir / "post-commit").as_posix()],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0
    assert "服务暂不可用" in completed.stdout + completed.stderr


def test_hooks_template_rejects_bad_input(context_factory) -> None:
    """模板工具只接受已注册知识库与 http(s) 地址。"""
    ctx, _, _ = context_factory(mode="git-object", name="hook-errors")
    with pytest.raises(ValueError):
        tool.kb_hooks_template(ctx, "demo", "ftp://127.0.0.1:8787")
    with pytest.raises(KeyError):
        tool.kb_hooks_template(ctx, "missing")


def test_cli_jobs_list_and_retry(context_factory, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI 可读取持久化任务并重试 retry_wait 任务。"""
    ctx, _, config = context_factory(name="cli-repo")
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    job = store.enqueue("demo", "main", observed_rev="rev")
    assert store.claim_next("worker")
    store.mark_failed(job["job_id"], "worker", "failed")
    assert cli.main(["--config", str(config), "jobs", "list", "--kb", "demo"]) == 0
    assert job["job_id"] in capsys.readouterr().out
    assert cli.main(["--config", str(config), "jobs", "retry", job["job_id"]]) == 0
    assert store.get_job(job["job_id"])["status"] == "queued"


def test_background_real_index_is_searchable(context_factory) -> None:
    """真实后台任务完成向量与 BM25 索引后，可立即执行混合检索。"""
    ctx, repo, _ = context_factory(name="real-index-repo")
    (repo / "knowledge" / "index.md").write_text("# 索引\n\n订单同步接口支持幂等。\n", encoding="utf-8")
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    service = AutomationService(watch=False, scan_interval=0.01, retry_base=0.01, max_attempts=1)
    service.start()
    try:
        job = service.enqueue("demo")
        _wait_for(lambda: store.get_job(job["job_id"])["status"] == "succeeded")
        result = search(ctx, "demo", "订单同步", mode="hybrid")
        assert result["effective_mode"] == "hybrid"
        assert result["degraded_reason"] is None
        assert result["results"]
        assert store.kb_status("demo", "main")["indexed_rev"] == job["observed_rev"]
    finally:
        service.stop()


def test_management_api_and_status_page(context_factory) -> None:
    """管理 API 幂等入队、查询状态、拒绝非法 ref 并支持失败任务重试。"""
    ctx, _, _ = context_factory(name="api-repo")
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    client = TestClient(mcp.streamable_http_app())
    try:
        response = client.post("/api/kbs/demo/reindex", json={"source": "web", "full": False})
        assert response.status_code == 202
        job = response.json()
        duplicate = client.post("/api/kbs/demo/reindex", json={"source": "git-object"})
        assert duplicate.json()["job_id"] == job["job_id"]
        assert client.get("/api/jobs", params={"kb_id": "demo"}).json()["jobs"]
        status = client.get("/api/kbs/demo/index-status")
        assert status.status_code == 200 and status.json()["observed_rev"] == job["observed_rev"]
        assert client.get("/").status_code == 200
        assert client.post("/api/kbs/demo/reindex", json={"ref": "unknown"}).status_code == 400

        claimed = store.claim_next("api-test")
        assert claimed
        store.mark_failed(job["job_id"], "api-test", "temporary")
        retried = client.post(f"/api/jobs/{job['job_id']}/retry")
        assert retried.status_code == 200 and retried.json()["status"] == "queued"
    finally:
        client.close()


def test_web_reindex_reports_toast_instead_of_silent_dedupe(context_factory) -> None:
    """增量重建即使被去重也要返回可读提示，避免点击按钮后没有任何反馈。"""
    ctx, _repo, _ = context_factory(name="toast-repo")
    client = TestClient(mcp.streamable_http_app())
    try:
        first = client.post("/partials/kbs/reindex/demo")
        assert first.status_code == 200, first.text
        payload = json.loads(first.headers["HX-Trigger"])
        assert payload["refreshIndex"] is True
        assert payload["toast"]["level"] == "success"
        assert "已提交" in payload["toast"]["message"]

        second = client.post("/partials/kbs/reindex/demo")
        deduped = json.loads(second.headers["HX-Trigger"])["toast"]
        assert deduped["level"] in {"info", "warning"}
        assert deduped["message"]

        # 该版本已索引完成且没有活动任务时，人工点击必须重新产生可见任务
        store = AutomationStore(ctx.registry.storage.sqlite_path)
        claimed = store.claim_next("toast-test")
        store.mark_succeeded(claimed["job_id"], "toast-test", claimed["observed_rev"], {})
        third = client.post("/partials/kbs/reindex/demo")
        payload = json.loads(third.headers["HX-Trigger"])["toast"]
        assert payload["level"] == "success"
        queued = store.list_jobs(kb_id="demo")[0]
        assert queued["status"] == "queued"
        assert queued["job_id"] in client.get("/partials/jobs").text
    finally:
        client.close()
