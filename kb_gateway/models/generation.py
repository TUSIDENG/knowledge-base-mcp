"""模型代次计算：把 profile 标识与维度绑定为确定性代次，用于发现模型切换。

模型或维度变化会产生新的代次；切换后必须全量重建对应向量表，旧代次向量不得继续
服务，避免不同模型或维度混入同一索引导致检索结果不可比。

文本代次与视觉代次相互独立：换文本模型只重建文本表，换视觉模型只重建图片表。
"""

from __future__ import annotations

import hashlib

from ..config import EmbeddingProfile


def profile_generation(profile: EmbeddingProfile) -> str:
    """计算 profile 的确定性代次哈希。

    代次只绑定影响向量空间的字段：profile_id、type、modality、model、revision、dim。
    batch_size、endpoint、密钥等运行时参数变化不改变代次，避免无谓的全量重建。

    Args:
        profile: 文本或视觉向量 profile。

    Returns:
        16 位十六进制代次标识。
    """
    payload = "\0".join(
        [
            profile.profile_id,
            profile.type,
            profile.modality,
            profile.model or "",
            profile.revision or "",
            str(profile.dim),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def text_generation(profile: EmbeddingProfile | None) -> str | None:
    """返回文本向量代次；profile 为空（向量关闭）时返回 None。"""
    return profile_generation(profile) if profile is not None else None


def vision_generation(profile: EmbeddingProfile | None) -> str | None:
    """返回视觉向量代次；未配置视觉 profile 时返回 None。"""
    return profile_generation(profile) if profile is not None else None
