"""向量模型运行时：按需安装 local-models、预加载/下载模型、线上连通性探测。

所有机器学习依赖均为函数内延迟导入：基础安装与纯线上模式下，本模块不会触发
torch / sentence-transformers / transformers 的导入，保证启动轻量。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from fnmatch import fnmatch
from pathlib import Path

import httpx

from ..config import DownloadConfig, EmbeddingProfile

LOCAL_INSTALL_TIMEOUT = 1800  # 安装 torch 等大包可能较慢，给 30 分钟
MODEL_DOWNLOAD_TIMEOUT = 1800


def _read_json(path: Path) -> dict:
    """读取模型元数据；缓存损坏时返回空配置，由扫描器保守分类。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


# OCR 仓库包含 torch/paddle/mnn 等多格式权重（ModelScope 上近 3.5GB），
# 只下载运行所需的中文 PP-OCRv4 mobile/infer 子集与字典文件。
OCR_ALLOW_PATTERNS = [
    "*ch_PP-OCRv4_det_mobile.onnx",
    "*ch_PP-OCRv4_det_infer.onnx",
    "*ch_PP-OCRv4_rec_mobile.onnx",
    "*ch_PP-OCRv4_rec_infer.onnx",
    "*cls*mobile.onnx",
    "*cls*infer.onnx",
    "*.txt",
    "*.json",
]

# 两个模型站上 OCR 仓库名不同，按当前下载源选择对应 ID。
OCR_MODEL_BY_SOURCE = {
    "huggingface": "SWHL/RapidOCR",
    "modelscope": "RapidAI/RapidOCR",
}


def _download_patterns(profile: EmbeddingProfile) -> list[str] | None:
    """返回该用途需要下载的文件模式；None 表示下载整个仓库。"""
    return OCR_ALLOW_PATTERNS if profile.modality == "ocr" else None


def _ignore_patterns(profile: EmbeddingProfile) -> list[str]:
    """文本/视觉模型跳过导出格式，避免白拉一份等量或更大的 onnx 权重。"""
    if profile.modality == "ocr":
        return ["*.pth", "*.pdiparams", "*.mnn", "*.bin"]
    return ["onnx/*", "*.onnx", "*.msgpack", "*.h5"]


RECOMMENDED_LOCAL_MODELS = [
    {
        "model": "BAAI/bge-m3",
        "kind": "text",
        "dim": 1024,
        "description": "中文/多语文本向量，支持长文本",
    },
    {
        "model": "OFA-Sys/chinese-clip-vit-base-patch16",
        "kind": "vision",
        "dim": 512,
        "description": "中文 CLIP，支持中文提示词与图片双向检索",
    },
    {
        "model": "RapidAI/RapidOCR",
        "kind": "ocr",
        "dim": 0,
        "description": "中英文 OCR，把架构图/截图中的文字提取进文本检索（随下载源自动切换仓库）",
    },
]


def _detect_kind(snapshot: Path, signature: str) -> str:
    """按目录内权重文件与模型标识判断用途，避免只靠名字子串误判。"""
    if any(token in signature for token in ("ocr", "rapidocr", "paddleocr")):
        return "ocr"
    onnx_names = [path.name.lower() for path in snapshot.rglob("*.onnx")]
    roles = {
        role
        for role in ("det", "cls", "rec")
        for name in onnx_names
        if role in name
    }
    if len(roles) >= 2:
        return "ocr"
    if any(token in signature for token in ("clip", "blip", "siglip", "vision")):
        return "vision"
    return "text"


