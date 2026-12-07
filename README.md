# Conveyor ICS Security

A Windows prototype for monitoring industrial Modbus TCP traffic. Conveyor Lab simulates a box-sorting line. The separate ICS Detector monitors the lab's live transaction feed, raises alerts, and exports HTML reports and traffic CSVs.

## Run the Windows release

Download the Windows ZIP from [GitHub Releases](https://github.com/tedd0112/conveyor-ics-security/releases/latest), extract the whole archive to a short path such as your Downloads folder, and open **Start Both Apps.cmd**. Deeply nested folders can exceed the Windows path limit when the detector loads its Python libraries. On the first launch, allow up to three minutes for the detector to load its model. The apps are unsigned, so Windows SmartScreen may show an unrecognized-app prompt. Verify the ZIP against the SHA-256 checksum on the release page before opening either app. See [Microsoft's guidance on SmartScreen](https://learn.microsoft.com/windows/apps/package-and-deploy/smartscreen-reputation).

## Run from source

On Windows, install Python 3.13, then run these commands from the repository folder:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r detector\requirements-ics-flow.txt
& '.\conveyor-simulator\Start Conveyor Lab.cmd'
```

Click **Start run** in Conveyor Lab. The detector follows the run automatically. **Random network faults** cycles through slow and unstable replies, timeouts, a reply blackout, TCP connection drops, PLC busy replies, interruptions in polling, and rapid polling. **Manual faults** lets you run a healthy session or choose a specific fault.

## Build the Windows apps

The desktop launchers use WinForms, .NET 9 Desktop Runtime, and Microsoft Edge WebView2. Build them with the .NET 9 SDK and keep each executable beside its published files.

```powershell
dotnet publish conveyor-simulator/windows/ConveyorSimulator.csproj -c Release -o "outputs/Conveyor Simulator Desktop"
dotnet publish detector/windows/ICSDetector.csproj -c Release -o "outputs/ICS Detector Desktop"
```

Open **Conveyor Simulator.exe** and **ICS Detector.exe** from their respective output folders. Both use the project Python environment set up above.

## Detection and evaluation

The detector combines a trained Isolation Forest with rules for communication gaps, reply latency, timeouts, connection failures, Modbus errors, and rapid polling. The [included validation summary](evidence/conveyor-final-validation/summary.json) covers the earlier frozen detector on 18 independent simulated recordings from the same conveyor link. It detected 10 of 10 staged fault events and produced zero false alert episodes over 28 minutes of healthy traffic. The results describe that lab setup. Site deployment requires validation with the target network's traffic and operating conditions.

- [Conveyor simulator and recorded data](conveyor-simulator/README.md)
- [Live dashboard and passive capture setup](detector/LIVE_DASHBOARD.md)
- [Detector training and evaluation](detector/README.md)
- [Held-out simulator recordings](evidence/conveyor-final-validation-recordings/)
