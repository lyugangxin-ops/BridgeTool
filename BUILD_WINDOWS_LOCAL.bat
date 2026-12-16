@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title BridgeTool 3.4.23 - Windows x64 Build
set "VERSION=3.4.23"
if not exist ".buildvenv\Scripts\python.exe" (
  py -3.11 -m venv .buildvenv
  if errorlevel 1 goto failed
)
set "PY=%CD%\.buildvenv\Scripts\python.exe"
"%PY%" -c "import struct; assert struct.calcsize('P')==8, 'Python x64 erforderlich'"
if errorlevel 1 goto failed
"%PY%" -m pip install -r requirements.txt "pyinstaller>=6.16,<7"
if errorlevel 1 goto failed
"%PY%" -m pip check
if errorlevel 1 goto failed
"%PY%" -m unittest discover -s tests -v
if errorlevel 1 goto failed
set "BRIDGETOOL_SOURCE=%CD%"
"%PY%" -m PyInstaller --noconfirm --clean --distpath dist_3422 --workpath pyinstaller-work_3422 packaging\BridgeTool.spec
if errorlevel 1 goto failed
"%PY%" packaging\smoke_test.py dist_3422\BridgeTool %VERSION%
if errorlevel 1 goto failed
"%PY%" packaging\package_windows.py dist_3422\BridgeTool . release-assets %VERSION%
if errorlevel 1 goto failed
echo Fertig: release-assets\BridgeTool_%VERSION%_Windows_x64.zip
pause
exit /b 0
:failed
echo FEHLER: Build abgebrochen. Bestehende Programmdateien bleiben unveraendert.
pause
exit /b 1
