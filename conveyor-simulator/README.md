# Conveyor Lab

A 2D box-sorting simulator for the ICS Security Enhancement Project. The conveyor and simulated PLC run on the laptop, and a monitoring client sends real read-only Modbus TCP requests to the PLC. The existing offline detector can use the exported traffic as input.

## Run on Windows

Open `outputs/Conveyor Simulator Desktop/Conveyor Simulator.exe` from the project folder to launch Conveyor Lab in its own Windows window. If the simulator is already running, the window connects to that session.

Double-click **Start Conveyor Lab.cmd** in File Explorer to open the simulator in your browser and launch ICS Detector in a separate Windows window. When you select **Start run**, the detector automatically displays traffic for that run.

To open the simulator by itself, run `python simulator.py` from this folder and open <http://127.0.0.1:8765>. The simulator uses the Python 3.10+ standard library.

1. Select an arrival rate, then click **Start run**. Boxes pass the height sensor and the controller routes them to the short or tall lane.
2. Change the arrival rate during one normal run to represent a production change.
3. In a separate run, click **Pause monitoring**, let the three-second no-reply alert appear, then click **Resume monitoring**. The conveyor keeps sorting while monitoring is paused.
4. Click **Stop and save**. The dashboard offers the two CSV files, also saved in `runs/<run-id>/`. Stop and save each recording before closing the terminal. Ctrl+C also saves the active run when the simulator shuts down cleanly.

For a healthy recording, choose **Healthy reply timing** before starting. **Direct local replies** use the original timing. **Replies with small timing variation** add up to 35 ms of delay to the simulator's own monitoring replies.

The launcher selects **Random network faults** for a fresh simulator session. When you start a run, the simulator inserts 10–16 second faults between 12–24 second periods of normal communication. All eight types occur once per shuffled cycle. The belt and box sorting continue throughout. Choose **Manual faults** before starting a run for a healthy baseline, or use **Apply fault** during a run to demonstrate a particular condition.

The fault choices cover slow replies, unstable reply latency, intermittent timeouts, a reply blackout, TCP connection drops, PLC busy replies, a polling interruption, and rapid polling. These scenarios affect the simulator's own monitoring traffic. For a repeatable scenario schedule, launch the simulator with `--random-faults --fault-seed 42`.

## Dataset

- **traffic.csv** has one row per attempted Modbus poll, including the UTC start time, monotonic elapsed milliseconds, TCP endpoints, Modbus function, application-message byte counts, reply time, and result. Reply time is recorded when the monitor receives a reply, including a PLC exception. The byte counts measure Modbus messages. A polling interruption produces a genuine gap between polls. Preserve the gap when creating time windows, including windows with zero polls.
- **events.csv** has the recording interval, healthy reply timing, normal production rate changes, and the labeled network fault intervals in the same UTC and elapsed time coordinates. Use this file for evaluation and keep its event labels out of the model inputs.
- Both files share a run ID. Train on complete normal runs and test on different runs. The dashboard’s no-reply alert is a three-second rule that can serve as a baseline for the later ML detector.

The loopback-only Modbus service defaults to port **15020**, unit **1**, and supports function **04**. Its seven input registers report running state, box presence, box height in millimetres, diverter state, short count, tall count, and arrival rate. The [Modbus specifications](https://www.modbus.org/modbus-specifications) cover the frame and input-register formats. For custom ports, run `python simulator.py --help`.
