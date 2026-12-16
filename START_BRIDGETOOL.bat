@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" main.py
) else (
  python main.py
)
if errorlevel 1 (
  echo BridgeTool konnte nicht gestartet werden. Python und die Projekt-Abhaengigkeiten pruefen.
  pause
)
