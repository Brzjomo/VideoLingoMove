@echo off
rem VideoLingo native app launcher (no console window).
rem Run Install.bat first; this only starts the window.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo [!] .venv not found. Please run Install.bat first.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "app\main.py" %*
