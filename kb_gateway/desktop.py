"""桌面控制台：图形化启停 MCP/Web 服务，并支持登录自启与 Git hooks 安装。

桌面窗口本身只做控制与状态展示；真正的检索与索引仍由 ``kb-gateway serve``
子进程承担。窗口关闭不会停止后台服务，符合“服务常驻”的使用习惯。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable
from urllib.parse import quote

APP_NAME = "KB Gateway 控制台"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
AUTOSTART_NAME = "KBGatewayDesktop"


def state_dir() -> Path:
    """返回桌面控制台的本地状态目录，可用 ``KB_STATE_DIR`` 覆盖。

    Returns:
        用于保存 PID、日志与临时状态的目录路径。
    """
    root = os.environ.get("KB_STATE_DIR")
    return Path(root).expanduser() if root else Path.home() / ".kb-gateway" / "desktop"


def default_config_path() -> Path:
    """推断注册表路径：``KB_CONFIG`` → 用户目录 → 程序旁边的 config 目录。

    Returns:
        最可能存在的注册表路径；都不存在时返回用户目录下的默认位置。
    """
    env = os.environ.get("KB_CONFIG")
    if env:
        return Path(env).expanduser()
    home_config = Path.home() / ".kb-gateway" / "kb_registry.yaml"
    if home_config.exists():
        return home_config
    candidates = [Path.cwd() / "config" / "kb_registry.yaml"]
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "config" / "kb_registry.yaml")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return home_config


def _settings_path() -> Path:
    """返回桌面控制台的偏好设置文件路径。"""
    return state_dir() / "settings.json"


def load_preferred_config() -> Path:
    """读取上次选用的注册表路径，不存在或未保存过则回退到自动推断。

    Returns:
        注册表路径。
    """
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
        saved = str(data.get("config") or "").strip()
        if saved:
            path = Path(saved).expanduser()
            if path.exists():
                return path
    except (OSError, json.JSONDecodeError):
        pass
    return default_config_path()


def ensure_registry(path: Path) -> tuple[Path, bool]:
    """确保注册表存在；缺失时在用户目录生成模板。

    Args:
        path: 期望使用的注册表路径。

    Returns:
        ``(实际路径, 是否新建)``；写入失败时抛出 OSError。
    """
    if path.exists():
        return path, False
    from .cli import initialize_registry

    result = initialize_registry(str(path), force=False)
    if "created" not in result:
        raise OSError(str(result.get("error") or f"无法创建注册表：{path}"))
    return path, True


def save_preferred_config(path: Path) -> None:
    """记住用户选用的注册表路径。

    Args:
        path: 注册表路径。

    Raises:
        OSError: 状态目录不可写。
    """
    state_dir().mkdir(parents=True, exist_ok=True)
    _settings_path().write_text(
        json.dumps({"config": str(path)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )



def _get_json(url: str, timeout: float = 1.0) -> dict[str, Any] | None:
    """读取 JSON 接口，网络或解析失败时返回 None。

    Args:
        url: 完整的 HTTP 地址。
        timeout: 单次请求超时秒数，避免界面长时间卡住。

    Returns:
        解析后的 JSON 对象；不可达或格式不符时为 None。
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


