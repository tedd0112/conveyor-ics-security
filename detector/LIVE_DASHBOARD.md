# Live Modbus TCP detector

Open `outputs/ICS Detector Desktop/ICS Detector.exe` to use the Windows app. The trained model is included beside the executable. The app uses the project `.venv`, the Windows .NET 9 Desktop Runtime, and Microsoft Edge WebView2. It starts the local detector service when needed. [Start Live Detector.cmd](../Start%20Live%20Detector.cmd) opens the browser version at `http://127.0.0.1:8766`.

## Verify with Conveyor Lab

1. Open [Start Conveyor Lab.cmd](../conveyor-simulator/Start%20Conveyor%20Lab.cmd). It opens Conveyor Lab in the browser and the standalone detector in a Windows desktop window.
2. Click **Start run** in Conveyor Lab. The detector displays the Modbus transactions as the simulator's monitor completes them. The simulator makes actual Modbus TCP requests to its lab controller. The detector receives transaction metadata over a read-only local HTTP feed.
3. Use **Random network faults** to let the simulator choose communication faults during the run, or select a specific fault and click **Apply fault**. The detector flags the observed behavior from transaction timing and outcomes. It uses its trained Isolation Forest alongside rules for missing replies, slow or unstable latency, timeouts, connection failures, Modbus errors, and rapid polling.
4. Click **Generate report** during monitoring or just after stopping the run. Open **Reports** to download the HTML summary and the exact set of transactions it covers as a CSV. Open the downloaded HTML in a browser to read or print it. Later reports can cover a longer period without changing earlier snapshots.

The dashboard journal and report snapshots are stored in `outputs/live-dashboard/monitor.sqlite3`. Saved reports remain available after restarting. The dashboard keeps the last run on screen until it starts observing a new one. Its live charts show the most recent minute of the selected link.

## Verify the Windows capture adapter with the simulator

1. Install TShark and Npcap using the official Windows installer. Select TShark during setup. Current Npcap exposes `\Device\NPF_Loopback` without the legacy loopback option. [Wireshark downloads](https://www.wireshark.org/download.html) · [Npcap developer guide](https://npcap.com/guide/npcap-devguide.html)
2. Leave Conveyor Lab on its default Modbus TCP port `15020`. Start [Start Passive Lab Detector.cmd](../Start%20Passive%20Lab%20Detector.cmd) to open the packet-capture dashboard at `http://127.0.0.1:8767`. It has its own report journal and can run alongside the simulator-feed dashboard on port `8766`.
3. Start a conveyor run. The packet dashboard should show **Passive capture**, count Modbus transactions, and show successful replies. Pause the simulator's monitoring until the packet dashboard raises **PLC replies missing**. Resume it and confirm the alert clears, then generate a report for the test.

TShark 5.0.0 and the detector matched 1,107 request–reply transactions from 2,214 packets in a recorded Modbus capture. Streaming a subset of those packets into TShark over a local process pipe also verified the missing-reply alert, alert recovery, and report generation. The Windows loopback check remains pending until Npcap is installed.

## Try a passive capture interface

The capture adapter uses TShark to listen to a copy of traffic. On Windows, install TShark and Npcap and use `tshark -D` to identify a capture interface. Connect to an authorized monitoring port or TAP with both directions of the selected Modbus TCP link visible. Use an interface presenting untagged traffic for this prototype's capture filter.

For example, from PowerShell, replace the example interface number and IP addresses with the approved monitoring interface and the two endpoints:

```powershell
.\.venv\Scripts\python.exe -B -m detector.live_dashboard --open `
  --tshark 'C:\Program Files\Wireshark\tshark.exe' --interface 3 `
  --client 192.0.2.10 --server 192.0.2.20 --modbus-port 502
```

Use the [TShark manual](https://www.wireshark.org/docs/man-pages/tshark.html) for interface selection and the [Npcap guide](https://npcap.com/guide/npcap-users-guide.html) for Windows capture setup. The capture adapter pairs requests and replies on the configured link. It retains timestamps, transaction metadata, and outcomes in the journal. The live model is the conveyor baseline with a three-second missing-reply rule, a 700 ms request timeout, a calibrated slow-reply rule, and an Isolation Forest evaluated over five-second windows. Coverage and thresholds need to be validated on the target link using healthy operating data and controlled fault exercises before a site pilot.
