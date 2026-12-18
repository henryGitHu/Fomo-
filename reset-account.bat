@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
    echo The scanner isn't set up yet. Double-click setup.bat first.
    pause
    exit /b 1
)
rem Starts the paper account over at the starting balance. Old trades are archived, not deleted.
".venv\Scripts\python.exe" -m scanner.account --reset %*
echo.
pause
