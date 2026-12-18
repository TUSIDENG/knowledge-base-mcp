"""单实例索引自动化：后台队列消费、工作区轮询与定时对账。"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from ..common import TEXT_SUFFIXES, matches_glob, run_git
from ..config import KnowledgeBase, RegistryContext, load_registry
from ..storage.jobs import MAINTENANCE_JOB_TYPE, AutomationStore
from .indexing import index_kb
from .maintenance import optimize_vectors

_LOGGER = logging.getLogger(__name__)


def _eligible(repo_rel: str, kb: KnowledgeBase) -> bool:
    """判断路径是否属于注册的知识文档范围。

    Args:
        repo_rel: 仓库相对路径。
        kb: 知识库配置。

    Returns:
        后缀、include 和 exclude 均通过时为真。
    """
    path = PurePosixPath(repo_rel)
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return False
    root = kb.knowledge_root.strip("./")
    if root:
        try:
            scan_rel = path.relative_to(root).as_posix()
        except ValueError:
            return False
    else:
        scan_rel = path.as_posix()
    return matches_glob(scan_rel, kb.include) and not matches_glob(scan_rel, kb.exclude)


def _eligible_image(ctx: RegistryContext, kb: KnowledgeBase, repo_rel: str) -> bool:
    """判断图片资产是否参与知识库索引，仅应用 exclude 与格式白名单。"""
    image_config = ctx.registry.embedding.image
    if not image_config.enabled or PurePosixPath(repo_rel).suffix.lower().lstrip(".") not in image_config.formats:
        return False
    root = kb.knowledge_root.strip("./")
    if root:
        try:
            scan_rel = PurePosixPath(repo_rel).relative_to(root).as_posix()
        except ValueError:
            return False
    else:
        scan_rel = PurePosixPath(repo_rel).as_posix()
    return not matches_glob(scan_rel, kb.exclude)


def _current_rev(ctx: RegistryContext, kb: KnowledgeBase, ref: str) -> str:
    """解析登记 ref 的完整提交哈希。

    Args:
        ctx: 注册表上下文。
        kb: 知识库配置。
        ref: 已验证的 Git ref。

    Returns:
        完整 commit SHA。
    """
    return run_git(ctx.repo_path(kb), "rev-parse", f"{ref}^{{commit}}").strip()


def _filesystem_snapshot(ctx: RegistryContext, kb: KnowledgeBase) -> tuple[str, dict[str, str]]:
    """计算支持文档的路径与 SHA-256 快照，忽略纯 mtime 变化。

    Args:
        ctx: 注册表上下文。
        kb: 文件系统模式知识库。

    Returns:
        整体内容指纹和每个仓库相对路径的内容哈希。
    """
    repo = ctx.repo_path(kb)
    root = ctx.scan_root(kb)
    if not root.exists():
        raise FileNotFoundError(f"知识库目录不存在：{root}")
    hashes: dict[str, str] = {}
    for file in sorted(root.rglob("*")):
        if not file.is_file():
            continue
        repo_rel = file.resolve().relative_to(repo).as_posix()
        if _eligible(repo_rel, kb):
            hashes[repo_rel] = hashlib.sha256(file.read_bytes()).hexdigest()
            continue
        # 图片不属于 Markdown include，但仍需参与指纹；仅应用 exclude 与格式白名单。
        if _eligible_image(ctx, kb, repo_rel):
            hashes[repo_rel] = hashlib.sha256(file.read_bytes()).hexdigest()
    fingerprint = hashlib.sha256()
    for path, digest in sorted(hashes.items()):
        fingerprint.update(path.encode("utf-8"))
        fingerprint.update(b"\0")
        fingerprint.update(digest.encode("ascii"))
        fingerprint.update(b"\n")
    return fingerprint.hexdigest(), hashes


def _git_dirty(ctx: RegistryContext, kb: KnowledgeBase) -> dict[str, str]:
    """读取主工作区未提交知识文档，不把其他 worktree 纳入扫描。

    Args:
        ctx: 注册表上下文。
        kb: Git 对象模式知识库。

    Returns:
        仓库相对路径到 Git 状态码的映射。
    """
    root = kb.knowledge_root.strip("./") or "."
    output = run_git(
        ctx.repo_path(kb),
        "-c",
        "core.quotepath=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--",
        root,
    )
    entries = output.split("\0")
    changes: dict[str, str] = {}
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        if "R" in status or "C" in status:
            index += 1
        if _eligible(path, kb) or _eligible_image(ctx, kb, path):
            changes[path] = status
    return changes


def _validate_ref(kb: KnowledgeBase, ref: str | None) -> str:
    """限制自动化只操作主索引 ref，避免不同 ref 覆盖同一套索引。

    Args:
        kb: 知识库配置。
        ref: 调用方请求的 ref，空值表示主索引 ref。

    Returns:
        当前唯一允许的 ``kb.index_ref``。

    Raises:
        ValueError: 请求了其他 ref；``serve_refs`` 目前只是预留配置。
    """
    return kb.resolve_ref(ref)


def enqueue_reindex(
    ctx: RegistryContext,
    kb_id: str,
    ref: str | None = None,
    full: bool = False,
    observed_rev: str | None = None,
    source: str = "manual",
    max_attempts: int = 3,
) -> dict[str, Any]:
    """校验注册表与 ref 后异步入队，不在调用线程执行 embedding。

    Args:
        ctx: 注册表上下文。
        kb_id: 知识库标识。
        ref: 目标 ref，默认 kb.index_ref。
        full: 是否全量重建。
        observed_rev: 可选提交哈希；文件系统模式通常传内容指纹。
        source: 任务来源。
        max_attempts: 最大执行尝试次数。

    Returns:
        新任务或去重命中的任务。
    """
    ctx.registry.require_storage()
    kb = ctx.kb(kb_id)
    selected = _validate_ref(kb, ref)
    fingerprint: str | None = None
    if kb.index_mode == "git-object":
        revision = observed_rev or _current_rev(ctx, kb, selected)
    else:
        fingerprint, _ = _filesystem_snapshot(ctx, kb)
        revision = observed_rev or fingerprint
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    return store.enqueue(
        kb_id,
        selected,
        full=full,
        observed_rev=revision,
        source=source,
        max_attempts=max_attempts,
        content_fingerprint=fingerprint,
    )


class AutomationService:
    """在独立线程串行消费索引任务，并调度 watcher 与兜底对账。"""

    def __init__(
        self,
        config_path: str | Path | None = None,
        watch: bool = True,
        scan_interval: float = 1.0,
        debounce: float = 5.0,
        reconcile_interval: float = 900.0,
        retry_base: float = 2.0,
        max_attempts: int = 3,
        lease_seconds: float = 60.0,
    ):
        """配置自动化服务；构造时不启动线程也不执行索引。

        Args:
            config_path: 注册表路径，空值沿用 KB_CONFIG 或默认位置。
            watch: 是否启用工作区扫描和定时对账；任务 worker 始终可用。
            scan_interval: watcher 轮询间隔秒数。
            debounce: 内容指纹保持不变所需的去抖秒数。
            reconcile_interval: 定时对账间隔秒数。
            retry_base: 失败任务首次指数退避秒数。
            max_attempts: 任务默认最大尝试次数。
            lease_seconds: running 任务租约秒数。
        """
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.watch = watch
        self.scan_interval = max(0.01, scan_interval)
        self.debounce = max(0.0, debounce)
        self.reconcile_interval = max(0.01, reconcile_interval)
        self.retry_base = retry_base
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self._owner = f"automation-{uuid.uuid4().hex}"
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._store_instance: AutomationStore | None = None
        self._pending_changes: dict[tuple[str, str], tuple[str, float]] = {}

    def _context_store(self) -> tuple[RegistryContext, AutomationStore]:
        """在线程内重新加载注册表，并获取无共享连接的存储门面。

        Returns:
            独立注册表上下文和自动化存储门面。
        """
        ctx = load_registry(self.config_path)
        ctx.registry.require_storage()
        if self._store_instance is None or self._store_instance.path != str(Path(ctx.registry.storage.sqlite_path)):
            self._store_instance = AutomationStore(ctx.registry.storage.sqlite_path)
        return ctx, self._store_instance

    @property
    def running(self) -> bool:
        """报告后台线程是否仍在运行，供生命周期测试和诊断使用。"""
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        """启动唯一后台 worker，并回收上次进程遗留的过期租约。"""
        if self.running:
            return
        _, store = self._context_store()
        store.recover_expired()
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(target=self._run, name="kb-gateway-automation", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """通知后台线程停止并等待退出，不强制中断正在执行的索引。

        Args:
            timeout: 最多等待后台线程的秒数。
        """
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            if not self._thread.is_alive():
                self._thread = None

    def enqueue(
        self,
        kb_id: str,
        ref: str | None = None,
        full: bool = False,
        observed_rev: str | None = None,
        source: str = "manual",
        force: bool = False,
    ) -> dict[str, Any]:
        """异步入队并唤醒 worker，适用于 HTTP 与 MCP 手动操作。

        Args:
            kb_id: 知识库标识。
            ref: 目标 ref。
            full: 是否全量重建。
            observed_rev: 可选观察版本。
            source: 任务来源。
            force: 为真时即使该版本已索引也重新入队，保证人工操作有可见任务。

        Returns:
            新任务或去重命中的任务。
        """
        ctx, store = self._context_store()
        kb = ctx.kb(kb_id)
        selected = _validate_ref(kb, ref)
        fingerprint: str | None = None
        if kb.index_mode == "git-object":
            revision = observed_rev or _current_rev(ctx, kb, selected)
        else:
            fingerprint, _ = _filesystem_snapshot(ctx, kb)
            revision = observed_rev or fingerprint
        job = store.enqueue(
            kb_id,
            selected,
            full=full,
            observed_rev=revision,
            source=source,
            max_attempts=self.max_attempts,
            content_fingerprint=fingerprint,
            force=force,
        )
        self._wake_event.set()
        return job

    def jobs(
        self,
        kb_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        """查询任务，不在 Web 请求线程触发索引。

        Args:
            kb_id: 可选知识库过滤条件。
            status: 可选状态过滤条件。
            limit: 最大返回数量。
            scope: 可选作用域过滤，``knowledge`` 为索引任务，``model`` 为模型任务。

        Returns:
            任务列表。
        """
        _, store = self._context_store()
        return store.list_jobs(kb_id=kb_id, status=status, limit=limit, scope=scope)

    def retry(self, job_id: str) -> dict[str, Any]:
        """重试持久化任务并唤醒后台 worker。

        Args:
            job_id: 失败任务标识。

        Returns:
            重试后的任务。
        """
        _, store = self._context_store()
        job = store.retry(job_id)
        self._wake_event.set()
        return job

    def wake(self) -> None:
        """唤醒后台 worker，立即消费新入队的任务（含模型安装/下载）。"""
        self._wake_event.set()

    def status(self, kb_id: str, ref: str | None = None) -> dict[str, Any]:
        """查询单库自动化状态和队列计数。

        Args:
            kb_id: 知识库标识。
            ref: 可选 ref，默认主索引 ref。

        Returns:
            自动化状态字典。
        """
        ctx, store = self._context_store()
        kb = ctx.kb(kb_id)
        return store.kb_status(kb_id, _validate_ref(kb, ref))

    def _stable(self, kb_id: str, ref: str, signature: str, now: float) -> bool:
        """仅当指纹在去抖窗口内未变化时允许发布事件。

        Args:
            kb_id: 知识库标识。
            ref: 主索引 ref。
            signature: 当前内容或 dirty 指纹。
            now: 单调时钟时间。

        Returns:
            去抖窗口已结束时为真。
        """
        key = (kb_id, ref)
        pending = self._pending_changes.get(key)
        if pending is None or pending[0] != signature:
            self._pending_changes[key] = (signature, now)
            return self.debounce == 0
        if now - pending[1] < self.debounce:
            return False
        self._pending_changes.pop(key, None)
        return True

    def _scan_git(self, ctx: RegistryContext, kb: KnowledgeBase, store: AutomationStore, now: float) -> None:
        """轮询 Git 提交和主工作区 dirty，未提交路径只标待提交。

        Args:
            ctx: 当前线程注册表上下文。
            kb: Git 对象模式知识库。
            store: 自动化存储。
            now: 单调时钟时间。
        """
        ref = kb.index_ref
        revision = _current_rev(ctx, kb, ref)
        state = store.kb_status(kb.kb_id, ref)
        store.observe(kb.kb_id, ref, revision)
        if state["indexed_rev"] != revision:
            store.enqueue(
                kb.kb_id,
                ref,
                observed_rev=revision,
                source="watcher",
                max_attempts=self.max_attempts,
            )
            self._wake_event.set()
        changes = _git_dirty(ctx, kb)
        signature = hashlib.sha256(json.dumps(changes, sort_keys=True).encode("utf-8")).hexdigest()
        state = store.kb_status(kb.kb_id, ref)
        if state["content_fingerprint"] == signature and state["dirty"] == bool(changes):
            self._pending_changes.pop((kb.kb_id, ref), None)
            return
        if self._stable(kb.kb_id, ref, signature, now):
            store.set_dirty(kb.kb_id, ref, bool(changes), sorted(changes), signature)

    def _scan_filesystem(self, ctx: RegistryContext, kb: KnowledgeBase, store: AutomationStore, now: float) -> None:
        """对文件系统内容快照去抖，稳定后才入队新增、修改或删除。

        Args:
            ctx: 当前线程注册表上下文。
            kb: 文件系统模式知识库。
            store: 自动化存储。
            now: 单调时钟时间。
        """
        ref = kb.index_ref
        fingerprint, _ = _filesystem_snapshot(ctx, kb)
        state = store.kb_status(kb.kb_id, ref)
        if state["content_fingerprint"] == fingerprint:
            self._pending_changes.pop((kb.kb_id, ref), None)
            return
        if not self._stable(kb.kb_id, ref, fingerprint, now):
            return
        store.observe(kb.kb_id, ref, fingerprint, fingerprint)
        if state["indexed_rev"] != fingerprint:
            store.enqueue(
                kb.kb_id,
                ref,
                observed_rev=fingerprint,
                source="watcher",
                max_attempts=self.max_attempts,
                content_fingerprint=fingerprint,
            )
            self._wake_event.set()

    def scan_once(self, now: float | None = None) -> None:
        """执行一次 watcher 扫描，便于测试短去抖窗口和离线事件。

        Args:
            now: 可选单调时钟时间，测试可传固定值。
        """
        current = time.monotonic() if now is None else now
        ctx, store = self._context_store()
        for kb in ctx.registry.knowledge_bases:
            try:
                if kb.index_mode == "git-object":
                    self._scan_git(ctx, kb, store, current)
                else:
                    self._scan_filesystem(ctx, kb, store, current)
            except Exception as exc:  # noqa: BLE001 - 单库扫描失败不能终止其他库
                _LOGGER.warning("扫描知识库 %s 失败：%s", kb.kb_id, exc)
                store.record_error(kb.kb_id, kb.index_ref, str(exc))

    def reconcile_once(self) -> None:
        """立即对账所有主 ref，补偿 hook 漏装、通知丢失和服务离线。"""
        ctx, store = self._context_store()
        for kb in ctx.registry.knowledge_bases:
            ref = kb.index_ref
            try:
                if kb.index_mode == "git-object":
                    revision = _current_rev(ctx, kb, ref)
                    fingerprint = None
                else:
                    fingerprint, _ = _filesystem_snapshot(ctx, kb)
                    revision = fingerprint
                state = store.kb_status(kb.kb_id, ref)
                store.observe(kb.kb_id, ref, revision, fingerprint)
                if state["indexed_rev"] != revision:
                    store.enqueue(
                        kb.kb_id,
                        ref,
                        observed_rev=revision,
                        source="reconcile",
                        max_attempts=self.max_attempts,
                        content_fingerprint=fingerprint,
                    )
                    self._wake_event.set()
                store.mark_reconciled(kb.kb_id, ref)
            except Exception as exc:  # noqa: BLE001 - 对账需继续处理其他知识库
                _LOGGER.warning("对账知识库 %s 失败：%s", kb.kb_id, exc)
                store.record_error(kb.kb_id, ref, str(exc))

    def _execute(self, job: dict[str, Any]) -> None:
        """按任务类型分发：reindex 走索引，maintenance 走向量表维护，模型任务走 ModelManager。

        Args:
            job: 已领取的 running 任务。
        """
        job_type = job.get("job_type") or "reindex"
        if job_type in {"runtime_install", "model_download"}:
            self._execute_model(job)
            return
        if job_type == MAINTENANCE_JOB_TYPE:
            self._execute_maintenance(job)
            return
        try:
            ctx, store = self._context_store()
            kb = ctx.kb(job["kb_id"])
            _validate_ref(kb, job["ref"])
            report = index_kb(ctx, kb, full=job["full"])
            store.mark_succeeded(
                job["job_id"],
                self._owner,
                job["observed_rev"] or report.indexed_ref,
                report.to_dict(),
            )
        except Exception as exc:  # noqa: BLE001 - 索引异常需进入持久化重试状态机
            _LOGGER.warning("索引任务 %s 失败：%s", job["job_id"], exc)
            _, store = self._context_store()
            store.mark_failed(job["job_id"], self._owner, str(exc), self.retry_base)

    def _execute_model(self, job: dict[str, Any]) -> None:
        """在后台线程执行模型安装或下载，并发布任务结果。

        Args:
            job: 已领取的 running 模型任务。
        """
        try:
            ctx, store = self._context_store()
            from ..models.manager import ModelManager  # 延迟导入避免循环依赖

            manager = ModelManager(self.config_path or (ctx.file if ctx else None))
            if job["job_type"] == "runtime_install":
                result = manager.execute_install()
            else:
                result = manager.execute_download(job["ref"])
            if not result.get("ok"):
                raise RuntimeError(result.get("log") or "模型任务执行失败")
            store.mark_succeeded(job["job_id"], self._owner, None, {"model": result})
        except Exception as exc:  # noqa: BLE001 - 模型任务异常需进入持久化重试状态机
            _LOGGER.warning("模型任务 %s 失败：%s", job["job_id"], exc)
            _, store = self._context_store()
            store.mark_failed(job["job_id"], self._owner, str(exc), self.retry_base)

    def _execute_maintenance(self, job: dict[str, Any]) -> None:
        """在后台线程执行向量表 compaction 与旧版本清理。

        维护任务不推进 ``automation_state``，避免把最后一次索引成功时间刷成本次维护时间。

        Args:
            job: 已领取的 running 维护任务。
        """
        try:
            ctx, store = self._context_store()
            kb = ctx.kb(job["kb_id"])
            _validate_ref(kb, job["ref"])
            result = optimize_vectors(ctx, kb)
            store.mark_succeeded(job["job_id"], self._owner, None, result, advance_state=False)
        except Exception as exc:  # noqa: BLE001 - 维护失败需进入持久化重试状态机
            _LOGGER.warning("维护任务 %s 失败：%s", job["job_id"], exc)
            _, store = self._context_store()
            store.mark_failed(job["job_id"], self._owner, str(exc), self.retry_base, advance_state=False)

    def _run(self) -> None:
        """串行执行任务，并在空闲时运行 watcher 与定时对账。"""
        next_scan = time.monotonic()
        next_reconcile = next_scan + self.reconcile_interval
        while not self._stop_event.is_set():
            try:
                _, store = self._context_store()
                job = store.claim_next(self._owner, self.lease_seconds)
                if job:
                    self._execute(job)
                    continue
                now = time.monotonic()
                if self.watch and now >= next_scan:
                    self.scan_once(now)
                    next_scan = now + self.scan_interval
                if self.watch and now >= next_reconcile:
                    self.reconcile_once()
                    next_reconcile = now + self.reconcile_interval
            except Exception as exc:  # noqa: BLE001 - 后台线程保持存活并等待下轮恢复
                _LOGGER.warning("自动化调度失败：%s", exc)
            self._wake_event.wait(self.scan_interval)
            self._wake_event.clear()
