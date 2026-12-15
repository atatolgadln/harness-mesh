# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for HarnessMesh standalone backend executable (onedir mode for fast startup)."""

from PyInstaller.utils.hooks import collect_submodules

hidden_imports = (
    collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("starlette")
    + collect_submodules("pydantic")
    + collect_submodules("mcp", filter=lambda name: not name.startswith("mcp.cli"))
    + collect_submodules("aiosqlite")
    + collect_submodules("websockets")
    + collect_submodules("harness_mesh", filter=lambda name: not name.startswith("harness_mesh.tui"))
    + [
        "anyio._backends._asyncio",
        "httpx",
        "sqlite3",
    ]
)

a = Analysis(
    ["src/harness_mesh/server/standalone.py"],
    pathex=["src"],
    binaries=[],
    datas=[],
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "numpy",
        "scipy",
        "PIL",
        "pytest",
        "textual",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

# OneDir mode: exclude_binaries=True in EXE, then COLLECT to bundle everything
exe = EXE(
    pyz,
    a.scripts,
    [],
    a.datas,
    [],
    name="harness-mesh-server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    exclude_binaries=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="harness-mesh-server"
)