def local_model_inventory(cache_dir: str | Path, source: str = "huggingface") -> dict:
    """扫描模型缓存，区分文本、视觉与 OCR 模型并合并推荐项。

    本地下载统一落在 ``models--<owner>--<name>/snapshots/<revision>`` 结构下，
    因此 Hugging Face 与 ModelScope 下载的模型都能被同一套扫描逻辑识别。
    只有存在模型权重文件的快照才视为已安装，避免把中断下载的目录当成可配置模型。

    Args:
        cache_dir: ``storage.cache_dir`` 对应的模型缓存根目录。
        source: 当前下载来源，决定 OCR 推荐项使用哪个仓库 ID。

    Returns:
        包含 ``installed`` 已安装模型和 ``recommended`` 推荐模型的字典。
    """
    cache = Path(cache_dir).expanduser()
    installed = []
    model_dirs = sorted(cache.glob("models--*")) if cache.is_dir() else []
    for model_dir in model_dirs:
        snapshots = model_dir / "snapshots"
        if not snapshots.is_dir():
            continue
        candidates = [path for path in snapshots.iterdir() if path.is_dir()]
        weight_patterns = ("*.safetensors", "*.bin", "*.pt", "*.onnx")
        # 下载失败可能留下更新的空快照；只在含权重的快照里选最新一个，避免遮蔽已安装模型。
        complete = [
            path
            for path in candidates
            if any(any(path.rglob(pattern)) for pattern in weight_patterns)
        ]
        if not complete:
            continue
        snapshot = max(complete, key=lambda path: path.stat().st_mtime)
        config = _read_json(snapshot / "config.json")
        model_id = model_dir.name.removeprefix("models--").replace("--", "/")
        model_type = str(config.get("model_type", "")).lower()
        architectures = " ".join(config.get("architectures", [])).lower()
        signature = f"{model_type} {architectures} {model_id.lower()}"
        kind = _detect_kind(snapshot, signature)
        dim = 0 if kind == "ocr" else config.get("hidden_size")
        if kind == "vision":
            dim = config.get("projection_dim") or config.get("text_config", {}).get("projection_dim")
        installed.append(
            {
                "model": model_id,
                "kind": kind,
                "dim": dim,
                "revision": snapshot.name,
                "size_bytes": _cache_size(model_dir),
            }
        )
    installed_ids = {item["model"] for item in installed}
    ocr_model = OCR_MODEL_BY_SOURCE.get(source, OCR_MODEL_BY_SOURCE["huggingface"])
    recommended = []
    for item in RECOMMENDED_LOCAL_MODELS:
        entry = dict(item)
        if entry["kind"] == "ocr":
            entry["model"] = ocr_model
        entry["installed"] = entry["model"] in installed_ids
        recommended.append(entry)
    return {"installed": installed, "recommended": recommended}


def ocr_models_available() -> bool:
    """检测 OCR 依赖（rapidocr_onnxruntime）是否可用。"""
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except ImportError:
        return False
    return True


def runtime_available(kind: str) -> bool:
    """按用途返回对应本地运行库是否就绪。"""
    if kind == "vision":
        return vision_models_available()
    if kind == "ocr":
        return ocr_models_available()
    return local_models_available()


def local_models_available() -> bool:
    """检测 local-models extra 是否已安装（sentence-transformers 可导入）。"""
    try:
        import sentence_transformers  # noqa: F401
    except ImportError:
        return False
    return True


def vision_models_available() -> bool:
    """检测视觉模型依赖（transformers + PIL）是否可用。"""
    try:
        import transformers  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        return False
    return True


