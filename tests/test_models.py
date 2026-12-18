"""P5 模型配置、代次切换、运行时任务与 Web API 测试。"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from kb_gateway.api import mcp
from kb_gateway.config import DownloadConfig, EmbeddingProfile, load_registry
from kb_gateway.models import runtime
from kb_gateway.models.manager import ModelManager
from kb_gateway.models.store import GLOBAL_INSTALL_KEY, ModelRuntimeStore
from kb_gateway.services.automation import AutomationService
from kb_gateway.services.indexing import index_kb
from kb_gateway.services.search import search
from kb_gateway.storage.jobs import AutomationStore


@pytest.fixture
def model_context(tmp_path, monkeypatch):
    repo = tmp_path / "repo" / "knowledge"
    repo.mkdir(parents=True)
    (repo / "index.md").write_text("# 模型切换\n\n订单同步契约。\n", encoding="utf-8")
    config = tmp_path / "cfg" / "kb_registry.yaml"
    config.parent.mkdir()
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "embedding": {
                    "active_profile": "hash-a",
                    "profiles": [
                        {"profile_id": "hash-a", "type": "builtin", "dim": 16},
                        {"profile_id": "hash-b", "type": "builtin", "dim": 32},
                        {"profile_id": "local-a", "type": "local", "model": "fake/text", "dim": 16},
                    ],
                },
                "storage": {
                    "lancedb_path": "../data/lance",
                    "sqlite_path": "../data/meta.db",
                    "model_cache_path": "../data/models",
                },
                "knowledge_bases": [
                    {
                        "kb_id": "demo",
                        "source_type": "external",
                        "repo": "../repo",
                        "knowledge_root": "knowledge",
                        "index_mode": "filesystem",
                        "vector_enabled": True,
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    return load_registry(), config


def test_profile_crud_and_runtime_jobs(model_context, monkeypatch) -> None:
    ctx, config = model_context
    manager = ModelManager(config)
    created = manager.upsert_profile(
        {
            "profile_id": "online-a",
            "type": "online",
            "endpoint": "https://example.invalid/v1",
            "model": "text-embedding-test",
            "secret_ref": "env:P5_TEST_KEY",
            "dim": 1536,
        }
    )
    assert created["secret_configured"] is False
    monkeypatch.setenv("P5_TEST_KEY", "not-persisted")
    assert manager.get_profile("online-a")["secret_configured"] is True
    assert "not-persisted" not in config.read_text(encoding="utf-8")

    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.test_online_profile",
        lambda _profile: {"ok": True, "latency_ms": 3, "dim": 1536, "error": None},
    )
    assert manager.test("online-a")["ok"] is True
    with pytest.raises(ValueError, match="不能删除当前文本活动"):
        manager.delete_profile("hash-a")
    manager.delete_profile("online-a")
    assert all(item["profile_id"] != "online-a" for item in manager.list_profiles()["profiles"])

    monkeypatch.setattr("kb_gateway.models.manager.runtime.local_models_available", lambda: False)
    queued = manager.enqueue_install()
    assert queued["job"]["job_type"] == "runtime_install"
    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.install_local_models", lambda _root: (True, "installed")
    )
    assert manager.execute_install()["ok"] is True
    store = ModelRuntimeStore(ctx.registry.storage.sqlite_path)
    try:
        assert store.get(GLOBAL_INSTALL_KEY)["install_status"] == "installed"
    finally:
        store.close()

    download = manager.enqueue_download("local-a")
    assert download["job"]["job_type"] == "model_download"
    monkeypatch.setattr("kb_gateway.models.manager.runtime.runtime_available", lambda _kind: True)
    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.preload_local_model",
        lambda _profile, _cache, kind="text", progress=None, download=None: (True, kind),
    )
    assert manager.execute_download("local-a")["ok"] is True
    assert manager.stop("local-a")["stopped"] is True


def test_text_model_switch_degrades_until_full_rebuild(model_context) -> None:
    ctx, config = model_context
    index_kb(ctx, ctx.kb("demo"), full=True)
    manager = ModelManager(config)
    switched = manager.activate("hash-b", "text")
    assert switched["queued_rebuild"] == ["demo"]
    jobs = AutomationStore(ctx.registry.storage.sqlite_path).list_jobs()
    assert jobs[0]["full"] is True and jobs[0]["source"] == "model_switch"

    changed = load_registry(config)
    degraded = search(changed, "demo", "订单", mode="vector")
    assert degraded["degraded_reason"] == "model_generation_changed"
    with pytest.raises(RuntimeError, match="reindex --full"):
        index_kb(changed, changed.kb("demo"))
    index_kb(changed, changed.kb("demo"), full=True)
    assert search(changed, "demo", "订单", mode="vector")["degraded_reason"] is None


def test_model_worker_dispatch(model_context, monkeypatch) -> None:
    _ctx, config = model_context
    store = AutomationStore(ModelManager(config)._sqlite_path(load_registry(config)))
    job = store.enqueue_model("runtime_install", "")
    service = AutomationService(config_path=config, watch=False)
    running = store.claim_next(service._owner)
    monkeypatch.setattr(ModelManager, "execute_install", lambda _self: {"ok": True, "log": "ok"})
    service._execute(running)
    assert store.get_job(job["job_id"])["status"] == "succeeded"


def test_job_scope_separates_model_and_index_tasks(model_context) -> None:
    """模型任务与索引任务靠派生 scope 区分，并可按作用域过滤。"""
    ctx, _config = model_context
    store = AutomationStore(ctx.registry.storage.sqlite_path)
    store.enqueue("demo", "main", source="manual")
    store.enqueue_model("model_download", "local-a")

    knowledge = store.list_jobs(scope="knowledge")
    model = store.list_jobs(scope="model")

    assert [job["scope"] for job in knowledge] == ["knowledge"]
    assert [job["scope"] for job in model] == ["model"]
    assert model[0]["kb_id"] == "" and model[0]["ref"] == "local-a"
    assert len(store.list_jobs()) == 2
    with pytest.raises(ValueError):
        store.list_jobs(scope="other")


def test_start_local_model_auto_installs_dependencies(model_context, monkeypatch) -> None:
    """启动本地模型只入队一个下载任务，依赖安装内联在这个任务里。"""
    _ctx, config = model_context
    manager = ModelManager(config)
    monkeypatch.setattr("kb_gateway.models.manager.runtime.local_models_available", lambda: False)
    with pytest.raises(ValueError, match="不能是自定义路径"):
        manager.upsert_profile(
            {"profile_id": "unsafe", "type": "local", "model": "../outside", "dim": 16}
        )

    started = manager.start("local-a")
    assert started["started"] is True
    assert started["download"]["job"]["job_type"] == "model_download"
    store = AutomationStore(manager._sqlite_path(load_registry(config)))
    active_types = {job["job_type"] for job in store.list_jobs() if job["status"] == "queued"}
    assert active_types == {"model_download"}

    calls = []
    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.runtime_available", lambda kind: False
    )
    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.install_local_models",
        lambda _root: calls.append("install") or (True, "installed"),
    )
    monkeypatch.setattr(
        "kb_gateway.models.manager.runtime.preload_local_model",
        lambda _profile, _cache, kind="text", progress=None, download=None: calls.append(kind) or (True, "ok"),
    )
    assert manager.execute_download("local-a")["ok"] is True
    assert calls == ["install", "text"]


def test_model_web_api_and_page(tmp_path, monkeypatch) -> None:
    config = tmp_path / "kb_registry.yaml"
    config.write_text(
        f"version: 1\nstorage:\n  sqlite_path: {(tmp_path / 'meta.db').as_posix()}\n"
        "embedding:\n  profiles:\n    - profile_id: hash\n      type: builtin\n      dim: 16\nknowledge_bases: []\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("KB_CONFIG", str(config))
    monkeypatch.setattr("kb_gateway.models.manager.runtime.local_models_available", lambda: True)
    client = TestClient(mcp.streamable_http_app())
    try:
        page = client.get("/models")
        assert page.status_code == 200
        assert "模型配置" in page.text
        assert page.text.count('id="model-table"') == 1
        assert 'id="model-dialog"' in page.text
        assert 'id="local-model-select"' in page.text
        assert 'id="model-settings-form"' in page.text
        assert "本地运行库" not in page.text
        created = client.post(
            "/api/models",
            json={"profile_id": "local-web", "type": "local", "model": "fake/local", "dim": 32},
        )
        assert created.status_code == 201
        cache = load_registry(config).registry.storage.cache_dir()
        snapshot = cache / "models--fake--local" / "snapshots" / "rev1"
        snapshot.mkdir(parents=True)
        (snapshot / "model.safetensors").write_bytes(b"weights")
        opened = []
        monkeypatch.setattr("kb_gateway.models.manager._open_directory", opened.append)
        opened_response = client.post(
            "/api/models/open-folder", json={"model": "fake/local", "revision": "rev1"}
        )
        assert opened_response.status_code == 200
        assert opened_response.json()["opened"] is True
        assert opened == [Path(opened_response.json()["path"])]
        assert client.post("/api/models/open-folder", json={"model": "none/none"}).status_code == 404
        listed = client.get("/api/models")
        assert listed.status_code == 200
        assert any(item["profile_id"] == "local-web" for item in listed.json()["profiles"])
        inventory = client.get("/api/models/inventory")
        assert inventory.status_code == 200
        assert {item["kind"] for item in inventory.json()["recommended"]} == {"text", "vision", "ocr"}
        listed_payload = listed.json()
        assert "vision_available" in listed_payload and "ocr_available" in listed_payload
        saved_settings = client.post(
            "/api/models/settings",
            json={"source": "modelscope", "proxy": "127.0.0.1:1080"},
        )
        assert saved_settings.status_code == 200
        assert saved_settings.json()["proxy"] == "http://127.0.0.1:1080"
        assert client.get("/api/models/settings").json()["source"] == "modelscope"
        assert "下载设置" in client.get("/models").text
        partial = client.get("/partials/models").text
        assert "本地运行库" not in partial
        assert client.get("/partials/models").status_code == 200
        assert "local-web" in client.get("/partials/models").text
        assert 'data-model-edit="local-web"' in client.get("/partials/models").text
        assert 'data-model-open' in client.get("/partials/models").text
        updated = client.patch("/api/models/local-web", json={"dim": 40})
        assert updated.status_code == 200 and updated.json()["dim"] == 40
        activated = client.post("/api/models/local-web/activate", json={"kind": "text"})
        assert activated.status_code == 200
        assert load_registry(config).registry.embedding.active_profile == "local-web"
        assert client.post("/api/models/install").json()["already_installed"] is True
        assert client.delete("/api/models/hash").status_code == 200
    finally:
        client.close()


def test_snapshot_download_reports_real_file_progress(tmp_path, monkeypatch) -> None:
    """模拟 HF 文件进度条，验证聚合结果来自实际字节数而非固定占位数。

    测试注入假模块，因此不要求安装 local-models extra 也能在基础环境运行。
    """
    events = []

    def fake_snapshot(
        repo_id, *, revision=None, cache_dir=None, tqdm_class=None, endpoint=None, allow_patterns=None, ignore_patterns=None
    ):
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        bar = tqdm_class(total=100, disable=True)
        bar.update(40)
        bar.update(60)
        bar.close()
        return str(snapshot)

    class FakeTqdm:
        """最小 tqdm 替身，禁用输出但保留计数语义。"""

        def __init__(self, *args, total=None, disable=False, **kwargs):
            self.n = 0
            self.total = total
            self.disable = disable

        def update(self, n=1):
            if not self.disable:
                self.n += n
            return True

        def close(self):
            return None

    class FakeSentenceTransformer:
        """记录本地加载调用，避免测试下载真实模型。"""

        def __init__(self, path, **kwargs):
            assert path == str(tmp_path / "snapshot")
            assert kwargs["local_files_only"] is True

    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = fake_snapshot
    tqdm_module = types.ModuleType("tqdm")
    tqdm_module.tqdm = FakeTqdm
    sentence_module = types.ModuleType("sentence_transformers")
    sentence_module.SentenceTransformer = FakeSentenceTransformer
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "tqdm", tqdm_module)
    monkeypatch.setitem(sys.modules, "sentence_transformers", sentence_module)

    profile = EmbeddingProfile(profile_id="local", type="local", model="fake/text", dim=16)
    ok, _log = runtime.preload_local_model(profile, tmp_path, progress=events.append)
    assert ok is True
    assert 40 in [event["progress"] for event in events]
    assert events[-1]["bytes"] == 100
    assert events[-1]["total_bytes"] == 100
    assert events[-1]["progress"] == 99  # 模型加载完成后才由 manager 写入 100%


def test_download_progress_is_persisted_and_inventory_distinguishes_modalities(model_context, monkeypatch) -> None:
    """验证中间下载百分比落库，以及文本/视觉缓存模型可被配置页发现。"""
    ctx, config = model_context
    manager = ModelManager(config)
    observed = {}

    def fake_preload(_profile, _cache, kind="text", progress=None, download=None):
        progress(
            {
                "progress": 42,
                "bytes": 420,
                "total_bytes": 1000,
                "speed": 84.0,
                "eta_seconds": 6.9,
            }
        )
        store = ModelRuntimeStore(ctx.registry.storage.sqlite_path)
        try:
            observed.update(store.get("local-a"))
        finally:
            store.close()
        return True, kind

    monkeypatch.setattr(runtime, "preload_local_model", fake_preload)
    monkeypatch.setattr(runtime, "runtime_available", lambda _kind: True)
    assert manager.execute_download("local-a")["ok"] is True
    assert observed["download_progress"] == 42
    assert observed["download_bytes"] == 420
    store = ModelRuntimeStore(ctx.registry.storage.sqlite_path)
    try:
        completed = store.get("local-a")
    finally:
        store.close()
    assert completed["download_progress"] == 100
    assert completed["download_total_bytes"] == 1000

    cache = ctx.registry.storage.cache_dir()
    text_snapshot = cache / "models--BAAI--bge-m3" / "snapshots" / "abc123"
    vision_snapshot = cache / "models--OFA-Sys--chinese-clip-vit-base-patch16" / "snapshots" / "def456"
    text_snapshot.mkdir(parents=True)
    vision_snapshot.mkdir(parents=True)
    (text_snapshot / "config.json").write_text('{"model_type":"xlm-roberta","hidden_size":1024}', encoding="utf-8")
    (vision_snapshot / "config.json").write_text('{"model_type":"chinese_clip","projection_dim":512}', encoding="utf-8")
    (text_snapshot / "model.safetensors").write_bytes(b"text")
    (vision_snapshot / "pytorch_model.bin").write_bytes(b"vision")
    # 模拟失败下载留下的较新空快照，不能遮蔽已有完整版本。
    empty_snapshot = text_snapshot.parent / "empty-newer"
    empty_snapshot.mkdir()
    newer = text_snapshot.stat().st_mtime + 10
    os.utime(empty_snapshot, (newer, newer))
    inventory = runtime.local_model_inventory(cache)
    installed = {item["model"]: item for item in inventory["installed"]}
    assert installed["BAAI/bge-m3"]["kind"] == "text"
    assert installed["BAAI/bge-m3"]["dim"] == 1024
    assert installed["BAAI/bge-m3"]["revision"] == "abc123"
    assert installed["OFA-Sys/chinese-clip-vit-base-patch16"]["kind"] == "vision"
    assert installed["OFA-Sys/chinese-clip-vit-base-patch16"]["dim"] == 512

    opened = []
    monkeypatch.setattr("kb_gateway.models.manager._open_directory", opened.append)
    result = manager.open_installed_model("BAAI/bge-m3")
    assert result["opened"] is True and result["path"].endswith("abc123")
    assert opened == [Path(result["path"])]
    with pytest.raises(FileNotFoundError, match="尚未下载"):
        manager.open_installed_model("missing/model")


def test_vision_profile_requires_matching_modality(model_context) -> None:
    """视觉模型只能切入 vision_profile，避免文本与图片向量空间混用。"""
    _ctx, config = model_context
    manager = ModelManager(config)
    manager.upsert_profile(
        {
            "profile_id": "local-vision",
            "type": "local",
            "modality": "vision",
            "model": "fake/clip",
            "dim": 512,
        }
    )
    with pytest.raises(ValueError, match="不能切换为 text"):
        manager.activate("local-vision", "text")
    assert manager.activate("local-vision", "vision")["previous"] is None
    assert load_registry(config).registry.embedding.vision_profile == "local-vision"


def test_download_settings_roundtrip(model_context) -> None:
    """下载来源、镜像与代理写入注册表，代理缺协议时自动补全。"""
    _ctx, config = model_context
    manager = ModelManager(config)
    assert manager.download_settings()["source"] == "huggingface"

    saved = manager.save_download_settings(
        {
            "source": "modelscope",
            "hf_endpoint": "https://hf-mirror.com",
            "proxy": "127.0.0.1:7890",
        }
    )
    assert saved["source"] == "modelscope"
    assert saved["proxy"] == "http://127.0.0.1:7890"
    reloaded = load_registry(config).registry.embedding.download
    assert reloaded.source == "modelscope"
    assert reloaded.hf_endpoint == "https://hf-mirror.com"
    with pytest.raises(ValueError):
        manager.save_download_settings({"source": "unknown"})


def test_ocr_recommendation_and_profile_rules(model_context) -> None:
    """OCR 作为第三类本地模型出现在清单中，且不参与向量维度。"""
    ctx, config = model_context
    manager = ModelManager(config)
    recommended = manager.list_profiles()["local_models"]["recommended"]
    assert {item["kind"] for item in recommended} == {"text", "vision", "ocr"}
    ocr_item = next(item for item in recommended if item["kind"] == "ocr")
    assert ocr_item["dim"] == 0

    with pytest.raises(ValueError, match="dim 必须为 0"):
        manager.upsert_profile(
            {"profile_id": "bad-ocr", "type": "local", "modality": "ocr", "model": "x/y", "dim": 512}
        )
    created = manager.upsert_profile(
        {"profile_id": "local-ocr", "type": "local", "modality": "ocr", "model": "RapidAI/RapidOCR", "dim": 0}
    )
    assert created["modality"] == "ocr"
    with pytest.raises(ValueError, match="不能切换为 text"):
        manager.activate("local-ocr", "text")

    index_kb(ctx, ctx.kb("demo"), full=True)
    switched = manager.activate("local-ocr", "ocr")
    assert switched["queued_rebuild"] == ["demo"]
    jobs = AutomationStore(ctx.registry.storage.sqlite_path).list_jobs()
    assert jobs[0]["source"] == "ocr_switch" and jobs[0]["full"] is True


def test_modelscope_download_streams_files_and_reports_progress(tmp_path, monkeypatch) -> None:
    """ModelScope 路径按文件清单流式下载，并上报真实字节进度。"""
    events = []

    class FakeResponse:
        def __init__(self, payload=None, chunks=None):
            self._payload = payload
            self._chunks = chunks or []

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

        def iter_bytes(self, size):
            yield from self._chunks

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            assert url.endswith("/repo/files")
            return FakeResponse(
                {
                    "Data": {
                        "Files": [
                            {"Path": "onnx/PP-OCRv4/det/ch_PP-OCRv4_det_mobile.onnx", "Size": 4},
                            {"Path": "torch/PP-OCRv4/det/ch_PP-OCRv4_det_server.pth", "Size": 99},
                            {"Path": "ppocr_keys_v1.txt", "Size": 2},
                        ]
                    }
                }
            )

        def stream(self, method, url, params=None):
            assert url.endswith("/repo")
            size = 4 if params["FilePath"].endswith(".onnx") else 2
            return FakeResponse(chunks=[b"x" * size])

    monkeypatch.setattr(runtime.httpx, "Client", FakeClient)
    profile = EmbeddingProfile(
        profile_id="ocr", type="local", modality="ocr", model="RapidAI/RapidOCR", dim=0, revision="master"
    )
    settings = DownloadConfig(source="modelscope", proxy="http://127.0.0.1:7890")
    snapshot = runtime._modelscope_download(profile, tmp_path, events.append, settings)
    root = tmp_path / "models--RapidAI--RapidOCR" / "snapshots" / "master"
    assert (root / "ppocr_keys_v1.txt").is_file()
    assert (root / "onnx" / "PP-OCRv4" / "det" / "ch_PP-OCRv4_det_mobile.onnx").is_file()
    # 只下载运行所需的 onnx 子集，torch 权重不落地。
    assert not (root / "torch").exists()
    assert events[0]["total_bytes"] == 6
    assert events[-1]["bytes"] == 6
    assert snapshot.endswith("master")


def test_ocr_text_enters_image_chunks() -> None:
    """OCR 文本进入图片分块，未配置 OCR 时保持原样。"""
    from kb_gateway.core.chunker import Chunk
    from kb_gateway.services.indexing import _chunks_for, _caption_with_ocr, SourceDoc

    doc = SourceDoc(
        path="knowledge/arch.md",
        abs_path="x",
        text="# 架构\n\n![部署图](assets/arch.png)\n",
        content_hash="h",
        git_ref="master",
    )
    plain = _chunks_for(doc, True)
    assert plain[-1].kind == "image" and "OCR" not in plain[-1].content
    with_ocr = _chunks_for(doc, True, {"knowledge/assets/arch.png": "订单服务 -> 支付服务"})
    assert "OCR：订单服务 -> 支付服务" in with_ocr[-1].content
    assert _caption_with_ocr("部署图", "订单服务") == "部署图 订单服务"
    assert _caption_with_ocr("部署图", None) == "部署图"
    assert len(plain) == len(with_ocr)
    assert all(isinstance(chunk, Chunk) for chunk in plain)
