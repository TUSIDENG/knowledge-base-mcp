"""图片文字提取（OCR）：把架构图、ER 图、截图里的文字变成可检索文本。

RapidOCR 属于可选依赖，全部延迟导入；未安装或模型不可用时返回 None，
由索引链路降级为只使用 alt/caption，不影响其他模态。
"""

from __future__ import annotations

import io
from pathlib import Path

from ..config import EmbeddingProfile

_READERS: dict[tuple[str, str], object] = {}


def _locate_models(snapshot: Path) -> dict[str, str]:
    """在模型目录中定位检测/方向分类/识别三个 onnx 权重。

    Args:
        snapshot: 已下载的模型快照目录。

    Returns:
        可直接传给 RapidOCR 的关键字参数；缺失的用途不出现。
    """
    roles = {"det": "det_model_path", "cls": "cls_model_path", "rec": "rec_model_path"}
    found: dict[str, str] = {}
    for path in sorted(snapshot.rglob("*.onnx")):
        name = path.name.lower()
        for role, keyword in roles.items():
            if role in name and keyword not in found:
                found[keyword] = str(path)
    return found


def build_ocr_reader(profile: EmbeddingProfile, cache_dir: str | Path):
    """构造并缓存 OCR 读取器；依赖或模型缺失时抛出异常由调用方降级。

    Args:
        profile: ocr_profile 指向的本地 profile。
        cache_dir: 模型缓存目录。

    Returns:
        可调用对象：接收图片字节，返回识别文本。
    """
    cache = Path(cache_dir).expanduser()
    snapshot = cache / f"models--{profile.model.replace('/', '--')}" / "snapshots" / (
        profile.revision or "master"
    )
    if not snapshot.is_dir():
        candidates = sorted((cache / f"models--{profile.model.replace('/', '--')}" / "snapshots").glob("*"))
        if not candidates:
            raise FileNotFoundError(f"OCR 模型未下载：{profile.model}")
        snapshot = candidates[-1]
    key = (str(snapshot), str(snapshot.stat().st_mtime))
    reader = _READERS.get(key)
    if reader is not None:
        return reader

    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR(**_locate_models(snapshot))

    def recognize(data: bytes) -> str:
        """识别单张图片中的文字，按行返回，失败时返回空串。"""
        from PIL import Image
        import numpy as np

        image = np.array(Image.open(io.BytesIO(data)).convert("RGB"))
        result, _ = engine(image)
        if not result:
            return ""
        return "\n".join(str(line[1]).strip() for line in result if len(line) > 1).strip()

    _READERS[key] = recognize
    return recognize


def ocr_signature(profile: EmbeddingProfile | None) -> str:
    """返回 OCR 配置签名，用于发现 OCR 变更并触发图片文本重建。"""
    if profile is None:
        return ""
    return f"{profile.profile_id}:{profile.model}:{profile.revision or ''}"
