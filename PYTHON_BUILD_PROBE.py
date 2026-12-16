"""Probe the exact Python interpreter used for the Windows build."""
import importlib
import os
import struct
import sys
import traceback
from pathlib import Path

CORE = ('PySide6', 'numpy', 'ansys.dpf.core', 'openpyxl', 'matplotlib', 'PIL')

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else 'runtime'
    print('PYTHON_EXECUTABLE=' + sys.executable, flush=True)
    print('PYTHON_VERSION=' + sys.version.replace('\n', ' '), flush=True)
    print('PYTHON_BITS=' + str(struct.calcsize('P') * 8), flush=True)
    if sys.platform != 'win32' or struct.calcsize('P') != 8 or not ((3, 10) <= sys.version_info[:2] <= (3, 14)):
        print('Unsupported build interpreter: Windows x64, Python 3.10-3.14 required.')
        return 2
    if mode == 'runtime':
        return 0
    modules = CORE if mode == 'core' else ('PyInstaller',) if mode == 'pyinstaller' else CORE + ('PyInstaller', 'gui', 'controller', 'mesh_variant_dialog', 'models.mesh_variant')
    errors = []
    for name in modules:
        try:
            mod = importlib.import_module(name)
            print('OK:', name, getattr(mod, '__version__', ''), flush=True)
        except Exception as exc:
            print('ERROR:', name, repr(exc), flush=True)
            traceback.print_exc()
            errors.append(name)
    return 3 if errors else 0

if __name__ == '__main__':
    raise SystemExit(main())
