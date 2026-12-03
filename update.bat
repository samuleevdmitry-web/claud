@echo off
rem Manual dashboard update: double-click this file (same as update.ps1 in PowerShell).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1"
echo.
pause
