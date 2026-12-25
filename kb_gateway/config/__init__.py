"""配置层：注册表模型定义与 YAML 加载保存，对外统一从本包导入。"""

from .models import (
    Authority,
    DownloadConfig,
    EmbeddingConfig,
    EmbeddingProfile,
    ImageConfig,
    IndexMode,
    KnowledgeBase,
    MaintenanceConfig,
    PrefixRule,
    Registry,
    SourceType,
    StorageConfig,
)
from .registry import (
    DEFAULT_REGISTRY,
    RegistryContext,
    app_dir,
    default_registry,
    load_raw,
    load_registry,
    registry_file,
    save_raw,
)

__all__ = [
    "Authority",
    "DEFAULT_REGISTRY",
    "DownloadConfig",
    "EmbeddingConfig",
    "EmbeddingProfile",
    "ImageConfig",
    "IndexMode",
    "KnowledgeBase",
    "MaintenanceConfig",
    "PrefixRule",
    "Registry",
    "RegistryContext",
    "SourceType",
    "StorageConfig",
    "app_dir",
    "default_registry",
    "load_raw",
    "load_registry",
    "registry_file",
    "save_raw",
]
