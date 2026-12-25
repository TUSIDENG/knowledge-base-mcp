"""桌面控制台测试：命令构造、健康探测与登录自启。"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from kb_gateway import desktop


def test_command_source_mode_uses_module_entry() -> None:
    """源码模式下通过当前解释器启动 CLI 服务。"""
    controller = desktop.ServiceController(config="config/kb_registry.yaml", port=9123)
    command = controller.command()
    assert command[:4] == [sys.executable, "-m", "kb_gateway.cli", "serve"]
    assert command[command.index("--transport") + 1] == "streamable-http"
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--port") + 1] == "9123"
    assert command[command.index("--config") + 1] == "config/kb_registry.yaml"


def test_command_frozen_uses_sibling_cli(monkeypatch, tmp_path) -> None:
    """冻结版应启动同目录下的命令行可执行文件，避免自我递归。"""
    name = "kb-gateway-desktop.exe" if sys.platform == "win32" else "kb-gateway-desktop"
    exe = tmp_path / name
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    command = desktop.ServiceController(port=9000).command()
    sibling = "kb-gateway.exe" if sys.platform == "win32" else "kb-gateway"
    assert command[0] == str(exe.with_name(sibling))
    assert command[1] == "serve"
    assert "--config" not in command


class _JobsHandler(BaseHTTPRequestHandler):
    """返回最小任务列表，模拟运行中的网关。"""

    def do_GET(self) -> None:  # noqa: N802 - 继承自标准库
        body = json.dumps({"jobs": []}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        """静默测试期间的访问日志。"""


def test_is_running_detects_http_service() -> None:
    """管理接口可访问时应判定服务在运行。"""
    server = HTTPServer(("127.0.0.1", 0), _JobsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert desktop.ServiceController(port=port).is_running() is True
    finally:
        server.shutdown()
        server.server_close()


def test_is_running_false_for_closed_port() -> None:
    """没有服务监听时不应误判为运行中。"""
    server = HTTPServer(("127.0.0.1", 0), _JobsHandler)
    port = server.server_address[1]
    server.server_close()
    assert desktop.ServiceController(port=port).is_running() is False


def test_autostart_command_frozen_uses_executable(monkeypatch) -> None:
    """冻结版自启命令直接复用桌面可执行文件。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "C:/apps/kb-gateway-desktop.exe")
    assert desktop.autostart_command() == ["C:/apps/kb-gateway-desktop.exe", "--autostart"]


def test_default_config_path_honors_env(monkeypatch, tmp_path) -> None:
    """KB_CONFIG 优先于自动推断。"""
    target = tmp_path / "custom.yaml"
    monkeypatch.setenv("KB_CONFIG", str(target))
    assert desktop.default_config_path() == target


def test_default_config_path_falls_back_when_app_dir_readonly(monkeypatch, tmp_path) -> None:
    """程序目录不可写时退回用户目录，避免启动即报权限错误。"""
    from pathlib import Path

    from kb_gateway.config import registry as registry_module

    monkeypatch.delenv("KB_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(desktop, "app_dir", lambda: tmp_path / "app")
    monkeypatch.setattr(registry_module, "DEFAULT_REGISTRY", tmp_path / "app" / "config" / "kb_registry.yaml")
    monkeypatch.setattr(registry_module, "is_writable", lambda path: False)

    expected = tmp_path / "home" / ".kb-gateway" / "config" / "kb_registry.yaml"
    assert desktop.default_config_path() == expected
    assert registry_module.registry_file() == expected


def test_is_writable_rejects_missing_parent_of_protected_dir(tmp_path) -> None:
    """可写探测：普通目录为真，无法创建的位置为假。"""
    from kb_gateway.config.models import is_writable

    assert is_writable(tmp_path / "data") is True
    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    assert is_writable(blocked / "nested") is False


def test_preferred_config_round_trip(monkeypatch, tmp_path) -> None:
    """桌面选择过的注册表路径会被记住。"""
    monkeypatch.setenv("KB_STATE_DIR", str(tmp_path / "state"))
    target = tmp_path / "kb_registry.yaml"
    target.write_text("version: 1\n", encoding="utf-8")

    desktop.save_preferred_config(target)

    assert desktop.load_preferred_config() == target
    assert (tmp_path / "state" / "settings.json").exists()


def test_load_preferred_config_ignores_missing_saved(monkeypatch, tmp_path) -> None:
    """记住的路径被删除后应回退到自动推断，而不是继续使用失效路径。"""
    monkeypatch.setenv("KB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("KB_CONFIG", str(tmp_path / "env.yaml"))
    desktop.save_preferred_config(tmp_path / "gone.yaml")

    assert desktop.load_preferred_config() == tmp_path / "env.yaml"


def test_ensure_registry_creates_missing(tmp_path) -> None:
    """没有注册表时应自动生成模板，再次调用不再重复创建。"""
    target = tmp_path / "kb_registry.yaml"

    path, created = desktop.ensure_registry(target)
    assert created is True
    assert path == target
    assert "version: 1" in target.read_text(encoding="utf-8")

    _same, created_again = desktop.ensure_registry(target)
    assert created_again is False


def test_initialize_registry_creates_template(tmp_path) -> None:
    """生成模板命令可复用，并在已存在时拒绝覆盖。"""
    from kb_gateway.cli import initialize_registry

    target = tmp_path / "kb_registry.yaml"
    result = initialize_registry(str(target))
    assert result["created"] == str(target)
    assert "version: 1" in target.read_text(encoding="utf-8")
    assert "error" in initialize_registry(str(target))


def test_start_failure_reports_exit_code(monkeypatch, tmp_path) -> None:
    """注册表缺失时应快速失败，并把退出码反馈到界面。"""
    monkeypatch.setenv("KB_STATE_DIR", str(tmp_path / "state"))
    controller = desktop.ServiceController(config=str(tmp_path / "missing.yaml"), port=8798)
    with pytest.raises(RuntimeError) as excinfo:
        controller.start()
    assert "退出码" in str(excinfo.value)


@pytest.mark.skipif(sys.platform != "win32", reason="仅验证 Windows 注册表实现")
def test_windows_autostart_round_trip(monkeypatch) -> None:
    """Windows 登录自启的写入、查询与删除走当前用户 Run 键。"""

    class _FakeKey:
        def __init__(self, store: dict[str, str]) -> None:
            self.store = store

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

    class _FakeWinreg:
        HKEY_CURRENT_USER = 0
        KEY_SET_VALUE = 1
        KEY_QUERY_VALUE = 2
        REG_SZ = 3

        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def OpenKey(self, *_args):  # noqa: N802 - 模拟标准库命名
            return _FakeKey(self.values)

        def SetValueEx(self, key, name, _reserved, _kind, value):  # noqa: N802
            key.store[name] = value

        def QueryValueEx(self, key, name):  # noqa: N802
            if name not in key.store:
                raise FileNotFoundError(name)
            return key.store[name], 3

        def DeleteValue(self, key, name):  # noqa: N802
            if name not in key.store:
                raise FileNotFoundError(name)
            del key.store[name]

    fake = _FakeWinreg()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "C:/apps/kb-gateway-desktop.exe")

    assert desktop.is_autostart_enabled() is False
    desktop.enable_autostart()
    assert fake.values[desktop.AUTOSTART_NAME].endswith("--autostart")
    assert desktop.is_autostart_enabled() is True
    desktop.disable_autostart()
    assert desktop.is_autostart_enabled() is False
