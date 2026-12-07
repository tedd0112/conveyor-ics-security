# Standalone ICS network-traffic detector

Option A uses saved network traffic as input. The detector loads a fitted model, scores each five-second window, and writes an assessment CSV. Conveyor Lab can be closed throughout training, evaluation, and scoring.

## ICS-Flow Isolation Forest

From the project directory, score a compatible flow CSV with the trained model. The same command works on a CSV containing only the traffic columns.

```powershell
.\.venv\Scripts\python.exe -B -m detector.ics_flow scan `
  --flows 'outputs/ics-flow-benchmark/Dataset.csv' `
  --model 'outputs/ics-flow-isolation-forest-v1' `
  --output 'outputs/ics-flow-scan.csv'
```

Use a new report path for each run. Load only model directories you trust and use the matching scikit-learn version. To recreate the environment with Python 3.13, run `python -m venv .venv` and `.\.venv\Scripts\python.exe -m pip install -r detector/requirements-ics-flow.txt`.

The CSV uses the published ICS-Flow schema. The required columns are `start`, `end`, `sAddress`, `rAddress`, `protocol`, `sPackets`, `rPackets`, `sBytesSum`, `rBytesSum`, `sSynRate`, `rSynRate`, `sRstRate`, and `rRstRate`. The detector assigns each flow to a window by its end time. The first window starts at the earliest flow start. A score above the threshold flags that window. Exact addresses provide counts of devices and paths and are kept out of the model inputs. The CSV also records the 14 feature values for each window.

### Reproduce the benchmark

```powershell
.\.venv\Scripts\python.exe -B -m detector.ics_flow train `
  --flows 'outputs/ics-flow-benchmark/Dataset.csv' `
  --events 'outputs/ics-flow-benchmark/event_intervals.csv' `
  --output 'outputs/ics-flow-reproduction'

.\.venv\Scripts\python.exe -B -m detector.ics_flow evaluate `
  --flows 'outputs/ics-flow-benchmark/Dataset.csv' `
  --events 'outputs/ics-flow-benchmark/event_intervals.csv' `
  --model 'outputs/ics-flow-reproduction' `
  --output 'outputs/ics-flow-reproduction-evaluation'
```

The model fits on minutes 0–30. Minutes 30–45 set the threshold at the 99th percentile of healthy scores. The remainder is held out for evaluation. An interval is counted as detected if a flagged five-second window overlaps it. An alert is available at the window close, so the recorded delay can extend beyond the end of a short event. Healthy holdout false alarms use the segment before the first documented event. One capture limits conclusions about performance in later sessions or on other networks. The exported flows do not include decoded Modbus commands or process values.

### Independent Westermo test

