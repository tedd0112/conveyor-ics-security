@echo off
setlocal
cd /d "%~dp0"
if not exist "..\.venv\Scripts\python.exe" (
    echo The project Python environment is missing. Starting Conveyor Lab by itself.
    python simulator.py --open
    if errorlevel 1 pause
    exit /b
)
"..\.venv\Scripts\python.exe" -B start_lab.py
if errorlevel 1 pause
