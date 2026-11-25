# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成 onedir 形态的 kb-gateway 可执行程序。

由 ``packaging/build.py`` 调用。刻意不使用 onefile：LanceDB 在运行时会动态
加载 ``_lancedb`` 原生扩展，onefile 的临时解压目录既拖慢启动，也容易导致
原生扩展定位失败。

Args:
    SPECPATH: PyInstaller 注入的当前 spec 文件所在目录。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent

datas = []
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

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "torch",
        "transformers",
        "sentence_transformers",
        "scipy",
        "sklearn",
        "matplotlib",
        "pytest",
        "tkinter",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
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
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="kb-gateway",
)
