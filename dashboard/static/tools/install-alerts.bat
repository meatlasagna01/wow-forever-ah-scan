@echo off
rem Installs the in-game AH alerts addon and keeps its targets fresh. Keep this next to update-alerts.ps1.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-alerts.ps1" -Install
echo.
pause
