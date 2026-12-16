"""Create BridgeTool/Programm and BridgeTool/Quellcode ZIP with verified new binaries.
Requires successful Windows PyInstaller build; does not relabel an old EXE as updated.
"""
from pathlib import Path
import argparse
import sys
import zipfile

p = argparse.ArgumentParser()
p.add_argument('--program-dir', required=True)
p.add_argument('--output', required=True)
a = p.parse_args()
root = Path(__file__).resolve().parent.parent
src = root / 'Quellcode'
prog = Path(a.program_dir).resolve()
out = Path(a.output).resolve()
for f in ('BridgeTool.exe', 'BridgeTool_worker.exe', 'BUILD_STATUS.txt'):
    if not (prog/f).is_file():
        raise SystemExit(f'Fehlende Datei im neuen Build: {prog/f}')
if not (prog / '_internal').is_dir():
    raise SystemExit('Neuer Build enthaelt kein _internal-Verzeichnis!')
excluded = {'.build_venv', '.venv_BridgeTool', '.venv', 'venv', 'dist', 'build', '_build_release', '__pycache__', '.pytest_cache', '.git', '.mypy_cache'}
out.parent.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
    for directory, label in ((prog, 'Programm'), (src, 'Quellcode')):
        for f in directory.rglob('*'):
            if not f.is_file():
                continue
            rel=f.relative_to(directory)
            if any(part in excluded or part.startswith('.build_venv_backup_') for part in rel.parts): continue
            if label == 'Quellcode' and f.suffix.lower() in {'.pyc', '.pyo'}: continue
            if label == 'Quellcode' and f.suffix.lower()=='.exe': continue
            z.write(f, (Path('BridgeTool')/label/rel).as_posix())
with zipfile.ZipFile(out, 'r') as z:
    first_bad = z.testzip()
    if first_bad is not None: raise RuntimeError(f'ZIP-Integritaetspruefung fehlgeschlagen: {first_bad}')
print('Erstellt:',out,'Dateigroesse:',out.stat().st_size)
