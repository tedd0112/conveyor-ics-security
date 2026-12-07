@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo The project Python environment was not found at .venv\Scripts\python.exe.
    pause
    exit /b 1
)
set "DETECTOR_TSHARK=tshark.exe"
if exist "%ProgramFiles%\Wireshark\tshark.exe" set "DETECTOR_TSHARK=%ProgramFiles%\Wireshark\tshark.exe"
".venv\Scripts\python.exe" -B -m detector.live_dashboard --open --http-port 8767 ^
    --database "outputs\live-dashboard\passive-lab.sqlite3" --tshark "%DETECTOR_TSHARK%" ^
    --interface "\Device\NPF_Loopback" --client 127.0.0.1 --server 127.0.0.1 --modbus-port 15020 %*
if errorlevel 1 pause
