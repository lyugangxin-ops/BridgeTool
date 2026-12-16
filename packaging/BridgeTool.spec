# -*- mode: python ; coding: utf-8 -*-
"""Build both launchers with one shared PyInstaller onedir dependency tree."""
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(os.environ.get("BRIDGETOOL_SOURCE", str(Path(SPECPATH).parent))).resolve()
if not (root / "main.py").is_file():
    raise RuntimeError(f"BridgeTool source not found: {root}")

datas = [(str(root / "icons"), "icons")]
datas += [(str(p), "models") for p in (root / "models").glob("*.svg")]
binaries = []
hiddenimports = ["models.live_rst_worker", "models.modal_preview", "track_detection_dialog",
                 "matplotlib.backends.backend_agg", "matplotlib.backends.backend_qtagg",
                 "mpl_toolkits.mplot3d"]

# DPF is a client library. No Ansys installation or DPF server is redistributed.
# DPF uses namespace packages, generated gRPC modules and shared libraries.
for package in ("ansys.dpf.core", "ansys.dpf.gate", "ansys.dpf.gatebin", "ansys.api.dpf"):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h
datas += copy_metadata("ansys-dpf-core", recursive=True)

a = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    binaries=binaries, datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[],
    noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
icon = str(root / "icons" / "BridgeTool.ico")
gui = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="BridgeTool", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False, icon=icon,
    contents_directory="_internal",
)
worker = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="BridgeTool_worker", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=True, icon=icon,
    contents_directory="_internal",
)
coll = COLLECT(gui, worker, a.binaries, a.datas,
               strip=False, upx=False, name="BridgeTool")
