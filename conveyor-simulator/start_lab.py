"""Open the simulator and its separate live detector on the local workstation."""

import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
LAB = "http://127.0.0.1:8765"
DETECTOR = "http://127.0.0.1:8766"
DESKTOP = ROOT / "outputs" / "ICS Detector Desktop" / "ICS Detector.exe"


def ready(endpoint, key, expected):
    try:
        with urlopen(endpoint, timeout=0.5) as response:
            state = json.load(response)
    except (OSError, ValueError):
        return False
    return isinstance(state, dict) and state.get(key) == expected


def open_service(name, url, probe, command):
    if ready(*probe):
        webbrowser.open(url, new=2)
        return None

    process = subprocess.Popen([sys.executable, "-B", *command], cwd=ROOT)
    deadline = time.monotonic() + 15
    while process.poll() is None and time.monotonic() < deadline:
        if ready(*probe):
            webbrowser.open(url, new=2)
            return process
        time.sleep(0.25)

    if ready(*probe):
        webbrowser.open(url, new=2)
    else:
        print(f"{name} did not start at {url}. Check the messages above.", file=sys.stderr)
    return process


def main():
    try:
        simulator = open_service(
            "Conveyor Lab", LAB, (f"{LAB}/telemetry", "modbus_port", 15020),
            [str(ROOT / "conveyor-simulator" / "simulator.py"), "--random-faults"],
        )
        if DESKTOP.is_file():
            detector = subprocess.Popen([str(DESKTOP)], cwd=ROOT)
        else:
            detector = open_service(
                "ICS Detector", DETECTOR, (f"{DETECTOR}/api/state", "source", "Conveyor Lab"),
                ["-m", "detector.live_dashboard", "--simulator-port", "8765"],
            )
        processes = [process for process in (simulator, detector) if process is not None]
        while any(process.poll() is None for process in processes):
            time.sleep(0.5)
        return int(any(process.returncode for process in processes))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