def install_local_models(project_root: str | Path) -> tuple[bool, str]:
    """同步安装 local-models extra，阻塞调用，由后台任务驱动。

    Args:
        project_root: 项目根目录，含 pyproject.toml 的 uv 工程。

    Returns:
        (是否成功, 合并后的命令输出日志)。
    """
    root = Path(project_root)
    try:
        proc = subprocess.run(
            ["uv", "sync", "--extra", "local-models"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=LOCAL_INSTALL_TIMEOUT,
        )
    except FileNotFoundError:
        return False, "未找到 uv 命令，请确认 uv 已安装并在 PATH 中"
    except subprocess.TimeoutExpired:
        return False, f"安装超时（>{LOCAL_INSTALL_TIMEOUT}s），请在终端手动执行 uv sync --extra local-models"
    log = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0, log


def _cache_size(cache_dir: Path) -> int:
    if not cache_dir.exists():
        return 0
    total = 0
    for path in cache_dir.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                pass
    return total


class _DownloadTracker:
    """聚合 Hugging Face 并发文件下载进度，输出真实字节、百分比、速度与 ETA。"""

    def __init__(self, callback: Callable[[dict], None]) -> None:
        self._callback = callback
        self._bars: dict[int, tuple[int, int]] = {}
        self._started = time.monotonic()
        self._lock = threading.Lock()

    def update(self, bar) -> None:
        """接收 tqdm 进度条快照；忽略汇总型进度条，避免重复计数。"""
        if "Reconstructing" in str(getattr(bar, "desc", "")):
            return
        with self._lock:
            self._bars[id(bar)] = (int(getattr(bar, "n", 0)), int(getattr(bar, "total", 0) or 0))
            current = sum(value for value, _ in self._bars.values())
            total = sum(total for _, total in self._bars.values())
        elapsed = max(0.001, time.monotonic() - self._started)
        speed = current / elapsed
        progress = min(99, int(current * 100 / total)) if total else 0
        eta = (total - current) / speed if total and speed > 0 else None
        self._callback(
            {
                "progress": progress,
                "bytes": current,
                "total_bytes": total,
                "speed": speed,
                "eta_seconds": eta,
            }
        )


def _emit_progress(
    callback: Callable[[dict], None] | None,
    current: int,
    total: int,
    started: float,
) -> None:
    """把已下载字节换算为百分比、速度与 ETA，百分比在完成前最高 99。"""
    if callback is None:
        return
    elapsed = max(0.001, time.monotonic() - started)
    speed = current / elapsed
    progress = min(99, int(current * 100 / total)) if total else 0
    eta = (total - current) / speed if total and speed > 0 else None
    callback(
        {
            "progress": progress,
            "bytes": current,
            "total_bytes": total,
            "speed": speed,
            "eta_seconds": eta,
        }
    )


@contextmanager
def _download_env(download: DownloadConfig):
    """临时应用镜像地址与代理环境变量，退出时恢复，避免污染进程环境。"""
    settings = download.normalized()
    overrides = {}
    if settings.hf_endpoint:
        overrides["HF_ENDPOINT"] = settings.hf_endpoint
    if settings.proxy:
        overrides["HTTP_PROXY"] = settings.proxy
        overrides["HTTPS_PROXY"] = settings.proxy
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        yield settings
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _hf_download(
    profile: EmbeddingProfile,
    cache: Path,
    progress: Callable[[dict], None] | None,
    endpoint: str | None,
) -> str:
    """从 Hugging Face（或兼容镜像）下载完整快照，并上报文件级真实进度。"""
    from huggingface_hub import snapshot_download

    revision = profile.revision or None
    patterns = _download_patterns(profile)
    ignore = _ignore_patterns(profile)

    if progress is None:
        return snapshot_download(
            profile.model,
            revision=revision,
            cache_dir=str(cache),
            endpoint=endpoint,
            allow_patterns=patterns,
            ignore_patterns=ignore,
        )

    from tqdm import tqdm

    tracker = _DownloadTracker(progress)

    class ProgressTqdm(tqdm):
        """把 Hugging Face 文件级 tqdm 事件转发给统一聚合器。"""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            tracker.update(self)

        def update(self, n=1):
            if self.disable:
                self.n += n
                tracker.update(self)
                return True
            result = super().update(n)
            tracker.update(self)
            return result

        def close(self):
            tracker.update(self)
            super().close()

    return snapshot_download(
        profile.model,
        revision=revision,
        cache_dir=str(cache),
        endpoint=endpoint,
        allow_patterns=patterns,
        ignore_patterns=ignore,
        tqdm_class=ProgressTqdm,
    )


def _modelscope_download(
    profile: EmbeddingProfile,
    cache: Path,
    progress: Callable[[dict], None] | None,
    settings: DownloadConfig,
) -> str:
    """按 ModelScope 公开文件接口逐个下载，落到与 Hugging Face 相同的缓存结构。

    不依赖 modelscope SDK：先取文件清单得到总字节数，再逐文件流式下载，
    因此进度与 Hugging Face 路径一致，都是真实字节。
    """
    base = (settings.modelscope_endpoint or "https://www.modelscope.cn").rstrip("/")
    revision = profile.revision or "master"
    snapshot = cache / f"models--{profile.model.replace('/', '--')}" / "snapshots" / revision
    snapshot.mkdir(parents=True, exist_ok=True)
    client_kwargs = {"timeout": httpx.Timeout(60.0, read=300.0), "follow_redirects": True}
    if settings.proxy:
        client_kwargs["proxy"] = settings.proxy
    started = time.monotonic()
    downloaded = 0
    with httpx.Client(**client_kwargs) as client:
        listing = client.get(
            f"{base}/api/v1/models/{profile.model}/repo/files",
            params={"Revision": revision, "Recursive": "true"},
        )
        listing.raise_for_status()
        files = [
            item
            for item in listing.json().get("Data", {}).get("Files", [])
            if int(item.get("Size") or 0) > 0 and not item.get("Path", "").endswith("/")
        ]
        patterns = _download_patterns(profile)
        ignore = _ignore_patterns(profile)
        if patterns:
            # OCR 仓库含多种格式权重，只保留运行所需的 onnx 子集。
            files = [
                item for item in files if any(fnmatch(item["Path"], pattern) for pattern in patterns)
            ]
        if ignore:
            files = [
                item for item in files if not any(fnmatch(item["Path"], pattern) for pattern in ignore)
            ]
        if not files:
            raise ValueError(f"模型仓库没有匹配的文件：{profile.model}（检查模型 ID 或下载源）")
        total = sum(int(item["Size"]) for item in files)
        _emit_progress(progress, 0, total, started)
        for item in files:
            target = snapshot / item["Path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            with client.stream(
                "GET",
                f"{base}/api/v1/models/{profile.model}/repo",
                params={"Revision": revision, "FilePath": item["Path"]},
            ) as response:
                response.raise_for_status()
                with target.open("wb") as handle:
                    for chunk in response.iter_bytes(1024 * 256):
                        handle.write(chunk)
                        downloaded += len(chunk)
                        _emit_progress(progress, downloaded, total, started)
    return str(snapshot)


def _download_snapshot(
    profile: EmbeddingProfile,
    cache: Path,
    download: DownloadConfig,
    progress: Callable[[dict], None] | None,
) -> str:
    """按全局下载设置选择来源下载模型快照。"""
    with _download_env(download) as settings:
        if settings.source == "modelscope":
            return _modelscope_download(profile, cache, progress, settings)
        return _hf_download(profile, cache, progress, settings.hf_endpoint)


def preload_local_model(
    profile: EmbeddingProfile,
    cache_dir: str | Path,
    kind: str = "text",
    progress: Callable[[dict], None] | None = None,
    download: DownloadConfig | None = None,
) -> tuple[bool, str]:
    """按下载设置拉取并校验本地模型，阻塞调用，由后台任务驱动。

    Args:
        profile: 本地模型 profile（type=local）。
        cache_dir: 模型缓存目录，必须位于 storage.model_cache_path 内。
        kind: text 走 sentence-transformers，vision 走 transformers，ocr 走 RapidOCR。
        progress: 下载进度回调，参数为百分比、字节、速度与 ETA。
        download: 全局下载设置；为空时按默认 HuggingFace 直连。

    Returns:
        (是否成功, 状态描述)。
    """
    cache = Path(cache_dir).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    before = _cache_size(cache)
    started = time.time()
    try:
        snapshot = _download_snapshot(profile, cache, download or DownloadConfig(), progress)
        if kind == "vision":
            from transformers import AutoModel, AutoProcessor

            AutoProcessor.from_pretrained(snapshot, local_files_only=True)
            AutoModel.from_pretrained(snapshot, local_files_only=True)
        elif kind == "ocr":
            import rapidocr_onnxruntime  # noqa: F401 - 仅校验依赖可用
        else:
            from sentence_transformers import SentenceTransformer

            SentenceTransformer(snapshot, cache_folder=str(cache), local_files_only=True)
    except ImportError as exc:
        return False, f"运行库未安装：{exc}（下载本地模型时会自动安装 local-models）"
    except Exception as exc:  # noqa: BLE001 - 下载/加载失败原因多样，统一记录
        return False, f"模型下载或加载失败：{exc}"
    elapsed = int(time.time() - started)
    delta = max(0, _cache_size(cache) - before)
    return True, f"模型 {profile.model} 已就绪（耗时 {elapsed}s，缓存增量 {delta // 1024} KiB）"


def resolve_secret(secret_ref: str | None) -> str:
    """把 secret_ref（env:VAR 或 file:PATH 或 prompt:VAR）解析为实际密钥。

    Args:
        secret_ref: 注册表中的密钥引用。

    Returns:
        实际密钥值；无法解析时返回空串。
    """
    import os

    if not secret_ref:
        return ""
    if secret_ref.startswith("env:"):
        return os.environ.get(secret_ref[4:], "")
    if secret_ref.startswith("file:"):
        path = Path(secret_ref[5:]).expanduser()
        return path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if secret_ref.startswith("prompt:"):
        return ""
    return secret_ref


def test_online_profile(profile: EmbeddingProfile) -> dict:
    """探测线上 embedding 接口连通性，发一个最小请求并校验返回维度。

    Args:
        profile: 线上向量 profile（type=online）。

    Returns:
        dict 含 ok、latency_ms、dim、error。
    """
    if profile.type != "online" or not profile.endpoint or not profile.model:
        return {"ok": False, "latency_ms": 0, "dim": None, "error": "非线上 profile 或缺少 endpoint/model"}
    secret = resolve_secret(profile.secret_ref)
    if not secret:
        return {"ok": False, "latency_ms": 0, "dim": None, "error": f"无法解析密钥引用 {profile.secret_ref}"}
    endpoint = profile.endpoint.rstrip("/")
    url = f"{endpoint}/embeddings"
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    payload = {"input": ["ping"], "model": profile.model}
    started = time.time()
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, headers=headers, json=payload)
        latency_ms = int((time.time() - started) * 1000)
        if resp.status_code != 200:
            return {"ok": False, "latency_ms": latency_ms, "dim": None, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        data = resp.json()
        embeddings = data.get("data") or []
        dim = len(embeddings[0]["embedding"]) if embeddings and "embedding" in embeddings[0] else None
        return {"ok": True, "latency_ms": latency_ms, "dim": dim, "error": None}
    except (httpx.HTTPError, json.JSONDecodeError, KeyError, IndexError) as exc:
        return {"ok": False, "latency_ms": int((time.time() - started) * 1000), "dim": None, "error": str(exc)}
