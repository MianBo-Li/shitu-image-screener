@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0image_screener\launch.ps1" %*
if errorlevel 1 (
    echo.
    echo Startup failed. See the message above.
    pause
)
