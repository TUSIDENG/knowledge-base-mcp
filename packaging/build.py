"""构建 kb-gateway 的 wheel 与跨平台二进制产物。

在目标系统上本地构建（PyInstaller 不支持交叉编译），CI 会按平台矩阵分别执行。

Examples:
    uv run --no-project python packaging/build.py
    uv run --no-project python packaging/build.py --python 3.12 --skip-smoke
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
PACK_ENV = ROOT / ".packenv"
REQUIREMENTS = ROOT / "build" / "requirements.txt"
BINARY_NAME = "kb-gateway.exe" if os.name == "nt" else "kb-gateway"
DESKTOP_BINARY_NAME = "kb-gateway-desktop.exe" if os.name == "nt" else "kb-gateway-desktop"

SMOKE_CONFIG = """version: 1
embedding:
  profiles:
    - profile_id: builtin-hash
      type: builtin
      dim: 512
storage:
  lancedb_path: ./data/lance
  sqlite_path: ./data/meta.db
knowledge_bases: []
"""


def _run(cmd: list[str], env: dict[str, str] | None = None) -> None:
    """执行外部命令，失败时直接抛出异常终止构建。

    Args:
        cmd: 命令与参数列表，避免 shell 拼接带来的转义问题。
        env: 额外的环境变量；为 None 时继承当前环境。
    """
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True, env=env)


def _uv() -> str:
    """返回 uv 可执行文件路径。

    Returns:
        uv 的绝对路径。

    Raises:
        SystemExit: 未安装 uv 时给出安装提示。
    """
    found = shutil.which("uv")
    if not found:
        raise SystemExit("未找到 uv，请先安装：https://docs.astral.sh/uv/getting-started/installation/")
    return found


def _read_version() -> str:
    """从 pyproject.toml 读取项目版本号。

    Returns:
        形如 ``0.1.0`` 的版本号。
    """
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _platform_tag() -> str:
    """生成产物命名用的平台标识。

    Returns:
        ``windows-x64``、``macos-arm64``、``linux-x64`` 这类标识。
    """
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def _build_wheel(uv: str, version: str) -> Path:
    """构建当前版本的 wheel。

    Args:
        uv: uv 可执行文件路径。
        version: 项目版本号。

    Returns:
        生成的 wheel 路径。
    """
    DIST.mkdir(parents=True, exist_ok=True)
    _run([uv, "build", "--wheel", "--out-dir", str(DIST)])
    wheels = sorted(DIST.glob(f"kb_gateway-{version}-*.whl"), key=lambda item: item.stat().st_mtime)
    if not wheels:
        raise SystemExit(f"未找到新构建的 wheel：{DIST}")
    return wheels[-1]


def _reset_env() -> None:
    """清理旧的构建环境目录，兼容 Windows 上的文件占用。

    Raises:
        SystemExit: 多轮重试后仍无法删除时，提示先关闭占用进程。
    """
    if not PACK_ENV.exists():
        return
    for _ in range(3):
        shutil.rmtree(PACK_ENV, ignore_errors=True)
        if not PACK_ENV.exists():
            return
        time.sleep(1)
    raise SystemExit(f"无法清理构建环境：{PACK_ENV}（请关闭占用该目录的进程后重试）")


def _prepare_env(uv: str, wheel: Path, python_version: str) -> Path:
    """创建隔离构建环境，按 uv.lock 安装运行时依赖后放入 wheel 与 PyInstaller。

    运行时依赖从 ``uv.lock`` 导出，保证二进制与锁文件、wheel 使用同一套版本；
    否则 resolver 可能选到比开发环境更新的间接依赖。

    Args:
        uv: uv 可执行文件路径。
        wheel: 当前版本的 wheel 路径。
        python_version: 构建用 Python 版本，如 ``3.12``。

    Returns:
        构建环境中的 Python 解释器路径。
    """
    REQUIREMENTS.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            uv,
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--format",
            "requirements-txt",
            "--output-file",
            str(REQUIREMENTS),
        ]
    )
    _reset_env()
    _run([uv, "venv", str(PACK_ENV), "--python", python_version])
    venv_python = PACK_ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _run([uv, "pip", "install", "--python", str(venv_python), "--requirement", str(REQUIREMENTS)])
    _run([uv, "pip", "install", "--python", str(venv_python), "--no-deps", str(wheel)])
    _run([uv, "pip", "install", "--python", str(venv_python), "pyinstaller>=6.11"])
    return venv_python


def _has_tkinter(venv_python: Path) -> bool:
    """检测构建环境是否自带 tkinter，缺失时跳过桌面版。

    Args:
        venv_python: 构建环境的解释器路径。

    Returns:
        解释器可以导入 tkinter 时为 True。
    """
    completed = subprocess.run(
        [str(venv_python), "-c", "import tkinter"],
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def _run_pyinstaller(venv_python: Path, desktop: bool) -> tuple[Path, Path | None]:
    """调用 PyInstaller 生成 onedir 产物。

    Args:
        venv_python: 构建环境的解释器路径。
        desktop: 是否同时构建桌面窗口版。

    Returns:
        命令行可执行文件路径，以及桌面可执行文件路径（未构建时为 None）。
    """
    env = os.environ.copy()
    if desktop:
        env["KB_BUILD_DESKTOP"] = "1"
    else:
        env.pop("KB_BUILD_DESKTOP", None)
    _run(
        [
            str(venv_python),
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(DIST),
            "--workpath",
            str(ROOT / "build" / "pyinstaller"),
            str(ROOT / "packaging" / "kb-gateway.spec"),
        ],
        env=env,
    )
    binary = DIST / "kb-gateway" / BINARY_NAME
    if not binary.exists():
        raise SystemExit(f"PyInstaller 未产出预期文件：{binary}")
    if not desktop:
        return binary, None
    desktop_binary = DIST / "kb-gateway" / DESKTOP_BINARY_NAME
    if not desktop_binary.exists():
        raise SystemExit(f"PyInstaller 未产出桌面版：{desktop_binary}")
    return binary, desktop_binary


def _smoke_test(binary: Path) -> None:
    """在临时目录验证二进制能加载依赖并执行只读命令。

    Args:
        binary: 构建出的可执行文件路径。
    """
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "kb_registry.yaml"
        config.write_text(SMOKE_CONFIG, encoding="utf-8")
        _run([str(binary), "--help"])
        _run([str(binary), "list", "--config", str(config)])


def _archive(version: str) -> Path:
    """把 onedir 产物压缩成发布包。

    Args:
        version: 项目版本号，用于命名。

    Returns:
        压缩包路径。
    """
    source = DIST / "kb-gateway"
    tag = _platform_tag()
    if os.name == "nt":
        target = DIST / f"kb-gateway-{version}-{tag}.zip"
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(source.rglob("*")):
                if file.is_file():
                    archive.write(file, f"kb-gateway/{file.relative_to(source).as_posix()}")
        return target

    target = DIST / f"kb-gateway-{version}-{tag}.tar.gz"
    launcher = source / BINARY_NAME
    with tarfile.open(target, "w:gz") as archive:
        for file in sorted(source.rglob("*")):
            if not file.is_file():
                continue
            info = archive.gettarinfo(str(file), arcname=f"kb-gateway/{file.relative_to(source).as_posix()}")
            if file == launcher:
                info.mode = 0o755
            with file.open("rb") as handle:
                archive.addfile(info, handle)
    return target


def _write_checksum(archive: Path) -> Path:
    """为发布包生成 SHA256 校验文件。

    Args:
        archive: 压缩包路径。

    Returns:
        校验文件路径。
    """
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    target = archive.with_name(archive.name + ".sha256")
    target.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    return target


def _parse_args() -> argparse.Namespace:
    """解析构建参数。

    Returns:
        包含构建选项的命名空间。
    """
    parser = argparse.ArgumentParser(description="构建 kb-gateway 的 wheel 与跨平台二进制")
    parser.add_argument("--python", help="构建用 Python 版本，默认取当前解释器，例如 3.12")
    parser.add_argument("--skip-smoke", action="store_true", help="跳过构建后的冒烟测试")
    return parser.parse_args()


def main() -> int:
    """执行完整构建流程：wheel、二进制、压缩包与校验文件。

    Returns:
        进程退出码，0 表示成功。
    """
    args = _parse_args()
    uv = _uv()
    version = _read_version()
    python_version = args.python or f"{sys.version_info.major}.{sys.version_info.minor}"

    wheel = _build_wheel(uv, version)
    venv_python = _prepare_env(uv, wheel, python_version)
    desktop = _has_tkinter(venv_python)
    if not desktop:
        print("提示：构建环境缺少 tkinter，跳过桌面版，仅产出行命令版。", flush=True)
    binary, desktop_binary = _run_pyinstaller(venv_python, desktop)
    if not args.skip_smoke:
        _smoke_test(binary)
    archive = _archive(version)
    checksum = _write_checksum(archive)

    print(f"wheel:    {wheel}")
    print(f"binary:   {binary}")
    if desktop_binary is not None:
        print(f"desktop:  {desktop_binary}")
    print(f"archive:  {archive}")
    print(f"checksum: {checksum}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