class ServiceController:
    """管理 kb-gateway 后台进程的启动、停止与健康检查。"""

    def __init__(self, config: str | None = None, port: int = DEFAULT_PORT) -> None:
        self.config = config
        self.port = port
        self._process: subprocess.Popen | None = None
        self._pid_file = state_dir() / "service.pid"
        self._log_file = state_dir() / "logs" / "service.log"

    @property
    def base_url(self) -> str:
        """返回服务的 HTTP 根地址。"""
        return f"http://{DEFAULT_HOST}:{self.port}"

    def command(self) -> list[str]:
        """构造启动后台服务的命令，兼容源码运行与 PyInstaller 冻结版。

        Returns:
            可直接交给 ``subprocess.Popen`` 的参数列表。
        """
        if getattr(sys, "frozen", False):
            sibling = "kb-gateway.exe" if os.name == "nt" else "kb-gateway"
            head = [str(Path(sys.executable).with_name(sibling)), "serve"]
        else:
            head = [sys.executable, "-m", "kb_gateway.cli", "serve"]
        command = head + ["--transport", "streamable-http", "--host", DEFAULT_HOST, "--port", str(self.port)]
        if self.config:
            command += ["--config", self.config]
        return command

    def is_running(self) -> bool:
        """通过管理接口判断服务是否已经可用。"""
        return _get_json(f"{self.base_url}/api/jobs?limit=1", timeout=0.6) is not None

    def start(self) -> str:
        """启动后台服务并等待端口就绪。

        Returns:
            面向用户的结果说明。

        Raises:
            RuntimeError: 进程提前退出或等待超时。
        """
        if self.is_running():
            return "服务已在运行"
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        if self.config:
            env["KB_CONFIG"] = str(Path(self.config).expanduser())
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        with self._log_file.open("ab") as log:
            self._process = subprocess.Popen(
                self.command(),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=flags,
            )
        self._pid_file.parent.mkdir(parents=True, exist_ok=True)
        self._pid_file.write_text(str(self._process.pid), encoding="utf-8")

        for _ in range(150):
            if self.is_running():
                return f"服务已启动：{self.base_url}/"
            code = self._process.poll()
            if code is not None:
                tail = self._log_tail()
                detail = f"\n{tail}" if tail else ""
                raise RuntimeError(f"服务启动后立即退出（退出码 {code}）{detail}")
            time.sleep(0.2)
        raise RuntimeError(f"服务在 30 秒内未就绪，详见 {self._log_file}")

    def _log_tail(self, lines: int = 6) -> str:
        """读取服务日志末尾若干行，用于在界面直接展示启动失败原因。

        Args:
            lines: 需要返回的最大行数。

        Returns:
            日志末尾文本；文件不存在时为空串。
        """
        try:
            content = self._log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(content[-lines:])

    def stop(self) -> str:
        """停止后台服务，优先结束自建进程，其次按端口定位占用进程。

        Returns:
            面向用户的结果说明。
        """
        if not self.is_running():
            self._clear_pid()
            return "服务未运行"
        if self._process is not None and self._process.poll() is None:
            self._terminate(self._process.pid)
        else:
            pid = self._pid()
            if pid is None:
                pids = _pids_on_port(self.port)
                pid = pids[0] if pids else None
            if pid is None:
                return "服务由其他程序启动，请手动结束该进程"
            self._terminate(pid)

        for _ in range(50):
            if not self.is_running():
                self._clear_pid()
                return "服务已停止"
            time.sleep(0.2)
        return "已发送停止信号，但端口仍在响应，请稍后重试"

    def _terminate(self, pid: int) -> None:
        """向指定进程发送结束信号。

        Args:
            pid: 目标进程号。
        """
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def _pid(self) -> int | None:
        """读取上次记录的服务进程号。"""
        try:
            return int(self._pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _clear_pid(self) -> None:
        """删除过期的 PID 文件，失败时忽略。"""
        try:
            self._pid_file.unlink()
        except OSError:
            pass


def _pids_on_port(port: int) -> list[int]:
    """查询监听指定端口的进程号，用于停止外部启动的服务。

    Args:
        port: 目标端口。

    Returns:
        监听该端口的进程号列表；无法解析时为空。
    """
    if os.name != "nt":
        return []
    completed = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, check=False)
    pids: set[int] = set()
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
            try:
                pids.add(int(parts[4]))
            except ValueError:
                continue
    return sorted(pids)


