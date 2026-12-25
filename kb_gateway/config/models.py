"""kb_registry.yaml 的 pydantic 模型定义与字段校验。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SourceType = Literal["external", "embedded"]
IndexMode = Literal["git-object", "filesystem"]
Authority = Literal["contract", "frozen", "note", "draft"]


class EmbeddingProfile(BaseModel):
    profile_id: str
    type: Literal["online", "local", "builtin"] = "online"
    modality: Literal["text", "vision", "ocr"] = "text"
    dim: int = Field(ge=0)
    provider: str | None = None
    endpoint: str | None = None
    model: str | None = None
    secret_ref: str | None = None
    revision: str | None = None
    batch_size: int = Field(default=16, ge=1, le=256)

    @field_validator("provider", "endpoint", "model", "secret_ref", "revision", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        """把表单提交的空字符串归一化为 None。

        否则 `revision=""` 会被拼成 `/revision` 之类的无效地址，下载直接 404。
        """
        if isinstance(value, str):
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def _check_fields(self) -> "EmbeddingProfile":
        if self.type != "local" and self.modality != "text":
            raise ValueError(f"profile {self.profile_id}: 只有 local 类型支持 vision/ocr 模态")
        if self.modality == "ocr":
            # OCR 只产出文本，不建向量，因此维度固定为 0。
            if self.dim != 0:
                raise ValueError(f"profile {self.profile_id}: ocr 模态不使用向量维度，dim 必须为 0")
        elif self.dim < 1:
            raise ValueError(f"profile {self.profile_id}: 文本/视觉 profile 的 dim 必须大于 0")
        if self.type == "online":
            if not self.endpoint or not self.model:
                raise ValueError(f"profile {self.profile_id}: online 类型需要 endpoint 与 model")
            if not self.secret_ref:
                raise ValueError(f"profile {self.profile_id}: online 类型需要 secret_ref（如 env:OPENAI_API_KEY）")
            if not self.secret_ref.startswith(("env:", "file:", "prompt:")):
                raise ValueError(f"profile {self.profile_id}: secret_ref 必须使用 env:/file:/prompt: 引用，不能保存原始密钥")
        if self.type == "local" and not self.model:
            raise ValueError(f"profile {self.profile_id}: local 类型需要 model")
        if self.type == "local" and self.model:
            normalized = self.model.replace("\\", "/")
            if (
                self.model.startswith(("~", "/", "\\"))
                or Path(self.model).drive
                or any(part == ".." for part in normalized.split("/"))
            ):
                raise ValueError(f"profile {self.profile_id}: local model 必须是模型 ID，不能是自定义路径")
        return self


class ImageConfig(BaseModel):
    """图片入库策略：关闭后不解析图片，仅作为普通文件忽略。"""

    enabled: bool = True
    max_size_mb: int = Field(default=10, ge=1)
    max_edge: int = Field(default=2048, ge=64)
    min_edge: int = Field(default=224, ge=16)
    formats: list[str] = Field(default_factory=lambda: ["png", "jpg", "jpeg", "webp"])

    @field_validator("formats")
    @classmethod
    def _normalize_formats(cls, value: list[str]) -> list[str]:
        normalized = [str(item).lower().lstrip(".") for item in value if str(item).strip()]
        return normalized or ["png", "jpg", "jpeg", "webp"]


class DownloadConfig(BaseModel):
    """本地模型下载设置：来源、镜像地址与代理，全局生效。"""

    source: Literal["huggingface", "modelscope"] = "huggingface"
    hf_endpoint: str | None = None
    modelscope_endpoint: str | None = None
    proxy: str | None = None

    def normalized(self) -> "DownloadConfig":
        """去掉空白并校验代理格式，避免把空串写进注册表。"""

        def clean(value: str | None) -> str | None:
            text = (value or "").strip()
            return text or None

        proxy = clean(self.proxy)
        if proxy and "://" not in proxy:
            proxy = f"http://{proxy}"
        return DownloadConfig(
            source=self.source,
            hf_endpoint=clean(self.hf_endpoint),
            modelscope_endpoint=clean(self.modelscope_endpoint),
            proxy=proxy,
        )


class EmbeddingConfig(BaseModel):
    active_profile: str | None = None
    vision_profile: str | None = None
    ocr_profile: str | None = None
    download: DownloadConfig = Field(default_factory=DownloadConfig)
    image: ImageConfig = Field(default_factory=ImageConfig)
    profiles: list[EmbeddingProfile] = Field(default_factory=list)

    def active(self) -> EmbeddingProfile:
        if not self.profiles:
            raise ValueError("registry 未配置任何 embedding profile")
        if self.active_profile:
            for profile in self.profiles:
                if profile.profile_id == self.active_profile:
                    return profile
            raise ValueError(f"active_profile 不存在：{self.active_profile}")
        return self.profiles[0]

    def vision(self) -> EmbeddingProfile | None:
        """返回视觉向量 profile；未配置时返回 None，图片仅保留 caption 文本向量。"""
        if not self.vision_profile:
            return None
        for profile in self.profiles:
            if profile.profile_id == self.vision_profile:
                return profile
        raise ValueError(f"vision_profile 不存在：{self.vision_profile}")

    def ocr(self) -> EmbeddingProfile | None:
        """返回 OCR profile；未配置时返回 None，图片只保留 alt 文本。"""
        if not self.ocr_profile:
            return None
        for profile in self.profiles:
            if profile.profile_id == self.ocr_profile:
                return profile
        raise ValueError(f"ocr_profile 不存在：{self.ocr_profile}")


def is_writable(path: Path | str) -> bool:
    """探测目录是否可写：按需创建目录并写一个临时文件，不触碰已有内容。

    Windows 下 ``os.access`` 不可靠，因此用真实的创建+写入来判定；临时文件用
    ``tempfile`` 生成唯一名字，多线程并发探测时不会互相占用。程序目录被装到
    Program Files 等受保护位置时，普通用户在此返回 False。

    Args:
        path: 待探测的目录。

    Returns:
        可写返回 True；权限不足或磁盘异常返回 False。
    """
    target = Path(path)
    try:
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=target):
            pass
        return True
    except OSError:
        return False


class StorageConfig(BaseModel):
    lancedb_path: str = ""
    sqlite_path: str = ""
    model_cache_path: str = ""

    def resolve(self, base_dir: Path) -> "StorageConfig":
        def expand(value: str) -> str:
            if not value:
                return ""
            path = Path(os.path.expandvars(value)).expanduser()
            if not path.is_absolute():
                path = base_dir / path
            return str(path.resolve())

        return StorageConfig(
            lancedb_path=expand(self.lancedb_path),
            sqlite_path=expand(self.sqlite_path),
            model_cache_path=expand(self.model_cache_path),
        )

    def cache_dir(self) -> Path:
        """返回本地模型缓存目录；未显式配置时默认与 sqlite 同级的 models 目录。"""
        if self.model_cache_path:
            return Path(self.model_cache_path)
        return Path(self.sqlite_path).parent / "models"


class PrefixRule(BaseModel):
    glob: str
    authority: Authority | None = None
    write: Literal["no", "proposal_only", "allow"] | None = None


class KnowledgeBase(BaseModel):
    kb_id: str
    display_name: str | None = None
    source_type: SourceType
    repo: str
    knowledge_root: str = "."
    index_mode: IndexMode | None = None
    index_ref: str = "main"
    serve_refs: list[str] = Field(default_factory=lambda: ["main"])
    allow_working_ref: bool = False
    default_authority: Authority = "note"
    default_write: Literal["no", "proposal_only", "allow"] = "no"
    vector_enabled: bool = True
    include: list[str] = Field(default_factory=lambda: ["**/*.md"])
    exclude: list[str] = Field(default_factory=list)
    prefix_rules: list[PrefixRule] = Field(default_factory=list)

    @field_validator("kb_id")
    @classmethod
    def _kb_id_pattern(cls, value: str) -> str:
        if not value or any(ch for ch in value if not (ch.isalnum() or ch in "-_")):
            raise ValueError("kb_id 只能包含字母、数字、下划线和连字符")
        return value

    @model_validator(mode="after")
    def _defaults_by_source(self) -> "KnowledgeBase":
        if self.index_mode is None:
            self.index_mode = "git-object" if self.source_type == "embedded" else "filesystem"
        if self.source_type == "embedded" and self.index_mode == "filesystem":
            raise ValueError(f"{self.kb_id}: embedded 知识库必须使用 git-object 索引")
        return self

    def resolve_ref(self, ref: str | None = None) -> str:
        """返回当前唯一可服务的索引 ref，拒绝尚未实现的多 ref 路由。

        当前存储以 ``(kb_id, path)`` 为文档主键，只保存一个权威版本。
        ``serve_refs`` 与 ``allow_working_ref`` 是预留配置，不能绕过此限制。

        Args:
            ref: 调用方请求的 ref；空值表示配置的 ``index_ref``。

        Returns:
            当前知识库的 ``index_ref``。

        Raises:
            ValueError: 请求了 ``working:<task>``、特性分支或其他非主索引 ref。
        """
        selected = ref or self.index_ref
        if selected != self.index_ref:
            raise ValueError(
                f"当前版本仅支持知识库主索引 ref={self.index_ref}；"
                f"ref={selected} 属于暂缓的多分支/并行开发能力"
            )
        return selected


class MaintenanceConfig(BaseModel):
    """向量表维护策略：索引收尾只入队，由后台任务合并小文件并清理旧版本。"""

    optimize: bool = True
    retention_days: int = Field(default=7, ge=0)


class Registry(BaseModel):
    version: int = 1
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    knowledge_bases: list[KnowledgeBase] = Field(default_factory=list)

    def kb(self, kb_id: str) -> KnowledgeBase:
        for kb in self.knowledge_bases:
            if kb.kb_id == kb_id:
                return kb
        known = ", ".join(kb.kb_id for kb in self.knowledge_bases) or "<空>"
        raise KeyError(f"未知 kb_id：{kb_id}（已注册：{known}）")

    def require_storage(self) -> None:
        """校验存储路径已配置且所在目录可写，避免后续写入时才暴露权限问题。

        Raises:
            ValueError: 缺少 ``lancedb_path`` 或 ``sqlite_path``。
            PermissionError: 存储目录无法创建或写入，通常是程序目录只读。
        """
        if not self.storage.lancedb_path or not self.storage.sqlite_path:
            raise ValueError("registry.storage 必须配置 lancedb_path 与 sqlite_path")
        for label in ("lancedb_path", "sqlite_path"):
            parent = Path(getattr(self.storage, label)).parent
            if not is_writable(parent):
                raise PermissionError(
                    f"{label} 所在目录不可写：{parent}；"
                    "程序目录只读时请把注册表或 storage 改到可写路径（见 README）"
                )
