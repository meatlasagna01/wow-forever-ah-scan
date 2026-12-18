@echo off
rem Sets up the Auctionator uploader for the WoW AH scanner. Keep this next to upload-auctionator.ps1.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0upload-auctionator.ps1" -Install
echo.
pause
