@echo off
rem Native app with console (shows startup errors). Use this when the window does not appear.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [!] .venv not found. Please run Install.bat first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" "app\main.py" %*
pause
