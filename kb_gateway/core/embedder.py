"""向量模型路由：builtin（离线占位）、online（OpenAI 兼容）、local（按需安装）。"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Protocol

import httpx

from ..config import EmbeddingProfile

_WORD_RE = re.compile(r"[A-Za-z0-9_./\-]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


class Embedder(Protocol):
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


def _tokenize(text: str) -> list[str]:
    tokens = [token.lower() for token in _WORD_RE.findall(text)]
    for run in _CJK_RE.findall(text):
        tokens.extend(run)
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


class HashEmbedder:
    """无依赖的确定性特征哈希，仅用于离线冒烟与测试，检索质量有限。"""

    def __init__(self, dim: int):
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dim
            for token in _tokenize(text):
                digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
                value = int.from_bytes(digest, "big")
                index = value % self.dim
                vector[index] += 1.0 if (value >> 63) & 1 else -1.0
            norm = sum(item * item for item in vector) ** 0.5 or 1.0
            vectors.append([item / norm for item in vector])
        return vectors


class OpenAICompatibleEmbedder:
    def __init__(self, profile: EmbeddingProfile, api_key: str):
        self.dim = profile.dim
        self.model = profile.model or ""
        self.endpoint = (profile.endpoint or "").rstrip("/")
        self.batch_size = profile.batch_size
        self._headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        with httpx.Client(timeout=60.0) as client:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start:start + self.batch_size]
                response = client.post(
                    f"{self.endpoint}/embeddings",
                    headers=self._headers,
                    json={"model": self.model, "input": batch},
                )
                if response.status_code >= 400:
                    raise RuntimeError(f"向量接口返回 {response.status_code}：{response.text[:300]}")
                payload = response.json()
                rows = sorted(payload.get("data", []), key=lambda row: row.get("index", 0))
                if len(rows) != len(batch):
                    raise RuntimeError(f"向量条数不匹配：请求 {len(batch)}，返回 {len(rows)}")
                for row in rows:
                    vector = [float(item) for item in row["embedding"]]
                    if len(vector) != self.dim:
                        raise ValueError(
                            f"模型维度不匹配：profile.dim={self.dim}，接口返回 {len(vector)}"
                        )
                    vectors.append(vector)
        return vectors


class LocalEmbedder:
    """本地模型：延迟导入 sentence-transformers，未安装时给出安装提示。"""

    def __init__(self, profile: EmbeddingProfile, cache_dir: str):
        self.dim = profile.dim
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - 依赖可选安装
            if getattr(sys, "frozen", False):
                raise RuntimeError(
                    "二进制版不含本地向量模型依赖：请把 embedding profile 改为 builtin 或 online，"
                    "或改用 wheel 安装版（uv tool install kb-gateway）"
                ) from exc
            raise RuntimeError(
                "本地向量模型需要额外依赖：uv sync --extra local-models（或在 Web 管理面启动本地模型时自动安装）"
            ) from exc
        kwargs = {"cache_folder": cache_dir} if cache_dir else {}
        if profile.revision:
            kwargs["revision"] = profile.revision
        self.batch_size = profile.batch_size
        self._model = SentenceTransformer(profile.model or "", **kwargs)

    def embed(self, texts: list[str]) -> list[list[float]]:
        """按 profile 的 batch_size 分批编码，便于用内存换吞吐。

        Args:
            texts: 待编码文本列表。

        Returns:
            与输入等长的归一化向量列表。

        Raises:
            ValueError: 模型输出维度与 profile.dim 不一致。
        """
        vectors = self._model.encode(texts, normalize_embeddings=True, batch_size=self.batch_size)
        result = [[float(value) for value in vector] for vector in vectors]
        for vector in result:
            if len(vector) != self.dim:
                raise ValueError(f"模型维度不匹配：profile.dim={self.dim}，模型输出 {len(vector)}")
        return result


def _secret(secret_ref: str) -> str:
    if secret_ref.startswith("env:"):
        name = secret_ref[4:]
        value = os.environ.get(name)
        if not value:
            raise RuntimeError(f"环境变量 {name} 未设置（secret_ref={secret_ref}）")
        return value
    if secret_ref.startswith("file:"):
        return Path(secret_ref[5:]).expanduser().read_text(encoding="utf-8").strip()
    return secret_ref


def build_embedder(profile: EmbeddingProfile, model_cache_path: str = "") -> Embedder:
    if profile.type == "builtin":
        return HashEmbedder(profile.dim)
    if profile.type == "online":
        return OpenAICompatibleEmbedder(profile, _secret(profile.secret_ref or ""))
    return LocalEmbedder(profile, model_cache_path)


# ---------------------------------------------------------------------------
# 视觉向量（图片）：CLIP 双塔，文本塔与图像塔共享向量空间
# ---------------------------------------------------------------------------


class VisionEmbedder(Protocol):
    """图片向量编码器协议：图像与文本分别编码到同一向量空间。"""

    dim: int

    def encode_images(self, images: list[bytes]) -> list[list[float]]:
        """把图片二进制列表编码为向量。"""

    def encode_text(self, texts: list[str]) -> list[list[float]]:
        """把文本列表编码为向量（图片检索时对查询文本编码）。"""


class LocalVisionEmbedder:
    """基于 HuggingFace CLIP 类模型的本地视觉编码器，依赖延迟导入。"""

    def __init__(self, profile: EmbeddingProfile, cache_dir: str | Path) -> None:
        from transformers import AutoModel, AutoProcessor

        kwargs = {"cache_dir": str(cache_dir)}
        if profile.revision:
            kwargs["revision"] = profile.revision
        self._processor = AutoProcessor.from_pretrained(profile.model, **kwargs)
        self._model = AutoModel.from_pretrained(profile.model, **kwargs)
        self._model.eval()
        self.dim = profile.dim
        self.batch_size = profile.batch_size

    def _to_vectors(self, features) -> list[list[float]]:
        """转换模型输出并校验维度，避免错误配置写入图片表。"""
        vectors = [[float(value) for value in vector] for vector in features.cpu().numpy().tolist()]
        for vector in vectors:
            if len(vector) != self.dim:
                raise ValueError(f"视觉模型维度不匹配：profile.dim={self.dim}，模型输出 {len(vector)}")
        return vectors

    def encode_images(self, images: list[bytes]) -> list[list[float]]:
        """按 batch_size 分批编码图片，避免一次性解码过多图片撑爆内存。

        Args:
            images: 图片二进制列表。

        Returns:
            与输入等长的图片向量列表。
        """
        import io

        import torch
        from PIL import Image

        vectors: list[list[float]] = []
        for start in range(0, len(images), self.batch_size):
            batch = images[start:start + self.batch_size]
            loaded = [Image.open(io.BytesIO(data)).convert("RGB") for data in batch]
            inputs = self._processor(images=loaded, return_tensors="pt")
            with torch.no_grad():
                features = self._model.get_image_features(**inputs)
            vectors.extend(self._to_vectors(features))
        return vectors

    def encode_text(self, texts: list[str]) -> list[list[float]]:
        """按 batch_size 分批编码查询文本，与图片塔共享同一向量空间。

        Args:
            texts: 待编码文本列表。

        Returns:
            与输入等长的文本向量列表。
        """
        import torch

        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start:start + self.batch_size]
            inputs = self._processor(text=batch, return_tensors="pt", padding=True, truncation=True)
            with torch.no_grad():
                features = self._model.get_text_features(**inputs)
            vectors.extend(self._to_vectors(features))
        return vectors


def build_vision_embedder(
    profile: EmbeddingProfile | None, cache_dir: str | Path
) -> VisionEmbedder | None:
    """构造视觉向量编码器；未配置视觉 profile 或类型不支持时返回 None。

    Args:
        profile: vision_profile 指向的 profile；None 表示未启用图片向量。
        cache_dir: 模型缓存目录。

    Returns:
        视觉编码器；本地依赖缺失时抛出 ImportError，由调用方降级为仅 caption。
    """
    if profile is None or profile.type != "local":
        return None
    return LocalVisionEmbedder(profile, cache_dir)
