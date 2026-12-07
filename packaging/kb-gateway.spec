# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：同目录产出命令行版与桌面版两个可执行文件。

由 ``packaging/build.py`` 调用。刻意不使用 onefile：LanceDB 在运行时会动态
加载 ``_lancedb`` 原生扩展，onefile 的临时解压目录既拖慢启动，也容易导致
原生扩展定位失败。

``KB_BUILD_DESKTOP=1`` 时额外构建桌面窗口版；目标解释器缺少 tkinter 时由
构建脚本跳过，保证命令行版仍可正常发布。

Args:
    SPECPATH: PyInstaller 注入的当前 spec 文件所在目录。
"""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent
BUILD_DESKTOP = os.environ.get("KB_BUILD_DESKTOP") == "1"

datas = [
    (str(ROOT / "scripts"), "scripts"),
    # Jinja2 模板与静态资源按包内路径打包，与 common.resource_root 的冻结版定位一致
    (str(ROOT / "kb_gateway" / "api" / "web"), "kb_gateway/api/web"),
]
binaries = []
hiddenimports = []

# LanceDB / Arrow 的 Rust 扩展与数据文件无法被动分析，需要整包收集
for package in ("lancedb", "lance_namespace", "lance_namespace_urllib3_client", "pyarrow"):
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

# uvicorn 的 loop / protocol 实现按字符串动态导入
hiddenimports += collect_submodules("uvicorn")

# mcp 的传输实现包含按 transport 名选择的分支；只收集 server 命名空间，
# 避免连带导入需要 typer 的 mcp.cli
hiddenimports += collect_submodules("mcp.server")

# 部分依赖在运行时通过 importlib.metadata 读取版本号
for distribution in ("mcp", "lancedb", "pyarrow", "pydantic", "pydantic-core"):
    try:
        datas += copy_metadata(distribution)
    except Exception:  # noqa: BLE001 - 发行版名随版本变化时跳过即可
        pass

COMMON_EXCLUDES = [
    "torch",
    "transformers",
    "sentence_transformers",
    "scipy",
    "sklearn",
    "matplotlib",
    "pytest",
]


def _analysis(script):
    """按共享依赖配置分析单个入口脚本。

    Args:
        script: 入口脚本路径。

    Returns:
        PyInstaller 的 Analysis 结果。
    """
    return Analysis(
        [str(script)],
        pathex=[str(ROOT)],
        binaries=binaries,
        datas=datas,
        hiddenimports=hiddenimports,
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=COMMON_EXCLUDES,
        noarchive=False,
        optimize=0,
    )


a_cli = _analysis(ROOT / "packaging" / "entry.py")
pyz_cli = PYZ(a_cli.pure)

exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="kb-gateway",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

collected_exes = [exe_cli]
collected_binaries = list(a_cli.binaries)
collected_datas = list(a_cli.datas)

if BUILD_DESKTOP:
    a_desktop = _analysis(ROOT / "packaging" / "desktop_entry.py")
    pyz_desktop = PYZ(a_desktop.pure)
    exe_desktop = EXE(
        pyz_desktop,
        a_desktop.scripts,
        [],
        exclude_binaries=True,
        name="kb-gateway-desktop",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    collected_exes.append(exe_desktop)
    seen_binaries = {item[0] for item in collected_binaries}
    collected_binaries += [item for item in a_desktop.binaries if item[0] not in seen_binaries]
    seen_datas = {item[0] for item in collected_datas}
    collected_datas += [item for item in a_desktop.datas if item[0] not in seen_datas]

coll = COLLECT(
    *collected_exes,
    collected_binaries,
    collected_datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="kb-gateway",
)
