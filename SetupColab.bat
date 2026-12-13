@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul

set "PY_EXE="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_EXE=%~dp0.venv\Scripts\python.exe"
) else if exist "%~dp0.python\cpython-3.11.14-windows-x86_64-none\python.exe" (
    set "PY_EXE=%~dp0.python\cpython-3.11.14-windows-x86_64-none\python.exe"
) else (
    set "PY_EXE=python"
)

echo ==================================================
echo   VideoLingo - Google Colab Setup ^& Health Check
echo ==================================================
"%PY_EXE%" "%~dp0scripts\setup_colab.py" --install %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
