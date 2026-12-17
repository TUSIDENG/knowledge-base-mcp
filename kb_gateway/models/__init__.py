"""向量模型管理：代次计算、运行时安装与下载、模型管理器。

本包所有机器学习依赖（torch / sentence-transformers / transformers）均为延迟导入，
基础安装与纯线上模式不会在服务启动时加载这些库。
"""

from .generation import text_generation, vision_generation

__all__ = ["text_generation", "vision_generation"]
