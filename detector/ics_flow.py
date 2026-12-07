"""Train, evaluate, or scan offline ICS-Flow CSVs with a standalone Isolation Forest."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import tempfile
from collections import Counter
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import median

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import IsolationForest

from .flow_features import FEATURES, WINDOW_SECONDS, Window, finite_value, read_windows
from .prepare_windows import csv_rows, write_csv


FIT_SECONDS = 1800
CALIBRATION_END_SECONDS = 2700
QUANTILE = 0.99
ASSESSMENT_FIELDS = ("window_start_unix_s", "window_end_unix_s", "score", "threshold", "alert", *FEATURES)


@dataclass(frozen=True)
class Event:
    kind: str
    start: float
    end: float


def read_events(path: Path) -> list[Event]:
    events = []
    for line, row in csv_rows(path, ("anomaly_type", "start_unix_s", "end_unix_s")):
        kind = row["anomaly_type"].strip()
        start = finite_value(row["start_unix_s"], "event start")
        end = finite_value(row["end_unix_s"], "event end")
        if not kind or end <= start:
            raise ValueError(f"{path}:{line}: invalid event type or interval")
        events.append(Event(kind, start, end))
    if not events:
        raise ValueError(f"{path}: no documented events")
    return sorted(events, key=lambda event: event.start)


def fingerprint(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def scores(model: IsolationForest, windows: list[Window]) -> np.ndarray:
    # scikit-learn gives more unusual samples lower scores. Reports use higher scores for anomalies.
    return -model.score_samples(np.asarray([window.values for window in windows], dtype=np.float32))


def save_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def calibrate_threshold(model: IsolationForest, windows: list[Window]) -> tuple[float, int]:
    calibration_scores = scores(model, windows)
    threshold = float(np.quantile(calibration_scores, QUANTILE, method="higher"))
    return threshold, int(np.count_nonzero(calibration_scores > threshold))


def fit_healthy_profile(fit: list[Window], calibration: list[Window], seed: int,
                        *, features: tuple[str, ...] = FEATURES) -> tuple[IsolationForest, dict]:
    model = IsolationForest(n_estimators=100, random_state=seed, n_jobs=1)
    print(f"Fitting on {len(fit)} healthy windows.", flush=True)
    model.fit(np.asarray([window.values for window in fit], dtype=np.float32))
    threshold, alerts = calibrate_threshold(model, calibration)
    print(f"Calibrated on {len(calibration)} other healthy windows. Threshold {threshold:.6f}.", flush=True)
    return model, {
        "format_version": 1,
        "algorithm": "IsolationForest",
        "scikit_learn_version": sklearn.__version__,
        "window_seconds": WINDOW_SECONDS,
        "features": features,
        "model_parameters": {"n_estimators": 100, "random_state": seed, "n_jobs": 1},
        "threshold": threshold,
        "calibration_quantile": QUANTILE,
        "fit_window_count": len(fit),
        "calibration_window_count": len(calibration),
        "calibration_alert_count": alerts,
    }


def train(flows: Path, events: Path, output: Path, seed: int) -> None:
    if output.exists():
        raise ValueError(f"Choose a new model directory: {output}")
    windows = read_windows(flows, check_healthy_offset=CALIBRATION_END_SECONDS)
    origin = windows[0].start
    fit_end = origin + FIT_SECONDS
    calibration_end = origin + CALIBRATION_END_SECONDS
    first_event = read_events(events)[0].start
    if not calibration_end < first_event <= windows[-1].end:
        raise ValueError("Training needs 45 healthy minutes followed by documented anomalies within the capture.")
    fit = [window for window in windows if window.end <= fit_end]
    calibration = [window for window in windows
                   if fit_end <= window.earliest_flow_start and window.end <= calibration_end]
    if len(fit) < 100 or len(calibration) < 100:
        raise ValueError("Training and calibration each need at least 100 complete, disjoint healthy windows.")

    model, manifest = fit_healthy_profile(fit, calibration, seed)
    manifest.update({
        "training_flows_sha256": fingerprint(flows),
        "events_sha256": fingerprint(events),
        "capture_start_unix_s": origin,
        "split_seconds_from_capture_start": {"fit_end": FIT_SECONDS, "calibration_end": CALIBRATION_END_SECONDS},
    })
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ics-flow-train-", dir=output.parent) as temp:
        staged = Path(temp) / "model"
        staged.mkdir()
        joblib.dump(model, staged / "model.joblib", compress=3)
        save_json(staged / "model.json", manifest)
        staged.rename(output)
    print(f"Saved trained model to {output}")


def load_model(directory: Path, *, features: tuple[str, ...] = FEATURES) -> tuple[dict, IsolationForest]:
    manifest = json.loads((directory / "model.json").read_text(encoding="utf-8"))
    if (manifest["format_version"] != 1 or manifest["algorithm"] != "IsolationForest"
            or manifest["scikit_learn_version"] != sklearn.__version__
            or manifest["window_seconds"] != WINDOW_SECONDS or tuple(manifest["features"]) != features
            or not isfinite(manifest["threshold"])):
        raise ValueError("The saved model is incompatible with this detector.")
    model = joblib.load(directory / "model.joblib")
    if not isinstance(model, IsolationForest) or model.n_features_in_ != len(features):
        raise ValueError("The saved estimator does not match the feature schema.")
    return manifest, model


def assessment_rows(windows: list[Window], values: np.ndarray, threshold: float) -> list[tuple]:
    return [(window.start, window.end, float(score), threshold, int(score > threshold), *window.values)
            for window, score in zip(windows, values, strict=True)]


def scan(flows: Path, model_dir: Path, output: Path) -> int:
    if output.exists():
        raise ValueError(f"Choose a new report path: {output}")
    manifest, model = load_model(model_dir)
    windows = read_windows(flows)
    values = scores(model, windows)
    threshold = manifest["threshold"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ics-flow-scan-", dir=output.parent) as temp:
        staged = Path(temp) / "assessments.csv"
        write_csv(staged, ASSESSMENT_FIELDS, assessment_rows(windows, values, threshold))
        staged.rename(output)
    count = int(np.count_nonzero(values > threshold))
    print(f"Scored {len(windows)} windows and flagged {count}. Saved {output}.")
    return count


def evaluate(flows: Path, events: Path, model_dir: Path, output: Path) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new evaluation directory: {output}")
    manifest, model = load_model(model_dir)
    if fingerprint(flows) != manifest["training_flows_sha256"] or fingerprint(events) != manifest["events_sha256"]:
        raise ValueError("This benchmark evaluation needs the same source capture and event log used to define the split.")
    intervals = read_events(events)
    windows = read_windows(flows)
    test_start = windows[0].start + manifest["split_seconds_from_capture_start"]["calibration_end"]
    test = [window for window in windows if test_start <= window.earliest_flow_start]
    if not test or intervals[0].start < test[0].start or max(event.end for event in intervals) > test[-1].end:
        raise ValueError("Documented events must be contained in the test block's complete window span.")
    values = scores(model, test)
    threshold = manifest["threshold"]
    flagged = [window for window, score in zip(test, values, strict=True) if score > threshold]
    normal = [window for window in test if window.end <= intervals[0].start]
    normal_alerts = [window for window in flagged if window.end <= intervals[0].start]
    episodes = sum(i == 0 or normal_alerts[i - 1].end != window.start
                   for i, window in enumerate(normal_alerts))
    totals = Counter(event.kind for event in intervals)
    detections = Counter()
    delays = []
    event_results = []
    for event in intervals:
        match = next((window for window in flagged if window.start < event.end and event.start < window.end), None)
        delay = None if match is None else round(match.end - event.start, 3)
        if delay is not None:
            detections[event.kind] += 1
            delays.append(delay)
        event_results.append({"anomaly_type": event.kind, "start_unix_s": event.start,
                              "end_unix_s": event.end, "detection_delay_s": delay})

    report = {
        "test_window_count": len(test),
        "threshold": threshold,
        "healthy_holdout": {"windows": len(normal), "seconds": len(normal) * WINDOW_SECONDS,
                            "flagged_windows": len(normal_alerts), "alert_episodes": episodes,
                            "flagged_fraction": len(normal_alerts) / len(normal) if normal else None},
        "documented_intervals": len(intervals),
        "detected_intervals": len(delays),
        "median_detection_delay_s": median(delays) if delays else None,
        "by_anomaly_type": {kind: {"documented": totals[kind], "detected": detections[kind]}
                            for kind in sorted(totals)},
        "event_metric": "An interval is detected if at least one flagged window overlaps it. "
                        "Delay is from interval start to the end of the first matching window. "
                        "A single flagged window can match more than one interval.",
        "healthy_metric": "False alarms are counted only on complete held-out windows before the first documented event. "
                          "Consecutive flagged windows form one alert episode.",
        "coverage": "One continuous capture. Training and evaluation cover disjoint time blocks of that capture.",
        "events": event_results,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ics-flow-evaluate-", dir=output.parent) as temp:
        staged = Path(temp) / "evaluation"
        staged.mkdir()
        save_json(staged / "report.json", report)
        write_csv(staged / "test_windows.csv", ASSESSMENT_FIELDS, assessment_rows(test, values, threshold))
        staged.rename(output)
    print(f"Detected {len(delays)}/{len(intervals)} intervals. "
          f"Flagged {len(normal_alerts)}/{len(normal)} healthy test windows. Saved {output}.")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("train", "evaluate", "scan"):
        action = commands.add_parser(command)
        action.add_argument("--flows", type=Path, required=True)
        action.add_argument("--output", type=Path, required=True)
        if command in {"train", "evaluate"}:
            action.add_argument("--events", type=Path, required=True)
        if command in {"evaluate", "scan"}:
            action.add_argument("--model", type=Path, required=True, help="directory of a trusted fitted model")
        if command == "train":
            action.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        if args.command == "train":
            train(args.flows, args.events, args.output, args.seed)
        elif args.command == "evaluate":
            evaluate(args.flows, args.events, args.model, args.output)
        else:
            scan(args.flows, args.model, args.output)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not {args.command} ICS-Flow data: {error}\n")


if __name__ == "__main__":
    main()