The Westermo reduced flow exports come from three monitoring points on one separately recorded industrial testbed. Westermo used the same flow extractor as the original benchmark. The test reuses the fitted model and threshold at each monitoring point. It adjusts the publisher's event log by one hour to align with the flow timestamps and verifies the adjustment using the publisher's same-event flow labels. [Westermo dataset and license](https://github.com/westermo/network-traffic-dataset)

```powershell
.\.venv\Scripts\python.exe -B -m detector.westermo_transfer `
  --source 'outputs/westermo-transfer' `
  --model 'outputs/ics-flow-isolation-forest-v1' `
  --output 'outputs/westermo-transfer/reproduction'
```

The frozen model flagged all 3,263 windows, including all 1,064 windows outside documented anomaly intervals. Alerts overlapped all 79 documented anomaly intervals at each monitoring point because the alerts were already active. No new alert episode began during any anomaly. The report records both measures and the individual window scores so the transfer result can be checked.

### Westermo monitoring-point baseline

The local model uses the same Isolation Forest settings and the same 14 features. It learns normal traffic from the Westermo bottom monitoring point. Fitting and calibration use different chronological blocks and exclude windows with abnormal flow labels, windows during documented anomalies, and the first ten seconds of recovery. The final block is held out. The original model scores the same held-out windows for comparison.

```powershell
.\.venv\Scripts\python.exe -B -m detector.westermo_local `
  --source 'outputs/westermo-transfer' `
  --original 'outputs/ics-flow-isolation-forest-v1' `
  --output 'outputs/westermo-local-reproduction'
```

The saved project run is under `outputs/westermo-local-baseline-v1`. Its `model` subdirectory works with the ordinary `detector.ics_flow scan` command. The experiment uses one capture, with time-block holdout only. The local model flagged 2 of 48 screened healthy test windows and began new alert episodes during 12 of 20 documented anomaly intervals. The frozen original model flagged all 48 screened healthy test windows and began no new episode during an anomaly.

## Independent healthy-session test with Lemay SCADA recordings

Run 8 and Run 11 use the same simulated electrical-control network with two stations, three remote controllers, and different manual operations. Both are documented healthy and use the same six TCP port 502 endpoint pairs in the saved files. Their timestamps are disjoint. This checks how a local healthy baseline transfers across sessions. The experiment uses packet counts, sizes, protocol counts, and communication patterns from passive reads of the capture; it does not transmit packets. [Lemay and Fernandez dataset paper](https://www.usenix.org/conference/cset16/workshop-program/presentation/lemay) · [Capture files](https://github.com/antoine-lemay/Modbus_dataset)

Install the extra capture reader in the project environment with `.\.venv\Scripts\python.exe -m pip install -r detector/requirements-pcap.txt`.

```powershell
.\.venv\Scripts\python.exe -B -m detector.pcap_sessions benchmark `
  --training 'outputs/lemay-recordings/run8.pcap' `
  --healthy-test 'outputs/lemay-recordings/run11.pcap' `
  --output 'outputs/lemay-session-reproduction'

.\.venv\Scripts\python.exe -B -m detector.pcap_sessions scan `
  --capture 'outputs/lemay-recordings/run11.pcap' `
  --model 'outputs/lemay-session-validation-v1/model' `
  --output 'outputs/lemay-run11-scan.csv'
```

The first 474 complete windows of Run 8 fit the model. The remaining 238 set the 99th-percentile threshold. The complete windows from Run 11 are scored only after fitting and calibration. The project run flagged 1 of 722 healthy windows in Run 11. This evaluation measures false alarms across sessions. It does not estimate anomaly detection on Run 11 because the capture contains no documented anomalies.

## Conveyor timing baseline

### Held-out conveyor sessions with Isolation Forest

The saved project run fits on two healthy sessions and calibrates on a third. The four test sessions contain one healthy run, one slow-reply event, and two intermittent-timeout events. The detector evaluates saved traffic and uses the event files only to verify the split and assess the alerts. The Isolation Forest raised a new alert during all three fault events and produced two false alert episodes during two minutes of healthy test traffic. The three-second rule raised no alerts across those runs. These are pilot recordings from one simulated controller link.

```powershell
.\.venv\Scripts\python.exe -B -m detector.conveyor_sessions scan `
  --traffic 'outputs/conveyor-v2-recordings/slow-replies-development/20261206T145027Z-ee7b7d5c/traffic.csv' `
  --run-id '20261206T145027Z-ee7b7d5c' --duration-ms 80005 `
  --model 'outputs/conveyor-session-isolation-forest-v1' `
  --output 'outputs/conveyor-session-scan.csv'
```

For training and scoring separate recordings, see `python -m detector.conveyor_sessions train --help` and `python -m detector.conveyor_sessions evaluate --help` in the project environment. The model's JSON records the fit and calibration run IDs. The evaluation report records the held-out run IDs and fingerprint of the frozen model.

### Longer healthy-baseline comparison

The saved calibration trial compares the original model, the same estimator with a new threshold, and an estimator fitted on the longer healthy runs. Both candidates use the same calibration recordings and 99th-percentile policy. Each version scores the same held-out runs. The comparison reports false alert episodes and counts a fault as detected when a new episode starts during it.

```powershell
.\.venv\Scripts\python.exe -B -m detector.conveyor_calibration_trial `
  --recordings 'outputs/conveyor-calibration-recordings' `
  --original 'outputs/conveyor-session-isolation-forest-v1' `
  --output 'outputs/conveyor-calibration-reproduction'
```

The recordings use separate simulator instances running concurrently on one laptop. The traffic files are the only detector inputs at inference. The event logs identify calibration and test outcomes.

In the saved trial under `outputs/conveyor-calibration-trial-v1`, the original model raised 13 false alert episodes in 18 minutes and detected all five fault events. Both candidates calibrated on 198 healthy windows. Each raised zero false alert episodes and detected only the monitoring interruption. Neither detected the two slow-reply or two intermittent-timeout intervals. The original model remains the reference for this pilot.

### Combined conveyor detector

The saved detector under `outputs/conveyor-hybrid-v1` combines the frozen Isolation Forest with two transaction checks. Two consecutive successful replies above the healthy 99.5th-percentile latency, observed within 2.5 seconds of each other, signal sustained slow replies. Two timeouts within ten seconds signal repeated timeouts. The log records when each request started. For timeout outcomes, the detector estimates the observation time by adding the monitor's configured 700 ms deadline. Evidence observations at most five seconds apart belong to one alert episode.

```powershell
.\.venv\Scripts\python.exe -B -m detector.conveyor_hybrid scan `
  --traffic 'outputs/conveyor-v2-recordings/slow-replies-development/20261206T145027Z-ee7b7d5c/traffic.csv' `
  --run-id '20261206T145027Z-ee7b7d5c' --duration-ms 80005 `
  --model 'outputs/conveyor-hybrid-v1' `
  --output 'outputs/conveyor-hybrid-scan.csv'
```

The resulting CSV lists supporting observations and their alert channels. The held-out evaluation uses the same scoring function and compares the combination with the frozen Isolation Forest. The event logs are used for evaluation labels.

In `outputs/conveyor-hybrid-v1-evaluation`, the combined detector caught all five documented faults on fresh recordings. The Isolation Forest alone caught only the monitoring interruption. Both raised seven false alert episodes over 20 minutes of healthy traffic. Each of those alerts came from the Isolation Forest in a five-second window containing four polls and four successful replies.

### Gap-based conveyor detector

The saved detector under `outputs/conveyor-cadence-detector-v1` replaces the Isolation Forest's per-window counts with the longest gap between requests, the longest gap between successful replies, and median reply latency. The gap calculation carries the last observed timestamp across window boundaries. Four or five healthy polls can therefore produce the same gap evidence. The two transaction checks use the same calibration and settings as the previous detector.

Use the combined detector's `scan` command above with `--model 'outputs/conveyor-cadence-detector-v1'` to score a saved conveyor traffic CSV. For a test with companion event files and a run manifest, use:

```powershell
.\.venv\Scripts\python.exe -B -m detector.conveyor_hybrid evaluate `
  --recordings 'outputs/conveyor-cadence-recordings' `
  --model 'outputs/conveyor-cadence-detector-v1' `
  --output 'outputs/conveyor-cadence-reproduction'
```

In the matched fresh test, each detector raised four false alerts in 21 minutes of healthy traffic and detected all six fault events. The gap-based detector's false alerts were each limited to a single five-second window. See `outputs/conveyor-cadence-candidate-evaluation/comparison.json` for the two sets of results.

### Two-window confirmation

The detector under `outputs/conveyor-confirmation-detector-v1` requires two consecutive above-threshold five-second windows to report Isolation Forest evidence. The new alert timestamp is the close of the second window. The consecutive count starts over if an intervening window has a normal score. The transaction checks continue to report slow replies and repeated timeouts at the time of the qualifying transaction.

```powershell
.\.venv\Scripts\python.exe -B -m detector.conveyor_hybrid set-confirmation `
  --model 'outputs/conveyor-cadence-detector-v1' --windows 2 `
  --output 'outputs/conveyor-confirmation-reproduction'
```

Use the resulting model directory with the combined detector's `scan` or `evaluate` command. The first alert may be delayed by one window. Short interruptions can finish before a second unusual window closes.

In the matched fresh test, confirmation reduced model-only false alerts from one to zero across 16 minutes of healthy traffic. Both versions raised one overall false alert episode because the slow-reply check also fired. Confirmation added five seconds to the alerts for the 10- and 22-second pauses. Both six-second pauses ended before the confirmed alert. See `outputs/conveyor-confirmation-candidate-evaluation/comparison.json`.

### Detector candidate for final validation

The saved `outputs/conveyor-detector-candidate-v1` adds a no-reply signal three seconds after the last successful reply. The signal remains active until the next successful reply or the capture ends. The slow-reply check now uses 38.348 ms, derived from 5,421 consecutive healthy reply pairs. It still requires both replies in a qualifying pair to exceed the cutoff. The evaluation command excludes tuning recordings by default and marks any replay explicitly requested with `--development`.

Use the combined detector's `scan` command with `--model 'outputs/conveyor-detector-candidate-v1'`. The evidence CSV includes `active_until_ms` for an ongoing no-reply episode. The development replay is saved in `outputs/conveyor-detector-development-replay`. Final validation requires fresh recordings.

## Score a saved recording

Run the following PowerShell command from the project directory. This uses the saved slow-reply development recording and the version 1 model.

```powershell
python -B -m detector.scan `
  --model 'outputs/normal-profile-v1/model.json' `
  --traffic 'outputs/conveyor-v2-recordings/slow-replies-development/20261206T145027Z-ee7b7d5c/traffic.csv' `
  --run-id '20261206T145027Z-ee7b7d5c' --duration-ms 80005 `
  --output 'outputs/my-traffic-assessments.csv'
```

The transaction CSV needs `run_id`, `elapsed_ms`, `request_bytes`, `result`, and `round_trip_ms`. Times are relative to the start of capture. Use the actual capture duration so the detector can still score complete windows during silence at the end of a capture. A reply is counted at its observed receipt time and `result=ok` denotes a successful poll. The detector drops the final partial window.

For already aggregated data, use `--features path/to/traffic_windows.csv` in place of `--traffic`, `--run-id`, and `--duration-ms`. Supply `run_id`, `window_start_ms`, `window_end_ms`, and the numeric feature columns specified by the saved model. Both inputs produce one assessment per complete window. The report contains the anomaly score, cutoff, alert flag, and the feature that most influenced the score. It records unusual behavior for review. The feature that drove the alert gives a starting point for investigating the cause.

## What version 1 can see

Version 1 learns a healthy profile for request count, successful reply count, longest gap between requests, and median reply time. Its earlier evaluation detected five monitoring pauses and raised eight false alert episodes during 11.5 minutes of healthy traffic. In the standalone smoke check it flagged all 24 windows in a healthy recording with ordinary timing variation, as well as all 16 windows in the slow-reply development recording. Those results show that it needs a better model of healthy timing before slow replies can be distinguished reliably.

The Conveyor model is the from-scratch timing baseline. Its feature schema differs from the ICS-Flow model, so the two evaluations measure different traffic scenarios. Model coverage depends on the fields the capture makes visible.
