"""向量模型管理器：profile CRUD、活动切换、运行时安装/下载/启停、状态观测。

管理器直接读写注册表 YAML，运行时状态写入 meta.db 的 model_runtime 表，后台任务
交给 AutomationStore 入队，由自动化 worker 串行执行（安装、下载、全量重建）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from ..config import DownloadConfig, EmbeddingProfile, load_raw, load_registry, registry_file, save_raw
from ..services.search import invalidate_embedder_cache
from ..storage.jobs import AutomationStore
from ..storage.state import StateStore
from . import runtime
from .generation import text_generation, vision_generation
from .store import GLOBAL_INSTALL_KEY, ModelRuntimeStore


def _project_root() -> Path:
    """解析 uv 工程根目录，优先使用环境变量，其次回退到当前包所在仓库根。"""
    env = os.environ.get("KB_PROJECT_ROOT")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[2]


def _open_directory(path: Path) -> None:
    """用系统文件管理器打开目录；非 Windows 平台不等待进程退出。"""
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    command = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class ModelManager:
    """向量模型配置与运行时的统一操作门面。"""

    def __init__(self, config_path: str | Path | None = None) -> None:
        self.config_path = Path(config_path).expanduser() if config_path else registry_file()

    # ------------------------------------------------------------------
    # 注册表读写
    # ------------------------------------------------------------------
    def _ctx(self):
        return load_registry(self.config_path)

    def _sqlite_path(self, ctx) -> str:
        """模型状态在索引存储缺省时落在注册表旁，保证纯模型配置仍可使用。"""
        return ctx.registry.storage.sqlite_path or str(self.config_path.parent / "meta.db")

    def _load_raw(self) -> dict:
        if not self.config_path.exists():
            raise FileNotFoundError(f"注册表不存在：{self.config_path}")
        return load_raw(self.config_path)

    def _save_raw(self, data: dict) -> None:
        save_raw(self.config_path, data)
        invalidate_embedder_cache()

    @staticmethod
    def _profile_dict(profile: EmbeddingProfile) -> dict:
        data = profile.model_dump(mode="json")
        data["secret_configured"] = bool(runtime.resolve_secret(profile.secret_ref))
        return data

    # ------------------------------------------------------------------
    # profile 列表与 CRUD
    # ------------------------------------------------------------------
    def list_profiles(self) -> dict:
        """返回全部 profile、活动标记与运行时状态。"""
        ctx = self._ctx()
        embedding = ctx.registry.embedding
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            rows = {row["profile_id"]: row for row in runtime_store.all()}
            inventory = runtime.local_model_inventory(
                ctx.registry.storage.cache_dir(), embedding.download.source
            )
            installed_by_model = {item["model"]: item for item in inventory["installed"]}
            profiles = []
            for profile in embedding.profiles:
                item = self._profile_dict(profile)
                item["is_active_text"] = profile.profile_id == embedding.active_profile
                item["is_active_vision"] = profile.profile_id == embedding.vision_profile
                item["is_active_ocr"] = profile.profile_id == embedding.ocr_profile
                item["installed_model"] = installed_by_model.get(profile.model)
                item["runtime"] = rows.get(profile.profile_id)
                profiles.append(item)
            return {
                "active_profile": embedding.active_profile,
                "vision_profile": embedding.vision_profile,
                "ocr_profile": embedding.ocr_profile,
                "download": embedding.download.model_dump(mode="json"),
                "image": embedding.image.model_dump(mode="json"),
                "profiles": profiles,
                "local_available": runtime.local_models_available(),
                "vision_available": runtime.vision_models_available(),
                "ocr_available": runtime.ocr_models_available(),
                "local_models": inventory,
                "global_install": rows.get(GLOBAL_INSTALL_KEY),
            }
        finally:
            runtime_store.close()

    def get_profile(self, profile_id: str) -> dict:
        ctx = self._ctx()
        for profile in ctx.registry.embedding.profiles:
            if profile.profile_id == profile_id:
                return self._profile_dict(profile)
        raise KeyError(f"未知 profile：{profile_id}")

    def open_installed_model(self, model: str, revision: str | None = None) -> dict:
        """打开已安装模型的快照目录，只允许访问清单扫描出的缓存路径。

        Args:
            model: 已安装模型的仓库 ID。
            revision: 可选快照标识，用于区分同一模型的多个版本。

        Returns:
            打开结果及实际目录。

        Raises:
            FileNotFoundError: 模型尚未下载或指定版本不在已安装清单中。
        """
        ctx = self._ctx()
        cache = ctx.registry.storage.cache_dir().resolve()
        source = ctx.registry.embedding.download.source
        inventory = runtime.local_model_inventory(cache, source)
        installed = next(
            (
                item
                for item in inventory["installed"]
                if item["model"] == model and (not revision or item["revision"] == revision)
            ),
            None,
        )
        if installed is None:
            raise FileNotFoundError(f"模型尚未下载或版本不在缓存中：{model}")
        target = (
            cache / f"models--{model.replace('/', '--')}" / "snapshots" / installed["revision"]
        ).resolve()
        target.relative_to(cache)
        if not target.is_dir():
            raise FileNotFoundError(f"模型目录不存在：{target}")
        _open_directory(target)
        return {"opened": True, "path": str(target)}

    def upsert_profile(self, data: dict) -> dict:
        """新增或覆盖一个 profile，校验通过后写回注册表。"""
        profile = EmbeddingProfile.model_validate(data)
        raw = self._load_raw()
        embedding = raw.setdefault("embedding", {})
        profiles = embedding.setdefault("profiles", [])
        replaced = False
        for index, existing in enumerate(profiles):
            if existing.get("profile_id") == profile.profile_id:
                profiles[index] = profile.model_dump(mode="json")
                replaced = True
                break
        if not replaced:
            profiles.append(profile.model_dump(mode="json"))
        if not embedding.get("active_profile"):
            embedding["active_profile"] = profile.profile_id
        self._save_raw(raw)
        return self._profile_dict(profile)

    def delete_profile(self, profile_id: str) -> None:
        raw = self._load_raw()
        embedding = raw.setdefault("embedding", {})
        if embedding.get("active_profile") == profile_id:
            raise ValueError("不能删除当前文本活动 profile，请先切换")
        if embedding.get("vision_profile") == profile_id:
            raise ValueError("不能删除当前视觉活动 profile，请先切换")
        profiles = embedding.get("profiles", [])
        embedding["profiles"] = [p for p in profiles if p.get("profile_id") != profile_id]
        self._save_raw(raw)
        ctx = self._ctx()
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            runtime_store.delete(profile_id)
        finally:
            runtime_store.close()

    # ------------------------------------------------------------------
    # 活动切换：代次变化时触发对应向量表全量重建
    # ------------------------------------------------------------------
    def activate(self, profile_id: str, kind: str = "text") -> dict:
        """切换文本、视觉或 OCR 活动 profile，受影响的索引自动入队重建。

        Args:
            profile_id: 目标 profile。
            kind: text 切换 active_profile，vision 切换 vision_profile，ocr 切换 ocr_profile。

        Returns:
            含切换结果与入队重建的知识库列表。
        """
        if kind not in {"text", "vision", "ocr"}:
            raise ValueError("kind 只能是 text、vision 或 ocr")
        raw = self._load_raw()
        embedding = raw.setdefault("embedding", {})
        profiles = embedding.get("profiles", [])
        selected = next((p for p in profiles if p.get("profile_id") == profile_id), None)
        if selected is None:
            raise KeyError(f"未知 profile：{profile_id}")
        if selected.get("modality", "text") != kind:
            raise ValueError(f"profile {profile_id} 的用途是 {selected.get('modality', 'text')}，不能切换为 {kind}")
        key = {"text": "active_profile", "vision": "vision_profile", "ocr": "ocr_profile"}[kind]
        previous = embedding.get(key)
        embedding[key] = profile_id
        self._save_raw(raw)

        ctx = self._ctx()
        store = StateStore(self._sqlite_path(ctx))
        jobs = AutomationStore(self._sqlite_path(ctx))
        try:
            if kind == "text":
                target_gen = text_generation(ctx.registry.embedding.active())
            elif kind == "vision":
                target_gen = vision_generation(ctx.registry.embedding.vision())
            else:
                target_gen = None
            state_column = "model_generation" if kind == "text" else "vision_generation"
            queued: list[str] = []
            source = {"text": "model_switch", "vision": "vision_switch", "ocr": "ocr_switch"}[kind]
            for kb in ctx.registry.knowledge_bases:
                if kind == "text" and not kb.vector_enabled:
                    continue
                if kind == "ocr":
                    # OCR 只改图片派生的文本分块，必须重建分块与向量才能生效。
                    jobs.enqueue(kb.kb_id, kb.index_ref, full=True, source=source)
                    queued.append(kb.kb_id)
                    continue
                row = store.kb_state(kb.kb_id)
                if not row or not row[state_column]:
                    continue
                if row[state_column] != target_gen:
                    jobs.enqueue(kb.kb_id, kb.index_ref, full=(kind == "text"), source=source)
                    queued.append(kb.kb_id)
            return {
                "kind": kind,
                "profile_id": profile_id,
                "previous": previous,
                "queued_rebuild": queued,
            }
        finally:
            store.close()

    # ------------------------------------------------------------------
    # 线上连通性探测
    # ------------------------------------------------------------------
    def test(self, profile_id: str) -> dict:
        """对线上 profile 发最小请求探测连通性，并记录运行时健康状态。"""
        ctx = self._ctx()
        profile = None
        for candidate in ctx.registry.embedding.profiles:
            if candidate.profile_id == profile_id:
                profile = candidate
                break
        if profile is None:
            raise KeyError(f"未知 profile：{profile_id}")
        result = runtime.test_online_profile(profile)
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            if result["ok"]:
                runtime_store.set(profile_id, runtime_status="running", last_error="")
            else:
                runtime_store.set(profile_id, runtime_status="unhealthy", last_error=result["error"] or "探测失败")
        finally:
            runtime_store.close()
        return result

    # ------------------------------------------------------------------
    # 本地运行时：安装 / 下载 / 启停
    # ------------------------------------------------------------------
    def install_status(self) -> dict:
        ctx = self._ctx()
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            row = runtime_store.get(GLOBAL_INSTALL_KEY)
            available = runtime.local_models_available()
            if available and (not row or row["install_status"] != "installed"):
                runtime_store.set(GLOBAL_INSTALL_KEY, install_status="installed", last_error="")
                row = runtime_store.get(GLOBAL_INSTALL_KEY)
            elif not available and row and row["install_status"] == "installed":
                # 环境被外部清理后不能继续显示“已安装”，否则页面会自相矛盾。
                runtime_store.set(GLOBAL_INSTALL_KEY, install_status="idle", last_error="")
                row = runtime_store.get(GLOBAL_INSTALL_KEY)
            return {
                "local_available": available,
                "vision_available": runtime.vision_models_available(),
                "ocr_available": runtime.ocr_models_available(),
                "status": row,
            }
        finally:
            runtime_store.close()

    def download_settings(self) -> dict:
        """返回全局下载设置，供模型配置页展示。"""
        return self._ctx().registry.embedding.download.model_dump(mode="json")

    def save_download_settings(self, data: dict) -> dict:
        """保存下载来源、镜像地址与代理；代理未写协议时补 http://。

        Args:
            data: source、hf_endpoint、modelscope_endpoint、proxy 字段。

        Returns:
            归一化后实际保存的设置。
        """
        config = DownloadConfig.model_validate(data).normalized()
        raw = self._load_raw()
        embedding = raw.setdefault("embedding", {})
        embedding["download"] = config.model_dump(mode="json", exclude_none=True)
        self._save_raw(raw)
        return config.model_dump(mode="json")

    def enqueue_install(self) -> dict:
        """入队 local-models 安装任务；已安装时直接返回。"""
        status = self.install_status()
        if status["local_available"]:
            return {"already_installed": True, "job": None}
        ctx = self._ctx()
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        jobs = AutomationStore(self._sqlite_path(ctx))
        try:
            runtime_store.set(GLOBAL_INSTALL_KEY, install_status="installing", last_error="")
            job = jobs.enqueue_model("runtime_install", "", source="web")
        finally:
            runtime_store.close()
        return {"already_installed": False, "job": job}

    def execute_install(self) -> dict:
        """worker 端执行安装并更新状态。"""
        ctx = self._ctx()
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            ok, log = runtime.install_local_models(_project_root())
            if ok:
                runtime_store.set(GLOBAL_INSTALL_KEY, install_status="installed", last_error="")
            else:
                runtime_store.set(GLOBAL_INSTALL_KEY, install_status="failed", last_error=log[:1000])
            return {"ok": ok, "log": log[-2000:]}
        finally:
            runtime_store.close()

    def enqueue_download(self, profile_id: str) -> dict:
        """入队本地模型预加载/下载任务。"""
        ctx = self._ctx()
        profile = self._find_profile(ctx, profile_id)
        if profile.type != "local":
            raise ValueError(f"profile {profile_id} 不是本地模型，无需下载")
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        jobs = AutomationStore(self._sqlite_path(ctx))
        try:
            runtime_store.set(
                profile_id,
                runtime_status="starting",
                download_progress=0,
                download_total=100,
                download_bytes=0,
                download_total_bytes=0,
                download_speed=0.0,
                download_eta_seconds=None,
                last_error="",
            )
            job = jobs.enqueue_model("model_download", profile_id, source="web")
        finally:
            runtime_store.close()
        return {"job": job}

    def execute_download(self, profile_id: str) -> dict:
        """worker 端下载本地模型：缺运行库先装依赖，再按全局设置拉取模型。

        页面只暴露一个“下载/启动”入口，依赖安装因此内联在同一次任务里：
        先 `uv sync --extra local-models`，成功后再下载模型并持续写入真实进度。
        """
        ctx = self._ctx()
        profile = self._find_profile(ctx, profile_id)
        if profile.type != "local":
            return {"ok": False, "log": "非本地模型，跳过下载"}
        cache_dir = ctx.registry.storage.cache_dir()
        kind = profile.modality
        download = ctx.registry.embedding.download
        sqlite_path = self._sqlite_path(ctx)
        last_write = [0.0]

        def on_progress(data: dict) -> None:
            """在下载线程中独立打开 SQLite，避免跨线程复用连接。"""
            now = time.monotonic()
            if now - last_write[0] < 0.25 and data["progress"] < 99:
                return
            last_write[0] = now
            progress_store = ModelRuntimeStore(sqlite_path)
            try:
                progress_store.set(
                    profile_id,
                    download_progress=data["progress"],
                    download_total=100,
                    download_bytes=data["bytes"],
                    download_total_bytes=data["total_bytes"],
                    download_speed=data["speed"],
                    download_eta_seconds=data["eta_seconds"],
                )
            finally:
                progress_store.close()

        runtime_store = ModelRuntimeStore(sqlite_path)
        try:
            if not runtime.runtime_available(kind):
                runtime_store.set(profile_id, runtime_status="starting", last_error="正在安装运行库依赖…")
                ok, log = runtime.install_local_models(_project_root())
                if not ok:
                    runtime_store.set(profile_id, runtime_status="unhealthy", last_error=log[:1000])
                    return {"ok": False, "log": f"运行库安装失败：{log[-1500:]}"}
                runtime_store.set(GLOBAL_INSTALL_KEY, install_status="installed", last_error="")
            ok, log = runtime.preload_local_model(
                profile, cache_dir, kind=kind, progress=on_progress, download=download
            )
            if ok:
                runtime_store.set(
                    profile_id,
                    runtime_status="running",
                    download_progress=100,
                    download_total=100,
                    download_speed=0.0,
                    download_eta_seconds=0.0,
                    last_error="",
                )
            else:
                runtime_store.set(profile_id, runtime_status="unhealthy", last_error=log[:1000])
            return {"ok": ok, "log": log}
        finally:
            runtime_store.close()

    def start(self, profile_id: str) -> dict:
        """启动本地模型：下载任务内部会自动补齐运行库依赖，线上模型直接标记运行中。"""
        ctx = self._ctx()
        profile = self._find_profile(ctx, profile_id)
        if profile.type == "local":
            return {"started": True, "download": self.enqueue_download(profile_id)}
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            runtime_store.set(profile_id, runtime_status="running", last_error="")
        finally:
            runtime_store.close()
        return {"started": True}

    def stop(self, profile_id: str) -> dict:
        """停止本地模型（清空 embedder 缓存并标记 stopped）。"""
        ctx = self._ctx()
        self._find_profile(ctx, profile_id)  # 校验存在
        invalidate_embedder_cache()
        runtime_store = ModelRuntimeStore(self._sqlite_path(ctx))
        try:
            runtime_store.set(profile_id, runtime_status="stopped", last_error="")
        finally:
            runtime_store.close()
        return {"stopped": True}

    @staticmethod
    def _find_profile(ctx, profile_id: str) -> EmbeddingProfile:
        for profile in ctx.registry.embedding.profiles:
            if profile.profile_id == profile_id:
                return profile
        raise KeyError(f"未知 profile：{profile_id}")
