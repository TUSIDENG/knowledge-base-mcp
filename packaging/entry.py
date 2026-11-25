"""PyInstaller 打包入口：复用 CLI 实现，并统一标准流编码。"""

from __future__ import annotations

import sys

from kb_gateway.cli import main


def _force_utf8_streams() -> None:
    """把标准输出与标准错误切换为 UTF-8。

    Windows 控制台默认可能是 GBK，直接输出中文会触发编码错误；
    stdio 模式下的 stdout 又是 JSON-RPC 通道，必须固定为 UTF-8。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


if __name__ == "__main__":
    _force_utf8_streams()
    raise SystemExit(main())
