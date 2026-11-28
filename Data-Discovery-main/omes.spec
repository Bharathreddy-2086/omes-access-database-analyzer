# omes.spec  — PyInstaller build spec for OMES portable single-file exe
# Run with:  pyinstaller omes.spec
# Output:    dist\omes.exe
#
#
# NOTE: JAR files are NOT bundled inside the exe (PyInstaller cannot compress
# already-zipped files like JARs). They are copied alongside the exe by build.ps1.

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

BASE = Path(SPECPATH)          # d:\OM\omes-portable
APP  = BASE / "app"

# ── Hidden imports ────────────────────────────────────────────────────────────
hidden = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.main",
    "fastapi",
    "starlette",
    "anyio",
    "anyio._backends._asyncio",
    "catalog.catalog",
    "discovery.bedrock_analyzer",
    "discovery.classify",
    "discovery.report",
    "discovery.scanner",
    "discovery.vba_analyzer",
    "discovery.vba_extractor",
    "review.api",
    "review.repository",
    "cli.omes",
]
hidden += collect_submodules("uvicorn")
hidden += collect_submodules("fastapi")
hidden += collect_submodules("starlette")
hidden += collect_submodules("anyio")
hidden += collect_submodules("pydantic")

# ── Data files (no JARs — they are copied alongside the exe by build.ps1) ────
datas = [
    # Classification config
    (str(APP / "config" / "classification_config.json"), "app/config"),
    # Catalog SQL schema
    (str(APP / "catalog" / "schema.sql"),                "app/catalog"),
    (str(APP / "catalog" / "migrations"),                "app/catalog/migrations"),
    # Sample estate
    (str(APP / "sample_estate"),                         "app/sample_estate"),
    # Login and report portal pages served by FastAPI
    (str(APP / "review" / "login.html"),                "app/review"),
    (str(APP / "review" / "portal.html"),               "app/review"),
]

datas += collect_data_files("pydantic")
datas += collect_data_files("uvicorn")

# ── Analysis ──────────────────────────────────────────────────────────────────
a = Analysis(
    [str(APP / "main.py")],
    pathex=[str(APP / "cli"), str(APP)],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter", "matplotlib", "numpy", "pandas",
        "PIL", "scipy", "IPython", "notebook",
    ],
    noarchive=False,
    optimize=2,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=None)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    name="omes",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,          # strip=False avoids the harmless WinError 2 warnings
    upx=False,            # upx=False avoids re-compressing already-compressed data
    console=True,
    disable_windowed_traceback=False,
    icon=None,
)
