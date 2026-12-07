"""服务组装点：注册 MCP 工具与 REST 路由，并提供 serve 入口。"""

from __future__ import annotations

from . import http  # noqa: F401  # 导入即注册 /api 与 Web 页面路由
from .mcp_tools import automation, mcp

__all__ = ["automation", "mcp", "serve"]


def serve(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8787, watch: bool = False) -> None:
    """运行 MCP 服务，并按传输模式管理 AutomationService 生命周期。

    Args:
        transport: stdio、streamable-http 或 sse。
        host: HTTP 监听地址，默认仅回环地址。
        port: HTTP 监听端口。
        watch: stdio 下也启动 watcher 和后台索引；HTTP 模式始终启动。
    """
    managed = watch or transport != "stdio"
    if managed:
        automation.start()
    try:
        if transport == "stdio":
            mcp.run(transport="stdio")
        else:
            mcp.run(transport=transport, host=host, port=port)
    finally:
        if managed:
            automation.stop()
