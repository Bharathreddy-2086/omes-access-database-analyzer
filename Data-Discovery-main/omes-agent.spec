from pathlib import Path
import sys

BASE = Path(SPECPATH)
APP = BASE / "app"
sys.path.insert(0, str(APP))

hidden = [
    "cli.omes",
    "catalog.catalog",
    "discovery.classify",
    "discovery.report",
    "discovery.scanner",
    "discovery.vba_analyzer",
]

datas = [
    (str(APP / "config" / "classification_config.json"), "config"),
    (str(APP / "catalog" / "schema.sql"), "catalog"),
    (str(APP / "catalog" / "migrations"), "catalog/migrations"),
    (str(APP / "java" / "poc-tool.jar"), "java"),
    (str(APP / "java" / "lib" / "jackcess.jar"), "java/lib"),
    (str(APP / "agent" / "vba_exports.placeholder.txt"), "vba_exports"),
]

a = Analysis(
    [str(APP / "agent" / "worker.py")],
    pathex=[str(APP)],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "PIL", "scipy", "IPython", "notebook"],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=None)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    name="omes-agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=None,
)