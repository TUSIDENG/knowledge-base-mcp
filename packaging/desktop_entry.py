"""桌面版 PyInstaller 入口：只启动 tkinter 控制台，不处理 MCP 标准流。"""

from __future__ import annotations

from kb_gateway.desktop import main


if __name__ == "__main__":
    raise SystemExit(main())
