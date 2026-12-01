@echo off
rem Native app with console (shows startup errors). Use this when the window does not appear.
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [!] .venv not found. Please run Install.bat first.
    pause
    exit /b 1
)
echo [check] environment ^(installer.py --check^) ...
".venv\Scripts\python.exe" "installer.py" --check
if errorlevel 1 (
    echo.
    echo [ERROR] Environment check failed. Fix with:
    echo         .venv\Scripts\python.exe installer.py --repair
    echo         .venv\Scripts\python.exe installer.py --check --smoke
    pause
    exit /b 1
)

echo [start] VideoLingo ...
".venv\Scripts\python.exe" "app\main.py" %*
pause
