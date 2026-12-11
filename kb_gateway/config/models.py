"""kb_registry.yaml 的 pydantic 模型定义与字段校验。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SourceType = Literal["external", "embedded"]
IndexMode = Literal["git-object", "filesystem"]
Authority = Literal["contract", "frozen", "note", "draft"]


class EmbeddingProfile(BaseModel):
    profile_id: str
    type: Literal["online", "local", "builtin"] = "online"
    dim: int
    provider: str | None = None
    endpoint: str | None = None
    model: str | None = None
    secret_ref: str | None = None
    revision: str | None = None
    batch_size: int = Field(default=16, ge=1, le=256)

    @model_validator(mode="after")
    def _check_fields(self) -> "EmbeddingProfile":
        if self.type == "online":
            if not self.endpoint or not self.model:
                raise ValueError(f"profile {self.profile_id}: online 类型需要 endpoint 与 model")
            if not self.secret_ref:
                raise ValueError(f"profile {self.profile_id}: online 类型需要 secret_ref（如 env:OPENAI_API_KEY）")
        if self.type == "local" and not self.model:
            raise ValueError(f"profile {self.profile_id}: local 类型需要 model")
        return self


class EmbeddingConfig(BaseModel):
    active_profile: str | None = None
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


class Registry(BaseModel):
    version: int = 1
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    knowledge_bases: list[KnowledgeBase] = Field(default_factory=list)

    def kb(self, kb_id: str) -> KnowledgeBase:
        for kb in self.knowledge_bases:
            if kb.kb_id == kb_id:
                return kb
        known = ", ".join(kb.kb_id for kb in self.knowledge_bases) or "<空>"
        raise KeyError(f"未知 kb_id：{kb_id}（已注册：{known}）")

    def require_storage(self) -> None:
        if not self.storage.lancedb_path or not self.storage.sqlite_path:
            raise ValueError("registry.storage 必须配置 lancedb_path 与 sqlite_path")
