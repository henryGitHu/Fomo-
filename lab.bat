@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
    echo The scanner isn't set up yet. Double-click setup.bat first.
    pause
    exit /b 1
)
rem Strategy lab: tests every setup on saved data. Add --no-apply to test without changing anything.
".venv\Scripts\python.exe" -m scanner.lab %*
echo.
pause