def autostart_command() -> list[str]:
    """返回登录自启时应执行的命令。

    Returns:
        冻结版直接复用桌面可执行文件；源码模式使用 pythonw 以避免黑窗。
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--autostart"]
    executable = sys.executable
    if os.name == "nt":
        pythonw = Path(executable).with_name("pythonw.exe")
        if pythonw.exists():
            executable = str(pythonw)
    return [executable, "-m", "kb_gateway.desktop", "--autostart"]


def _windows_run_key():
    """打开当前用户的 Run 注册表键，供自启读写使用。"""
    import winreg

    return winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Run",
        0,
        winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
    )


def _launch_agent_path() -> Path:
    """返回 macOS 登录项 plist 路径。"""
    return Path.home() / "Library" / "LaunchAgents" / "com.kbgateway.desktop.plist"


def _linux_desktop_path() -> Path:
    """返回 Linux 自动启动 .desktop 文件路径。"""
    return Path.home() / ".config" / "autostart" / "kb-gateway.desktop"


def is_autostart_enabled() -> bool:
    """判断当前用户是否已启用登录自启。"""
    if os.name == "nt":
        import winreg

        try:
            with _windows_run_key() as key:
                winreg.QueryValueEx(key, AUTOSTART_NAME)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False
    if sys.platform == "darwin":
        return _launch_agent_path().exists()
    return _linux_desktop_path().exists()


def enable_autostart() -> str:
    """为当前用户安装登录自启项。

    Returns:
        面向用户的结果说明。
    """
    command = subprocess.list2cmdline(autostart_command())
    if os.name == "nt":
        import winreg

        with _windows_run_key() as key:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, command)
        return "已启用登录自启（当前用户）"

    if sys.platform == "darwin":
        target = _launch_agent_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        args = "".join(f"<string>{part}</string>" for part in autostart_command())
        target.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict><key>Label</key><string>com.kbgateway.desktop</string>'
            "<key>ProgramArguments</key><array>"
            f"{args}</array><key>RunAtLoad</key><true/></dict></plist>\n",
            encoding="utf-8",
        )
        subprocess.run(["launchctl", "load", "-w", str(target)], capture_output=True, check=False)
        return "已启用登录自启（LaunchAgent）"

    target = _linux_desktop_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        f"Exec={command}\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )
    return "已启用登录自启（autostart）"


def disable_autostart() -> str:
    """移除当前用户的登录自启项。

    Returns:
        面向用户的结果说明。
    """
    if os.name == "nt":
        import winreg

        try:
            with _windows_run_key() as key:
                winreg.DeleteValue(key, AUTOSTART_NAME)
        except FileNotFoundError:
            return "登录自启本未启用"
        return "已取消登录自启"

    target = _launch_agent_path() if sys.platform == "darwin" else _linux_desktop_path()
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "unload", "-w", str(target)], capture_output=True, check=False)
    if not target.exists():
        return "登录自启本未启用"
    target.unlink()
    return "已取消登录自启"


class DesktopApp:
    """tkinter 主窗口：状态灯、启停按钮、自启开关、知识库表格与日志。"""

    def __init__(self, root: tk.Tk, controller: ServiceController) -> None:
        self.root = root
        self.controller = controller
        self._kb_ids: list[str] = []
        self._busy = False
        self.config_var = tk.StringVar(value=str(controller.config or default_config_path()))
        root.title(APP_NAME)
        root.geometry("880x560")
        root.minsize(760, 480)
        self._build()
        self._load_kb_ids()
        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build(self) -> None:
        """创建窗口控件。"""
        header = ttk.Frame(self.root, padding=(16, 12, 16, 6))
        header.pack(fill="x")
        self.status_var = tk.StringVar(value="正在检查服务…")
        self.status_label = tk.Label(header, textvariable=self.status_var, font=("Segoe UI", 12, "bold"))
        self.status_label.pack(side="left")
        self.url_var = tk.StringVar(value=f"{self.controller.base_url}/")
        ttk.Label(header, textvariable=self.url_var, foreground="#4b5563").pack(side="right")

        controls = ttk.Frame(self.root, padding=(16, 0, 16, 8))
        controls.pack(fill="x")
        self.start_button = ttk.Button(controls, text="启动 MCP 服务", command=self._start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="停止 MCP 服务", command=self._stop)
        self.stop_button.pack(side="left", padx=8)
        ttk.Button(controls, text="打开 Web 面板", command=self._open_panel).pack(side="left")
        ttk.Label(controls, text="（Web 面板随服务启停）", foreground="#6b7280").pack(side="left", padx=8)

        options = ttk.LabelFrame(self.root, text="注册表", padding=(12, 8))
        options.pack(fill="x", padx=16, pady=(0, 8))
        ttk.Entry(options, textvariable=self.config_var).pack(side="left", fill="x", expand=True)
        ttk.Button(options, text="应用", command=self._apply_config).pack(side="left", padx=6)
        ttk.Button(options, text="浏览…", command=self._browse_config).pack(side="left")
        ttk.Button(options, text="生成模板", command=self._init_config).pack(side="left", padx=6)
        ttk.Button(options, text="编辑", command=self._open_config).pack(side="left")

        options = ttk.LabelFrame(self.root, text="常驻与仓库集成", padding=(12, 8))
        options.pack(fill="x", padx=16, pady=(0, 8))
        self.autostart_var = tk.StringVar(value="登录自启：未启用")
        ttk.Label(options, textvariable=self.autostart_var).pack(side="left")
        ttk.Button(options, text="启用登录自启", command=self._enable_autostart).pack(side="left", padx=8)
        ttk.Button(options, text="取消登录自启", command=self._disable_autostart).pack(side="left")
        ttk.Label(options, text="    知识库：").pack(side="left", padx=(16, 0))
        self.kb_var = tk.StringVar()
        self.kb_box = ttk.Combobox(options, textvariable=self.kb_var, width=26, state="readonly")
        self.kb_box.pack(side="left")
        ttk.Button(options, text="安装 Git hooks", command=self._install_hooks).pack(side="left", padx=8)

        table = ttk.LabelFrame(self.root, text="知识库索引状态（每 3 秒刷新）", padding=(8, 6))
        table.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        columns = ("kb", "status", "docs", "chunks", "rev", "dirty")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", height=8)
        headings = {
            "kb": ("知识库", 170),
            "status": ("状态", 90),
            "docs": ("文档", 60),
            "chunks": ("分块", 70),
            "rev": ("索引版本", 150),
            "dirty": ("未提交", 120),
        }
        for key, (title, width) in headings.items():
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True)

        log_frame = ttk.LabelFrame(self.root, text="操作日志", padding=(8, 6))
        log_frame.pack(fill="both", expand=True, padx=16, pady=(0, 12))
        self.log_text = tk.Text(log_frame, height=7, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True)

    def _log(self, message: str) -> None:
        """向日志区追加带时间戳的一行。

        Args:
            message: 需要展示的操作结果或错误信息。
        """
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _load_kb_ids(self) -> None:
        """从注册表读取知识库列表，供状态查询与 hooks 安装使用。"""
        try:
            from .registry import load_registry

            ctx = load_registry(self.controller.config)
            self._kb_ids = [kb.kb_id for kb in ctx.registry.knowledge_bases]
            self.kb_box["values"] = self._kb_ids
            if self._kb_ids:
                self.kb_var.set(self._kb_ids[0])
            else:
                self.kb_var.set("")
                self._log(f"注册表已就绪但没有知识库：请点击“编辑”补充 {self.controller.config} 的 knowledge_bases")
        except Exception as exc:  # noqa: BLE001 - 配置问题只需展示，不应让窗口崩溃
            self._kb_ids = []
            self.kb_box["values"] = []
            self.kb_var.set("")
            self._log(f"读取注册表失败：{exc}")

    def _browse_config(self) -> None:
        """选择已有的注册表文件并立即应用。"""
        from tkinter import filedialog

        current = Path(self.config_var.get().strip() or str(default_config_path())).expanduser()
        start = current.parent if current.parent.exists() else Path.home()
        chosen = filedialog.askopenfilename(
            title="选择知识库注册表",
            initialdir=str(start),
            filetypes=[("YAML 注册表", "*.yaml *.yml"), ("所有文件", "*.*")],
        )
        if chosen:
            self.config_var.set(chosen)
            self._apply_config()

    def _apply_config(self) -> None:
        """校验并应用当前输入的注册表路径，同时记住选择。"""
        path = Path(self.config_var.get().strip() or str(default_config_path())).expanduser()
        if not path.exists():
            messagebox.showerror("注册表不存在", f"{path}\n请选择已有注册表，或点击“生成模板”。")
            return
        self.controller.config = str(path)
        self.config_var.set(str(path))
        try:
            save_preferred_config(path)
        except OSError as exc:
            self._log(f"保存注册表偏好失败：{exc}")
        self._load_kb_ids()
        self.refresh(schedule=False)
        self._log(f"已使用注册表：{path}（{len(self._kb_ids)} 个知识库）")

    def _open_config(self) -> None:
        """用系统默认程序打开当前注册表，便于补充 knowledge_bases。"""
        path = Path(self.config_var.get().strip() or str(default_config_path())).expanduser()
        if not path.exists():
            messagebox.showerror("注册表不存在", f"{path}\n请先生成模板或选择已有注册表。")
            return
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.run(["open", str(path)], check=False)
            else:
                subprocess.run(["xdg-open", str(path)], check=False)
            self._log(f"已打开注册表：{path}")
        except OSError as exc:
            self._log(f"打开注册表失败：{exc}")

    def _init_config(self) -> None:
        """在当前位置生成注册表模板，便于首次使用。"""
        path = Path(self.config_var.get().strip() or str(default_config_path())).expanduser()
        if path.exists() and not messagebox.askyesno("覆盖注册表", f"{path} 已存在，是否覆盖？"):
            return
        try:
            from .cli import initialize_registry

            result = initialize_registry(str(path), force=True)
            if "error" in result:
                self._log(str(result["error"]))
                return
            self._log(f"已生成注册表模板：{result['created']}（请补充 knowledge_bases）")
            self.config_var.set(str(path))
            self._apply_config()
        except Exception as exc:  # noqa: BLE001 - 写入失败直接提示
            self._log(f"生成注册表模板失败：{exc}")

    def _run_async(self, action: Callable[[], str]) -> None:
        """在后台线程执行耗时操作，避免阻塞界面。

        Args:
            action: 返回结果说明的无参函数。
        """
        if self._busy:
            return
        self._busy = True
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="disabled")

        def worker() -> None:
            try:
                message = action()
            except Exception as exc:  # noqa: BLE001 - 后台异常统一转为日志
                message = f"操作失败：{exc}"
            self.root.after(0, lambda: self._finish(message))

        threading.Thread(target=worker, daemon=True).start()

    def _finish(self, message: str) -> None:
        """后台操作完成后恢复按钮并刷新状态。

        Args:
            message: 需要写入日志的结果说明。
        """
        self._busy = False
        self._log(message)
        self.refresh(schedule=False)

    def _start(self) -> None:
        """启动后台服务。"""
        self._log("正在启动服务…")
        self._run_async(self.controller.start)

    def _stop(self) -> None:
        """停止后台服务。"""
        self._log("正在停止服务…")
        self._run_async(self.controller.stop)

    def _open_panel(self) -> None:
        """在默认浏览器打开 Web 索引面板。"""
        import webbrowser

        if not self.controller.is_running():
            messagebox.showinfo("服务未运行", "Web 面板随服务提供，请先启动 MCP 服务。")
            return
        webbrowser.open(f"{self.controller.base_url}/")
        self._log("已在浏览器打开 Web 面板")

    def _enable_autostart(self) -> None:
        """安装登录自启并刷新状态。"""
        try:
            self._log(enable_autostart())
        except Exception as exc:  # noqa: BLE001 - 权限等问题直接提示
            self._log(f"启用登录自启失败：{exc}")
        self._update_autostart()

    def _disable_autostart(self) -> None:
        """取消登录自启并刷新状态。"""
        try:
            self._log(disable_autostart())
        except Exception as exc:  # noqa: BLE001 - 权限等问题直接提示
            self._log(f"取消登录自启失败：{exc}")
        self._update_autostart()

    def _install_hooks(self) -> None:
        """为选中的知识库安装 Git 异步通知脚本。"""
        kb_id = self.kb_var.get().strip()
        if not kb_id:
            messagebox.showinfo("未选择知识库", "请先选择要安装 hooks 的知识库。")
            return
        try:
            from .cli import install_git_hooks

            result = install_git_hooks(self.controller.config, kb_id, self.controller.base_url)
            self._log(f"已为 {kb_id} 安装 hooks：{', '.join(result['installed'])}")
        except Exception as exc:  # noqa: BLE001 - 仓库定位失败等直接展示
            self._log(f"安装 Git hooks 失败：{exc}")

    def _update_autostart(self) -> None:
        """刷新登录自启状态文案。"""
        try:
            enabled = is_autostart_enabled()
        except Exception:  # noqa: BLE001 - 读取失败按未启用展示
            enabled = False
        self.autostart_var.set(f"登录自启：{'已启用' if enabled else '未启用'}")

    def refresh(self, schedule: bool = True) -> None:
        """刷新服务状态与知识库表格。

        Args:
            schedule: 为真时再安排下一次刷新，避免操作后手动刷新造成定时器叠加。
        """
        try:
            running = self.controller.is_running()
            if running:
                self.status_var.set(f"● 运行中  {self.controller.base_url}/")
                self.status_label.configure(fg="#15803d")
            else:
                self.status_var.set("○ 已停止")
                self.status_label.configure(fg="#6b7280")
            self.start_button.configure(state="disabled" if running or self._busy else "normal")
            self.stop_button.configure(state="normal" if running and not self._busy else "disabled")
            self._update_autostart()
            self._refresh_rows(running)
        except Exception as exc:  # noqa: BLE001 - 刷新失败不应终止窗口
            self._log(f"刷新状态失败：{exc}")
        if schedule:
            self.root.after(3000, self.refresh)

    def _refresh_rows(self, running: bool) -> None:
        """更新知识库表格内容。

        Args:
            running: 服务是否可用；不可用时只展示占位状态。
        """
        for item in self.tree.get_children():
            self.tree.delete(item)
        if not self._kb_ids:
            return
        for kb_id in self._kb_ids:
            if not running:
                self.tree.insert("", "end", values=(kb_id, "未启动", "-", "-", "-", "-"))
                continue
            data = _get_json(f"{self.controller.base_url}/api/kbs/{quote(kb_id)}/index-status")
            if not data:
                self.tree.insert("", "end", values=(kb_id, "读取失败", "-", "-", "-", "-"))
                continue
            rev = str(data.get("indexed_rev") or "-")
            self.tree.insert(
                "",
                "end",
                values=(
                    kb_id,
                    data.get("status", "-"),
                    data.get("doc_count", "-"),
                    data.get("chunk_count", "-"),
                    rev[:12],
                    "是" if data.get("waiting_commit") else "否",
                ),
            )

    def _on_close(self) -> None:
        """关闭窗口但保留后台服务，符合常驻服务的使用方式。"""
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    """桌面程序入口。

    Args:
        argv: 命令行参数；``--autostart`` 表示由登录自启拉起并自动启动服务。

    Returns:
        进程退出码。
    """
    import argparse

    parser = argparse.ArgumentParser(prog="kb-gateway-desktop", description="KB Gateway 桌面控制台")
    parser.add_argument("--autostart", action="store_true", help="登录自启模式：窗口启动后自动启动服务")
    parser.add_argument("--config", help="注册表路径，默认 KB_CONFIG 或 ~/.kb-gateway/kb_registry.yaml")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="服务端口，默认 8787")
    parser.add_argument("--no-start", action="store_true", help="自启模式下不自动启动服务，仅打开窗口")
    args = parser.parse_args(argv)

    config = Path(args.config).expanduser() if args.config else load_preferred_config()
    created = False
    create_error = ""
    try:
        config, created = ensure_registry(config)
    except OSError as exc:
        create_error = str(exc)
    os.environ["KB_CONFIG"] = str(config)

    root = tk.Tk()
    controller = ServiceController(config=str(config), port=args.port)
    app = DesktopApp(root, controller)
    if created:
        app._log(f"未检测到注册表，已自动生成模板：{config}")
    if create_error:
        app._log(f"自动生成注册表失败：{create_error}")
    if args.autostart and not args.no_start:
        root.after(300, app._start)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
