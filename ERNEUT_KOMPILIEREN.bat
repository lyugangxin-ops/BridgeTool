@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title BridgeTool - Windows EXE neu bauen
chcp 65001 >nul 2>nul
echo.
echo ============================================================
echo  BridgeTool: Programm + Quellcode konsistent neu erstellen
 echo ============================================================
echo.
echo WICHTIG: Alte EXE bleiben bis zum erfolgreichen Build erhalten.
echo.
where powershell.exe >nul 2>nul
if errorlevel 1 (
  echo FEHLER: Windows PowerShell wurde nicht gefunden.
  pause
  exit /b 1
)
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0BUILD_WINDOWS.ps1"
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if "%EXIT_CODE%"=="0" (
  echo FERTIG: Die neue BridgeTool.exe und BridgeTool_worker.exe wurden erzeugt.
  echo Die neue ZIP-Datei liegt neben dem BridgeTool-Ordner.
) else (
  echo FEHLER: Die alte Programmversion wurde nicht absichtlich ersetzt.
  echo Pruefe die BuildProtokoll-Datei im BridgeTool-Ordner.
)
echo.
pause
exit /b %EXIT_CODE%
