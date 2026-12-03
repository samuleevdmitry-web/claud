@echo off
rem Обновление дашборда вручную: двойной щелчок по этому файлу (то же, что update.ps1 в PowerShell).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1"
echo.
pause
